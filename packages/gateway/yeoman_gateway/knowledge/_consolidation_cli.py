"""Explicit-path offline entry point. Content-free output only."""
from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Any

from yeoman_gateway.knowledge._consolidation_run import ConsolidationReport


def check_paths(paths: tuple[Path, ...], *, live: bool = False) -> tuple[Path, ...]:
    resolved = tuple(p.expanduser().resolve() for p in paths)
    protected = (Path('/home/dm/.yeoman'), Path.home() / '.yeoman')
    if not live and any(p == root or root in p.parents for p in resolved for root in protected):
        raise ValueError('live_paths_require_live')
    if len(set(resolved)) != len(resolved):
        raise ValueError('distinct_paths_required')
    if any(not p.is_file() for p in resolved):
        raise ValueError('explicit_existing_databases_required')
    return resolved


def run_copy(*, knowledge_db: Path, history_db: Path, people_db: Path, persons: str | None,
             all_eligible: bool, max_persons: int | None, dry_run: bool, live: bool = False,
             config: Any = None) -> ConsolidationReport:
    import time

    from yeoman_shared.config.schema import ConsolidationConfig

    from yeoman_gateway.history.queries import HistoryQueries
    from yeoman_gateway.history.reader import HistorySnapshot
    from yeoman_gateway.knowledge._consolidation_extract import ConsolidationExtractor
    from yeoman_gateway.knowledge._consolidation_inputs import ConsolidationInputs
    from yeoman_gateway.knowledge._consolidation_run import PersonConsolidator
    from yeoman_gateway.knowledge._consolidation_schedule import add_report, eligible
    from yeoman_gateway.knowledge._history_sources import HistoryKnowledgeSources
    from yeoman_gateway.knowledge._store import KnowledgeStore
    from yeoman_gateway.knowledge.api import KnowledgeService, readonly_database
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    from yeoman_gateway.people.resolver import PeopleResolver

    knowledge_db, history_db, people_db = check_paths((knowledge_db, history_db, people_db), live=live)
    if bool(persons) == bool(all_eligible):
        raise ValueError('choose_persons_or_all_eligible')
    if config is None and not dry_run:
        from yeoman_shared.config.loader import load_config
        config = load_config()
    settings = config.knowledge.consolidation.model_copy(update={'mode': 'shadow'}) if config else ConsolidationConfig(mode='shadow')
    limit = max_persons if max_persons is not None else settings.persons_per_night
    if not 1 <= limit <= 1000:
        raise ValueError('invalid_max_persons')
    started = time.monotonic()
    now_ms = int(time.time() * 1000)
    report = ConsolidationReport.for_settings(settings)
    report.person_cap = limit
    with ExitStack() as stack:
        if live:
            import sqlite3
            from contextlib import closing
            connection = stack.enter_context(closing(sqlite3.connect(history_db.as_uri() + '?mode=ro', uri=True)))
            connection.execute('PRAGMA query_only=ON')
            connection.execute('BEGIN')
        else:
            for path in (knowledge_db, people_db):
                with readonly_database(path):
                    pass
            connection = stack.enter_context(readonly_database(history_db))
        queries = HistoryQueries(HistorySnapshot(1, (), connection))
        directory = PeopleResolver(people_db, immutable=True)
        stack.callback(directory.close)
        # Dry runs cannot even migrate or create WAL files in Knowledge.
        store = KnowledgeStore(knowledge_db, create=False, readonly=dry_run)
        stack.callback(store.close)
        inputs = ConsolidationInputs(queries, directory, now_ms=now_ms)
        if not dry_run:
            store.ensure_consolidation_schema()
        selected = tuple(dict.fromkeys(str(int(v.strip())) for v in persons.split(',')))[:limit] if persons else eligible(inputs, store, limit=limit)
        if any(int(v) not in inputs.persons() for v in selected):
            raise ValueError('unknown_directory_person')
        if dry_run:
            report.persons = len(selected)
            report.runtime_ms = int((time.monotonic() - started) * 1000)
            return report
        workspaces = store.query('SELECT DISTINCT workspace_id FROM knowledge_statements')
        if len(workspaces) > 1:
            raise ValueError('single_workspace_required')
        service = KnowledgeService(store=store, workspace_id=workspaces[0][0] if workspaces else 'evaluation-empty',
            source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None), people=directory)
        sources = HistoryKnowledgeSources(queries, {}, service.history_source_ledger, service._legacy_authority)
        if config is None:
            from yeoman_shared.config.loader import load_config
            config = load_config()
        extractor = ConsolidationExtractor(config)
        with service.history_scope(queries, sources):
            runner = PersonConsolidator(service, inputs=inputs, sources=sources, extractor=extractor, settings=settings, now_ms=now_ms)
            for person in selected:
                if settings.token_budget is not None and report.tokens >= settings.token_budget:
                    break
                if settings.runtime_budget_seconds is not None and time.monotonic() - started >= settings.runtime_budget_seconds:
                    break
                runner.settings = settings.model_copy(update={'token_budget': settings.token_budget - report.tokens}) if settings.token_budget is not None else settings
                add_report(report, runner.run(person))
    report.runtime_ms = int((time.monotonic() - started) * 1000)
    return report
