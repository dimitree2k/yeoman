"""Person Knowledge commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final, NoReturn

import typer
from rich.table import Table
from rich.text import Text

from yeoman_gateway.knowledge._identity_audit import IdentityAuditError, audit_person_stores

from .core import app, console

knowledge_app = typer.Typer(help="Inspect and manage person knowledge")
app.add_typer(knowledge_app, name="knowledge")
capture_app = typer.Typer(help="Statement promotion: read-only status")
knowledge_app.add_typer(capture_app, name="capture")


@knowledge_app.command("person-audit")
def knowledge_person_audit(
    knowledge_db: Path = typer.Option(..., "--knowledge-db", help="Knowledge database to read"),
    legacy_db: Path | None = typer.Option(None, "--legacy-db", help="Optional legacy contacts database"),
    observation_files: list[Path] = typer.Option(
        [], "--observations", help="Optional JSON array of preserved identity observations; repeatable"
    ),
) -> None:
    """Reconcile person stores and print aggregate JSON without changing either input."""
    records: list[dict[str, Any]] = []
    try:
        for observation_file in observation_files:
            payload = json.loads(Path(observation_file).expanduser().read_text(encoding="utf-8"))
            if not isinstance(payload, list) or any(not isinstance(item, dict) for item in payload):
                _fail("source_error", "observation inputs must be JSON arrays of objects")
            records.extend(payload)
        report = audit_person_stores(
            Path(knowledge_db).expanduser(),
            Path(legacy_db).expanduser() if legacy_db is not None else None,
            observations=records,
        )
    except IdentityAuditError as exc:
        _fail("source_error", str(exc))
    except (OSError, json.JSONDecodeError):
        _fail("source_error", "cannot read an observation input")
    _line(json.dumps(report["aggregate"], ensure_ascii=True, sort_keys=True))

_FAILURE_EXIT: Final[int] = 2

@knowledge_app.command("benchmark")
def knowledge_benchmark(
    target: Path = typer.Option(..., "--target", help="Scratch database path to use"),
    people: int = typer.Option(1000, "--people", help="Synthetic people to build"),
    statements: int = typer.Option(10000, "--statements", help="Synthetic facets to build"),
    iterations: int = typer.Option(200, "--iterations", help="Timed read rounds"),
) -> None:
    """Measure local profile/alias reads on synthetic data.  No network, no model."""
    from yeoman_gateway.knowledge._snapshot import SnapshotError, benchmark_profiles

    try:
        report = benchmark_profiles(
            target=target, people=people, statements=statements, iterations=iterations
        )
    except SnapshotError as exc:
        _fail("source_error", exc.message, exc.code)
    _line(f"people={report.people} statements={report.statements} iterations={report.iterations}")
    _line(f"reads p50={report.p50_ms} ms  p95={report.p95_ms} ms  max={report.max_ms} ms")
    _line(f"peak RSS: {report.peak_rss_mib} MiB")
    _line(f"database bytes: {report.database_bytes}")
    _line(
        "p95 budget (<200 ms): "
        + ("met" if report.within_latency_budget else "exceeded - report as a deviation")
    )


# ── read-only person inspection ──────────────────────────────────────────────
#
# These commands open one explicitly named database read-only.  They never start a
# gateway, never open the live config, never write, and never print row content: counts,
# ids, statuses and reason codes only.  Content inspection stays behind the authorized
# runtime paths, because a CLI is not an authorization.


def _open_readonly_connection(target: Path):
    import sqlite3

    path = Path(target).expanduser()
    if not path.exists():
        _fail("source_error", f"database does not exist: {path}")
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    except Exception:  # pragma: no cover - defensive
        _fail("source_error", f"not a readable SQLite database: {path}")
    connection.row_factory = sqlite3.Row
    return connection


def _redacted(value: object) -> str:
    """A stable, content-free token for a name or identifier."""
    import hashlib

    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]


@knowledge_app.command("inspect-bindings")
def knowledge_inspect_bindings(
    target: Path = typer.Option(..., "--target", help="Knowledge database to read"),
    status: str = typer.Option("", "--status", help="Only bindings in this status"),
) -> None:
    """List identifier bindings with their cutover status.  Values stay redacted."""
    connection = _open_readonly_connection(target)
    try:
        sql = (
            "SELECT binding_id, channel, kind, namespace, value, person_id, status,"
            " mapping_verified, valid_from_ms, valid_until_ms, evidence_ref"
            " FROM knowledge_identifier_bindings"
        )
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (str(status),)
        sql += " ORDER BY channel, kind, namespace, value, binding_id"
        rows = connection.execute(sql, params).fetchall()
    except Exception:
        connection.close()
        _fail("source_error", "the target carries no v2 binding table")
    finally:
        pass
    _line("identifier bindings (values and person ids redacted)")
    for row in rows:
        _line(
            f"  {row['channel']}/{row['kind']}/{row['namespace']}"
            f"  value={_redacted(row['value'])}"
            f"  person={_redacted(row['person_id'])}"
            f"  status={row['status']}"
            f"  verified={'yes' if int(row['mapping_verified'] or 0) else 'no'}"
            f"  valid={int(row['valid_from_ms'] or 0)}..{int(row['valid_until_ms'] or 0)}"
            f"  evidence={_redacted(row['evidence_ref'])}"
        )
    counts: dict[str, int] = {}
    for row in rows:
        counts[str(row["status"])] = counts.get(str(row["status"]), 0) + 1
    _line("counts: " + "  ".join(f"{key}={value}" for key, value in sorted(counts.items())))
    connection.close()


@knowledge_app.command("inspect-roles")
def knowledge_inspect_roles(
    target: Path = typer.Option(..., "--target", help="Knowledge database to read"),
    status: str = typer.Option("", "--status", help="Only roles in this status"),
) -> None:
    """List stored person roles with their cutover verdict.  No names, no text."""
    connection = _open_readonly_connection(target)
    try:
        sql = (
            "SELECT role, status, resolution_reason, COUNT(*) AS n"
            " FROM knowledge_statement_people"
        )
        params: tuple = ()
        if status:
            sql += " WHERE status = ?"
            params = (str(status),)
        sql += " GROUP BY role, status, resolution_reason ORDER BY role, status"
        rows = connection.execute(sql, params).fetchall()
    except Exception:
        connection.close()
        _fail("source_error", "the target carries no v2 role table")
    _line("person roles (counts only)")
    for row in rows:
        _line(
            f"  {row['role']}/{row['status']}"
            f"  reason={row['resolution_reason'] or '-'}"
            f"  count={int(row['n'])}"
        )
    connection.close()


@knowledge_app.command("inspect-unresolved")
def knowledge_inspect_unresolved(
    target: Path = typer.Option(..., "--target", help="Knowledge database to read"),
    limit: int = typer.Option(50, "--limit", help="Maximum rows to print"),
) -> None:
    """List quarantined and withheld cases: what could not be proven, and why."""
    connection = _open_readonly_connection(target)
    try:
        quarantine = connection.execute(
            "SELECT source_table, reason, COUNT(*) AS n FROM knowledge_quarantine"
            " GROUP BY source_table, reason ORDER BY source_table, reason"
        ).fetchall()
        withheld = connection.execute(
            "SELECT resolution_reason, COUNT(*) AS n FROM knowledge_statement_people"
            " WHERE status <> 'active' GROUP BY resolution_reason ORDER BY resolution_reason"
            " LIMIT ?",
            (int(max(1, limit)),),
        ).fetchall()
    except Exception:
        connection.close()
        _fail("source_error", "the target carries no v2 case tables")
    _line("unresolved and quarantined cases (counts only)")
    for row in quarantine:
        _line(f"  {row['source_table']}  reason={row['reason']}  count={int(row['n'])}")
    for row in withheld:
        _line(
            f"  knowledge_statement_people  reason={row['resolution_reason'] or '-'}"
            f"  count={int(row['n'])}"
        )
    connection.close()


# ── owner identity maintenance ───────────────────────────────────────────────




































@capture_app.command("status")
def capture_status(    target: Path = typer.Option(
        Path("~/.yeoman/data/knowledge/knowledge.db"),
        "--target",
        help="Knowledge database to read",
    ),
) -> None:
    """Read-only promotion counters: job states, refusal reasons, oldest wait.

    No statement content is printed, and nothing is written: the command opens the store
    read-only and reports what the promotion worker left behind.
    """
    from yeoman_shared.utils.helpers import resolve_yeoman_path

    from yeoman_gateway.knowledge._statements import capture_status as read_capture_status
    from yeoman_gateway.knowledge._store import KnowledgeStore

    path = resolve_yeoman_path(
        target, is_default=target == Path("~/.yeoman/data/knowledge/knowledge.db")
    )
    if not path.exists():
        _fail("source_error", f"knowledge database not found: {path}")
    store = KnowledgeStore(path, create=False)
    try:
        counters = read_capture_status(store, now_ms=store.now_ms())
    finally:
        store.close()
    table = Table(title="statement capture status", show_edge=False)
    table.add_column("state")
    table.add_column("jobs", justify="right")
    for state in ("queued", "running", "done", "skipped", "cancelled", "failed"):
        table.add_row(state, str(counters["states"].get(state, 0)))
    console.print(table)
    if counters["reasons"]:
        reasons = Table(title="recorded reasons", show_edge=False)
        reasons.add_column("reason")
        reasons.add_column("jobs", justify="right")
        for reason, count in sorted(counters["reasons"].items()):
            reasons.add_row(reason, str(count))
        console.print(reasons)
    oldest = int(counters["oldest_queued_age_ms"])
    _line(f"oldest queued job: {oldest // 1000}s")


def _open_capture_runtime() -> tuple[Any, Any, Any]:
    """Open the live stores for a bounded capture command.

    Offline by construction: config, the canonical journal and the knowledge store, and
    nothing else - no channels, no policy engine, no responder.  Both stores stay owned by
    this process and are closed by the caller.
    """
    from yeoman_shared.config.loader import load_config

    from yeoman_gateway.app.bootstrap import _processing_store_path
    from yeoman_gateway.knowledge import open_knowledge_store, workspace_id_for
    from yeoman_gateway.knowledge.runtime import (
        RuntimeKnowledgePolicy,
        RuntimeKnowledgeSources,
    )
    from yeoman_gateway.processing.store import ProcessingStore

    config = load_config()
    processing = ProcessingStore(_processing_store_path(config))
    sources = RuntimeKnowledgeSources(processing_store=processing)
    knowledge = open_knowledge_store(
        config.knowledge.resolved_db_path,
        workspace_id=workspace_id_for(config.workspace_path),
        source_authority=sources,
        policy_authority=RuntimeKnowledgePolicy(engine=None, policy_revision=1),
        create=False,
    )
    return config, knowledge, processing


@capture_app.command("capture-audience")
def capture_audience(
    limit: int = typer.Option(500, "--limit", help="Maximum revisions to examine"),
    apply: bool = typer.Option(
        False, "--apply", help="Write the proof; without it this is a dry run"
    ),
) -> None:
    """Register the provable audience of historic sources (dry run by default).

    A historic revision has no source-time membership snapshot, so it is registered
    ``author_only``: the author is provable, the reader list is not.  Nothing is ever
    widened to today's group members.
    """
    from yeoman_gateway.knowledge._capture import HistoricAudienceRepair

    _config, knowledge, processing = _open_capture_runtime()
    try:
        repair = HistoricAudienceRepair(knowledge=knowledge, processing=processing)
        report = repair.run(limit=int(limit), apply=bool(apply))
    finally:
        knowledge.close()
        processing.close()
    _line(
        f"{'would register' if report.dry_run else 'registered'} "
        f"{report.registered} of {report.examined} examined revision(s) "
        f"({report.created} without a projection row yet)"
    )
    for reason, count in sorted(report.refused.items()):
        _line(f"  refused {reason}: {count}")


@capture_app.command("capture-backfill")
def capture_backfill(
    limit: int = typer.Option(20, "--limit", help="Maximum new jobs per run"),
    before_ms: int = typer.Option(
        0, "--before-ms", help="Window end (default: the forward boundary)"
    ),
    scan: int = typer.Option(2000, "--scan", help="Maximum journal events scanned"),
    apply: bool = typer.Option(
        False, "--apply", help="Queue the jobs; without it this is a dry run"
    ),
) -> None:
    """Queue bounded promotion jobs for observations *before* the forward boundary.

    The forward boundary never moves, so forward capture is unaffected.  Jobs are drained
    by the running promotion worker; batching and job keys are the same as forward
    capture, so a repeated run is idempotent.
    """
    from yeoman_gateway.knowledge._capture import StatementCaptureProducer

    _config, knowledge, processing = _open_capture_runtime()
    try:
        boundary_ms, _boundary_id = knowledge.capture_boundary() or (0, "")
        end_ms = int(before_ms) if int(before_ms) > 0 else int(boundary_ms)
        if end_ms <= 0:
            _fail("source_error", "no forward boundary yet; forward capture never started")
        producer = StatementCaptureProducer(knowledge=knowledge, processing=processing)
        report = producer.run_historical(
            before_ms=end_ms,
            max_batches=int(limit),
            scan_limit=int(scan),
            apply=bool(apply),
        )
    finally:
        knowledge.close()
        processing.close()
    _line(
        f"scanned {report.examined} event(s); "
        f"{'queued' if apply else 'would queue'} {report.jobs} job(s); "
        f"{report.promoted_sources} source(s); already queued {report.already_queued}"
    )
    for reason, count in sorted(report.refusals.items()):
        _line(f"  refused {reason}: {count}")


@capture_app.command("capture-rescreen")
def capture_rescreen(
    limit: int = typer.Option(5000, "--limit", help="Maximum statements to examine"),
    apply: bool = typer.Option(
        False, "--apply", help="Hide refused statements; without it this is a dry run"
    ),
) -> None:
    """Apply the current deterministic screens to already-published statements.

    A refused statement is set to ``superseded`` (unreadable, text retained, audited).
    Sources, observations and authority records are never touched; nothing is deleted.
    """
    from yeoman_gateway.knowledge._statements import rescreen_statements

    _config, knowledge, processing = _open_capture_runtime()
    try:
        report = rescreen_statements(
            knowledge._store,  # noqa: SLF001 - offline CLI over the store owner
            apply=bool(apply),
            limit=int(limit),
        )
    finally:
        knowledge.close()
        processing.close()
    for line in report.as_lines():
        _line(line)


# ── output ───────────────────────────────────────────────────────────────────


def _line(message: str, *, style: str = "") -> None:
    """Print one diagnostic line without wrapping or cropping (paths stay intact)."""
    console.print(Text(message, style=style or None), soft_wrap=True)


def _fail(code: str, detail: str, reason: str = "") -> NoReturn:
    label = code if not reason or reason == code else f"{code} [{reason}]"
    message = f"{label}: {detail}" if detail else label
    console.print(Text(message, style="red"))
    raise typer.Exit(code=_FAILURE_EXIT)


embeddings_app = typer.Typer(help="Knowledge embedding counters (read-only)")
knowledge_app.add_typer(embeddings_app, name="embeddings")


@embeddings_app.command("status")
def embeddings_status(
    target: Path = typer.Option(Path("~/.yeoman/data/knowledge/knowledge.db"), "--target"),
) -> None:
    """Report current statements and versioned vector/job counts without writing."""
    import sqlite3
    from contextlib import closing

    from yeoman_shared.utils.helpers import resolve_yeoman_path

    from yeoman_gateway.knowledge._embeddings import embedding_status

    path = resolve_yeoman_path(
        target, is_default=target == Path("~/.yeoman/data/knowledge/knowledge.db")
    ).resolve()
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("BEGIN")
            report = embedding_status(conn)
    except sqlite3.Error:
        _fail("source_error", "embedding status unavailable")
    console.print_json(json.dumps(report))


digest_app = typer.Typer(help="Weekly group reaction digests: signals, one model call, review")
knowledge_app.add_typer(digest_app, name="digest")


def _digest_week(week: str | None):
    import time

    from yeoman_gateway.history.group_signals import iso_week, previous_week

    if week is None:
        return previous_week(int(time.time() * 1000))
    try:
        return iso_week(week)
    except ValueError as exc:
        _fail("source_error", f"--week: {exc}")


def _digest_history():
    from yeoman_gateway.evaluation.participation_context_ab import FrozenHistory
    from yeoman_gateway.history.live import history_db_path

    path = history_db_path()
    if not path.is_file():
        _fail("source_error", "history.db not found")
    return FrozenHistory(path)


def _digest_chat(value: str, history: Any) -> str:
    """A chat id (``whatsapp:`` prefix allowed) or the one group with that exact subject."""
    import asyncio

    from yeoman_gateway.evaluation.participation_context_ab import (
        chat_subjects,
        looks_like_chat_id,
        resolve_chat,
    )

    text = str(value).strip().removeprefix("whatsapp:")
    try:
        subjects = {} if looks_like_chat_id(text) else asyncio.run(chat_subjects(history))
        return resolve_chat(text, subjects)
    except ValueError as exc:
        _fail("source_error", f"--chat: {exc}")


def _digest_runner(config: Any, history: Any, week: Any, *, knowledge: Any = None):
    from yeoman_gateway.app.bootstrap import _processing_store_path
    from yeoman_gateway.evaluation.participation_context_ab import registry_lookup
    from yeoman_gateway.processing.group_digest import (
        DIGEST_ROUTE,
        DigestBounds,
        GroupDigestRunner,
    )
    from yeoman_gateway.processing.model_route import RouteClient

    lookup = registry_lookup(_processing_store_path(config))
    return GroupDigestRunner(
        knowledge=knowledge,
        history=history,
        bounds=DigestBounds.from_config(config),
        client_factory=lambda: RouteClient(config=config, route_key=DIGEST_ROUTE),
        # Registry threads as of the end of the week, like the replay tooling.
        thread_lookup=(lambda native: lookup(native, week.end_ms - 1)) if lookup else None,
    )


@digest_app.command("run")
def digest_run(
    chat: str = typer.Option(..., "--chat", help="Group chat id (or its exact subject)"),
    week: str | None = typer.Option(
        None, "--week", help="ISO week YYYY-Www; default: the last complete week"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Signals and aggregates only: no model call, no write"
    ),
) -> None:
    """Compute one group's weekly signals; without --dry-run, make the one model call.

    The dry run prints aggregates only (counts and descriptors, never message text). A
    real run stores the validated note, which supersedes the group's previous one.
    """
    import asyncio

    from yeoman_shared.config.loader import load_config

    from yeoman_gateway.history.live import HistoryPaused
    from yeoman_gateway.processing.group_digest import DIGEST_ROUTE
    from yeoman_gateway.processing.model_route import RouteUnavailableError

    target = _digest_week(week)
    history = _digest_history()
    try:
        chat_id = _digest_chat(chat, history)
        if dry_run:
            config = load_config()
            runner = _digest_runner(config, history, target)
            try:
                signals, _names, _phones = asyncio.run(runner.read(chat_id, target))
            except HistoryPaused:
                _fail("source_error", "history is paused; try again shortly")
            console.print_json(json.dumps(signals.aggregates(), ensure_ascii=False))
            _line(
                f"week {target.label}: minimum signal "
                f"{'met' if signals.meets_minimum else 'not met'} "
                f"({signals.reactions}/{signals.min_reactions} reactions, "
                f"{signals.conversations}/{signals.min_conversations} conversations); "
                "model calls: 0"
            )
            return
        config, knowledge, processing = _open_capture_runtime()
        try:
            runner = _digest_runner(config, history, target, knowledge=knowledge)
            try:
                client = runner.client()
            except RouteUnavailableError as exc:
                _fail(
                    "source_error",
                    f"{exc}; add models.routes['{DIGEST_ROUTE}'] (for example the profile"
                    " used by participation.judge)",
                )
            outcome = asyncio.run(runner.run(chat_id, target, client=client))
        finally:
            knowledge.close()
            processing.close()
    finally:
        history.close()
    _line(
        f"week {target.label}: {outcome.state}"
        + (f" ({outcome.reason})" if outcome.reason else "")
        + f"; model calls: {outcome.model_calls}"
    )
    if outcome.digest is not None:
        _line(f"digest {outcome.digest.digest_id} version {outcome.digest.version}")
        _line(outcome.digest.rendered)
    if outcome.state == "failed":
        raise typer.Exit(code=_FAILURE_EXIT)


@digest_app.command("show")
def digest_show(
    chat: str | None = typer.Option(None, "--chat", help="Only this group (id or subject)"),
    every: bool = typer.Option(
        False, "--all", help="Every version, including superseded and stale ones"
    ),
) -> None:
    """The stored weekly notes (owner review) and the state of the weekly jobs."""
    import asyncio
    from datetime import datetime

    from yeoman_gateway.history.context import history_turn
    from yeoman_gateway.history.live import HistoryPaused
    from yeoman_gateway.history.queries import HistoryQueries

    history = _digest_history()
    try:
        chat_id = _digest_chat(chat, history) if chat else None
        _config, knowledge, processing = _open_capture_runtime()
        try:

            async def _read() -> tuple[Any, ...]:
                # A deleted source message marks the digest stale before it renders.
                async with history_turn(history) as snapshot:
                    queries = HistoryQueries(snapshot)
                    return knowledge.group_digests(
                        chat_id=chat_id,
                        source_present=lambda message_id: queries.message(message_id) is not None,
                    )

            try:
                digests = asyncio.run(_read())
            except HistoryPaused:
                _line("history is paused: deleted source messages are not checked", style="yellow")
                digests = knowledge.group_digests(chat_id=chat_id)
            jobs = knowledge.group_digest_jobs(chat_id=chat_id, limit=20)
        finally:
            knowledge.close()
            processing.close()
    finally:
        history.close()
    seen: set[str] = set()
    shown = 0
    for digest in digests:
        if not every and digest.chat_id in seen:
            continue
        seen.add(digest.chat_id)
        shown += 1
        created = datetime.fromtimestamp(digest.created_ms / 1000).astimezone()
        _line(
            f"[Group notes, week {digest.week}] chat {digest.chat_id} · v{digest.version} · "
            f"{digest.status} · confidence {digest.confidence} · {created:%Y-%m-%d %H:%M}",
            style="bold",
        )
        if digest.stale:
            _line("  (stale: a source message was deleted or revoked; not rendered)")
        else:
            for line in digest.rendered.splitlines():
                _line(f"  {line}")
    if not shown:
        _line("no group digests stored")
    if jobs:
        table = Table(title="weekly digest jobs", show_edge=False)
        for column in ("week", "chat", "state", "reason", "attempts"):
            table.add_column(column)
        for job in jobs:
            table.add_row(job.week, job.chat_id, job.state, job.reason, str(job.attempts))
        console.print(table)


person_notes_app = typer.Typer(help="Person notes: counts, one build, or purge")
knowledge_app.add_typer(person_notes_app, name="person-notes")


@person_notes_app.command("list")
def person_notes_list(
    chat: str | None = typer.Option(None, "--chat", help="Only this group chat id"),
    person: str | None = typer.Option(None, "--person", help="Only this person id"),
    show: bool = typer.Option(False, "--show", help="Print line text; default is counts/kinds"),
) -> None:
    """Active notes for the owner: counts and line kinds, or the lines with --show."""
    _config, knowledge, processing = _open_capture_runtime()
    try:
        rows = knowledge.person_note_counts(channel="whatsapp", chat_id=chat)
        if person:
            rows = tuple(item for item in rows if item["person_id"] == person)
        if not rows:
            _line("no person notes stored")
            return
        table = Table(title="person notes", show_edge=False)
        for column in ("chat", "person", "status", "lines", "kinds"):
            table.add_column(column)
        for item in rows:
            kinds = ", ".join(
                f"{kind}={count}" for kind, count in sorted(item["kinds"].items())
            )
            table.add_row(
                item["chat_id"], item["person_id"], item["status"],
                str(item["line_count"]), kinds or "-",
            )
        console.print(table)
        if not show:
            return
        for item in rows:
            note = knowledge.latest_person_note(
                channel="whatsapp", chat_id=item["chat_id"], person_id=item["person_id"]
            )
            if note is None:
                continue
            _line(f"[{note.chat_id}] {note.person_id}", style="bold")
            for line in note.lines:
                _line(f"  {line.kind}: {line.text}")
    finally:
        knowledge.close()
        processing.close()


@person_notes_app.command("build")
def person_notes_build(
    chat: str = typer.Option(..., "--chat", help="Group chat id"),
    person: str | None = typer.Option(None, "--person", help="Only this person id"),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Read and estimate only: no model call, no write"
    ),
) -> None:
    """Build one group's notes (or one person's); --dry-run makes no call or write."""
    import asyncio
    import time

    from yeoman_gateway.processing.model_route import RouteUnavailableError
    from yeoman_gateway.processing.person_notes import (
        PERSON_NOTES_ROUTE,
        PersonNotesRunner,
    )

    config, knowledge, processing = _open_capture_runtime()
    history = _digest_history()
    try:
        settings = config.processing.person_notes
        route_key = str(settings.route or PERSON_NOTES_ROUTE)

        async def _run() -> int:
            from yeoman_gateway.processing.model_route import RouteClient

            runner = PersonNotesRunner(
                knowledge=knowledge,
                history=history,
                client_factory=lambda: RouteClient(config=config, route_key=route_key),
                max_lines=int(settings.max_lines_per_person),
            )
            if person:
                candidates = ((person, person),)
            else:
                candidates = await runner.candidates(
                    chat, now_ms=int(time.time() * 1000),
                    limit=int(settings.max_people_per_chat),
                )
            calls = 0
            for person_id, _name in candidates:
                plan = await runner.plan(
                    chat, person_id, now_ms=int(time.time() * 1000)
                )
                if plan is None:
                    _line(f"{person_id}: no readable context")
                    continue
                _line(
                    f"{person_id}: stated={len(plan.stated)} observed="
                    f"{len(plan.observed.messages)} estimated_tokens={plan.estimated_tokens}"
                )
                if dry_run:
                    continue
                client = runner.client()
                outcome = await runner.execute(plan, client=client)
                calls += outcome.model_calls
                _line(
                    f"{person_id}: {outcome.state}"
                    + (f" ({outcome.reason})" if outcome.reason else "")
                )
            return calls

        try:
            calls = asyncio.run(_run())
        except RouteUnavailableError as exc:
            _fail(
                "source_error",
                f"{exc}; add models.routes['{route_key}'] (for example person_notes)",
            )
        _line(f"model calls: {calls}" + (" (dry run)" if dry_run else ""))
    finally:
        history.close()
        knowledge.close()
        processing.close()


@person_notes_app.command("purge")
def person_notes_purge(
    chat: str | None = typer.Option(None, "--chat", help="Delete notes of this chat"),
    person: str | None = typer.Option(None, "--person", help="Delete notes of this person"),
    yes: bool = typer.Option(False, "--yes", help="Required: actually delete"),
) -> None:
    """Delete stored notes; without --yes nothing is removed."""
    if not yes:
        _fail("source_error", "purge requires --yes")
    if not chat and not person:
        _fail("source_error", "purge requires --chat or --person")
    _config, knowledge, processing = _open_capture_runtime()
    try:
        removed = knowledge.purge_person_notes(
            channel="whatsapp", chat_id=chat, person_id=person, context=None
        )
    finally:
        knowledge.close()
        processing.close()
    _line(f"purged {removed} note(s)")


world_facts_app = typer.Typer(help="Inspect exact-chat verified tool evidence")
knowledge_app.add_typer(world_facts_app, name="world-facts")


def _world_fact_store() -> Any:
    from yeoman_shared.config.loader import load_config

    from yeoman_gateway.knowledge._store import KnowledgeStore
    return KnowledgeStore(load_config().knowledge.resolved_db_path, create=False)


@world_facts_app.command("list")
def world_facts_list(chat: str = typer.Option(..., "--chat"),
                     limit: int = typer.Option(20, "--limit", min=1, max=100)) -> None:
    store = _world_fact_store()
    try:
        from yeoman_gateway.knowledge.world_facts import WorldFacts
        WorldFacts(store)
        rows = store.query("SELECT * FROM knowledge_world_facts WHERE chat_id=? ORDER BY observed_ms DESC LIMIT ?", (chat, limit))
        console.print_json(json.dumps([dict(row) for row in rows]))
    finally:
        store.close()


@world_facts_app.command("revoke")
def world_facts_revoke(fact_id: str) -> None:
    store = _world_fact_store()
    try:
        from yeoman_gateway.knowledge.world_facts import WorldFacts, millis
        WorldFacts(store)
        with store.transaction():
            store.execute("UPDATE knowledge_world_facts SET status='revoked',updated_ms=? WHERE fact_id=?", (millis(), fact_id))
    finally:
        store.close()

consolidate_app = typer.Typer(help="Consolidate person knowledge on explicit database copies")
knowledge_app.add_typer(consolidate_app, name="consolidate")


@consolidate_app.command("run")
def knowledge_consolidate_run(
    knowledge_db: Path = typer.Option(..., "--knowledge-db"),
    history_db: Path = typer.Option(..., "--history-db"),
    people_db: Path = typer.Option(..., "--people-db"),
    persons: str | None = typer.Option(None, "--persons"),
    all_eligible: bool = typer.Option(False, "--all-eligible"),
    max_persons: int | None = typer.Option(None, "--max-persons"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    live: bool = typer.Option(False, "--live"),
) -> None:
    """Resumable copy consolidation; real runtime paths require explicit --live."""
    from yeoman_gateway.knowledge._consolidation_cli import run_copy
    try:
        report = run_copy(knowledge_db=knowledge_db, history_db=history_db, people_db=people_db,
            persons=persons, all_eligible=all_eligible, max_persons=max_persons, dry_run=dry_run, live=live)
    except Exception:
        _line('knowledge_consolidation error=invalid_input_or_unavailable')
        raise typer.Exit(2) from None
    _line(report.line())
    if report.failures:
        raise typer.Exit(2)
