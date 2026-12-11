"""Offline synthetic Knowledge read benchmark."""

from __future__ import annotations

import json
import resource
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

__all__ = ["BenchmarkReport", "SnapshotError", "benchmark_profiles"]


class SnapshotError(Exception):
    """A refused or failed benchmark. Carries a stable reason code."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


# ── benchmark ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class BenchmarkReport:
    people: int
    statements: int
    iterations: int
    p50_ms: float
    p95_ms: float
    max_ms: float
    peak_rss_mib: float
    database_bytes: int
    samples_ms: tuple[float, ...] = field(default=())

    @property
    def within_latency_budget(self) -> bool:
        """The agreed ``< 200 ms p95`` target, measured rather than faked."""
        return self.p95_ms < 200.0


def benchmark_profiles(
    *,
    target: Path,
    people: int = 1000,
    statements: int = 10000,
    iterations: int = 200,
    seed: int = 20260921,
) -> BenchmarkReport:
    """Synthetic local profile/alias read benchmark.  No network, no model.

    Builds a throwaway database with ``people`` people and ``statements`` facets, warms
    up, then times a fixed number of alias and profile reads.  Reports p50/p95/max and the
    Linux peak RSS from :mod:`resource`.  The ``< 200 ms p95`` and ``+256 MiB`` acceptance
    numbers are measured on the real device, never asserted as a wall-clock CI test.
    """
    from yeoman_gateway.knowledge._store import KnowledgeStore

    if people < 1 or statements < people:
        raise SnapshotError("invalid_benchmark_shape", "people must be >= 1 and <= statements")
    db_path = Path(target).expanduser()
    if db_path.suffix != ".db":
        db_path = db_path / "benchmark.db"
    if db_path.exists():
        raise SnapshotError("target_exists", f"refusing to overwrite {db_path}")
    db_path.parent.mkdir(parents=True, exist_ok=True)
    store = KnowledgeStore(db_path)
    try:
        with store.transaction():
            _seed_benchmark(store, people=people, statements=statements, seed=seed)
        samples = _time_profile_reads(store, iterations=iterations, people=people)
        size = db_path.stat().st_size
    finally:
        store.close()
    return BenchmarkReport(
        people=people,
        statements=statements,
        iterations=iterations,
        p50_ms=round(statistics.median(samples), 3),
        p95_ms=round(_percentile(samples, 0.95), 3),
        max_ms=round(max(samples), 3),
        peak_rss_mib=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2),
        database_bytes=int(size),
        samples_ms=tuple(round(item, 3) for item in samples),
    )


def _seed_benchmark(store: Any, *, people: int, statements: int, seed: int) -> None:
    """Deterministic synthetic rows: same seed, same database content."""
    import random

    rng = random.Random(seed)
    person_ids: list[str] = []
    for index in range(people):
        person_id = f"bench-person-{index:06d}"
        person_ids.append(person_id)
        store.execute(
            "INSERT INTO contacts (id, display_name, phone_number, is_owner, created_at,"
            " updated_at, revision, status, preferred_name_visibility)"
            " VALUES (?, ?, NULL, 0, '2026-01-01T00:00:00+00:00',"
            " '2026-01-01T00:00:00+00:00', 1, 'active', 'public')",
            (person_id, f"Synthetic Person {index}"),
        )
        store.execute(
            "INSERT INTO knowledge_identifier_bindings (binding_id, channel, kind,"
            " namespace, value, person_id, status, valid_from_ms, valid_until_ms,"
            " observed_at_ms, evidence_ref, mapping_verified, revision, created_ms,"
            " updated_ms) VALUES (?, 'whatsapp', 'phone_jid', 'bench', ?, ?, 'active',"
            " 1, 0, 1, 'bench-evidence', 1, 1, 1, 1)",
            (f"bench-binding-{index:06d}", f"4917{index:07d}@s.whatsapp.net", person_id),
        )
        store.execute(
            "INSERT INTO contact_aliases (contact_id, alias, source, first_seen, last_seen,"
            " alias_kind, normalized_alias, scope_key, status, address_allowed,"
            " is_preferred, revision) VALUES (?, ?, 'observed', 'now', 'now',"
            " 'nickname', ?, 'global', 'confirmed', 1, 0, 1)",
            (person_id, f"nick{index}", f"nick{index}"),
        )
    for index in range(statements):
        person_id = person_ids[index % people]
        statement_id = f"bench-statement-{index:07d}"
        store.execute(
            "INSERT INTO memory2_nodes (id, workspace_id, scope_type, scope_key, sector,"
            " kind, content, content_norm, content_hash, salience, confidence, source,"
            " created_at, updated_at, is_deleted) VALUES (?, 'bench', 'chat',"
            " 'channel:whatsapp:chat:bench', 'semantic', 'fact', ?, ?, ?, 0.5, 0.5,"
            " 'bench', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00', 0)",
            (
                statement_id,
                f"Synthetic fact {index} about residence and hobbies.",
                f"synthetic fact {index} about residence and hobbies.",
                f"hash-{index:07d}",
            ),
        )
        store.execute(
            "INSERT INTO knowledge_statements (statement_id, workspace_id, scope_key,"
            " author_principal, status, visibility_scope, group_rule, valid_from_ms,"
            " extractor_version, content_hash, dedupe_key, created_ms, updated_ms,"
            " supersession_reason, time_basis, time_precision)"
            " VALUES (?, 'bench', 'channel:whatsapp:chat:bench', 'bench-actor',"
            " 'assertion', 'chat_shared', 'chat_members_at_source', 1, 'bench', ?, ?, 1, 1,"
            " 'unknown', 'stored', 'unknown')",
            (statement_id, f"hash-{index:07d}", f"dedupe-{index:07d}"),
        )
        store.execute(
            "INSERT INTO knowledge_statement_people (statement_id, person_id, role,"
            " evidence_source_id, evidence_revision, attribution, created_ms, status,"
            " resolution_reason) VALUES (?, ?, 'subject', ?, 1, 'extracted', 1, 'active',"
            " 'proven_active_binding')",
            (statement_id, person_id, f"bench-event-{index:07d}"),
        )
        store.execute(
            "INSERT INTO knowledge_person_attributes (statement_id, person_id,"
            " attribute_key, value_json, value_key, polarity, revision, created_ms,"
            " updated_ms) VALUES (?, ?, ?, ?, ?, 'positive', 1, 1, 1)",
            (
                statement_id,
                person_id,
                rng.choice(("residence", "hobby", "interest", "preference")),
                json.dumps({"text": f"value-{index}", "precision": "unknown"}),
                f"value-{index}",
            ),
        )
        store.execute(
            "INSERT INTO memory2_nodes_fts (entry_id, content) VALUES (?, ?)",
            (statement_id, f"synthetic fact {index} about residence and hobbies."),
        )


def _time_profile_reads(store: Any, *, iterations: int, people: int) -> list[float]:
    """Warm up, then time local alias and profile reads only.  No provider in the loop."""
    sample_people = [f"bench-person-{index:06d}" for index in range(min(people, 16))]
    statements_sql = (
        "SELECT s.statement_id FROM knowledge_statements s"
        " WHERE s.status = 'assertion' ORDER BY s.created_ms DESC LIMIT 20"
    )
    aliases_sql = (
        "SELECT a.alias, a.status FROM contact_aliases a"
        " WHERE a.contact_id = ? AND a.scope_key = 'global' ORDER BY a.alias LIMIT 5"
    )
    facets_sql = (
        "SELECT a.attribute_key, a.value_key FROM knowledge_person_attributes a"
        " WHERE a.person_id = ? ORDER BY a.attribute_key, a.value_key LIMIT 5"
    )
    for _ in range(10):
        store.query(statements_sql)
        for person_id in sample_people:
            store.query(aliases_sql, (person_id,))
            store.query(facets_sql, (person_id,))
    samples: list[float] = []
    for _ in range(max(1, iterations)):
        started = time.perf_counter()
        store.query(statements_sql)
        for person_id in sample_people:
            store.query(aliases_sql, (person_id,))
            store.query(facets_sql, (person_id,))
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples


def _percentile(samples: list[float], fraction: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]
