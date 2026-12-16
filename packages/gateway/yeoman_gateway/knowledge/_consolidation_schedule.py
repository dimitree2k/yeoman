"""Nightly discovery and bounded consolidation in the existing capture worker loop."""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any

from loguru import logger

from yeoman_gateway.knowledge._consolidation import DAY_MS, Unparseable
from yeoman_gateway.knowledge._consolidation_inputs import ConsolidationInputs
from yeoman_gateway.knowledge._consolidation_run import ConsolidationReport, PersonConsolidator


def eligible(inputs: Any, store: Any, *, limit: int, all_eligible: bool = True) -> tuple[str, ...]:
    ordered = []
    for person in inputs.persons():
        pid = str(person)
        state = store.query_one('SELECT * FROM knowledge_consolidation_state WHERE person_id=?', (pid,)) if store.has_table('knowledge_consolidation_state') else None
        after = (state['watermark_sent_ms'], state['watermark_message_id']) if state else (0, '')
        batch = inputs.first_new(pid, after=after) if hasattr(inputs, 'first_new') else inputs.select(pid, after=after, cap=20)
        if not batch.evidence:
            if state is not None and state['digest_statement_id']:
                ordered.append(((1, state['last_run_ms'], after[1]), pid))
            continue
        # First backfill requires 20 verified authored messages; reported evidence does
        # not confer eligibility. Incremental persons can have fewer new messages.
        if state is None and all_eligible:
            count = inputs.verified_count(pid) if hasattr(inputs, 'verified_count') else sum(
                e.person_id == pid and e.sender_basis in ('native_identifier', 'owner_attested')
                for e in inputs.select(pid, after=(0, ''), cap=500).evidence)
            if count < 20:
                continue
        ordered.append(((0, batch.evidence[0].sent_ms, batch.evidence[0].message_id), pid))
    return tuple(pid for _, pid in sorted(ordered)[:limit])


def add_report(total: ConsolidationReport, report: ConsolidationReport) -> None:
    for key in ('persons', 'inserted', 'corroborated', 'superseded', 'unclear', 'digests',
                'failures', 'unparseable', 'calls', 'tokens', 'runtime_ms', 'failed_three_times'):
        setattr(total, key, getattr(total, key) + getattr(report, key))
    total.dropped.update(report.dropped)


async def run_live_pass(worker: Any, *, now_ms: int) -> None:
    settings = getattr(worker, 'consolidation_settings', None)
    if settings is None or settings.mode == 'off' or worker._knowledge.people is None:
        return
    service, store = worker._knowledge, worker._knowledge._store
    day = now_ms // DAY_MS
    if store.int_meta('consolidation_last_night', -1) == day:
        return
    store.ensure_consolidation_schema()
    started = time.monotonic()
    total = ConsolidationReport.for_settings(settings)

    def discover(snapshot):
        worker._check(snapshot)
        inputs = ConsolidationInputs(__import__('yeoman_gateway.history.queries', fromlist=['HistoryQueries']).HistoryQueries(snapshot), service.people, now_ms=now_ms)
        persons = eligible(inputs, store, limit=settings.persons_per_night)
        with store.transaction():
            for person in persons:
                store.execute("INSERT INTO knowledge_jobs VALUES (?,?,?,'person_consolidation','[]','consolidate/1','queued',NULL,0,?,?,?)"
                    " ON CONFLICT(job_id) DO UPDATE SET state='queued',due_ms=excluded.due_ms,updated_ms=excluded.updated_ms",
                    ('consolidation-night:' + person, service.workspace_id, person, now_ms, now_ms, now_ms))
        return persons

    persons = await worker.projector.worker_snapshot(discover)
    for person in persons:
        if worker._cancel.is_set():
            break
        if settings.token_budget is not None and total.tokens >= settings.token_budget:
            break
        if settings.runtime_budget_seconds is not None and time.monotonic() - started >= settings.runtime_budget_seconds:
            break
        def prepare(snapshot):
            worker._check(snapshot)
            with worker.producer.scope(snapshot) as (queries, sources):
                runner = PersonConsolidator(service, inputs=ConsolidationInputs(queries, service.people, now_ms=now_ms),
                    sources=sources, extractor=None, settings=settings, now_ms=now_ms)
                return runner.inputs.select(person, after=runner.watermark(person), cap=settings.messages_per_run), runner.active(person)
        batch, active = await worker.projector.worker_snapshot(prepare)
        if not batch.evidence:
            def recompute(snapshot):
                worker._check(snapshot)
                with worker.producer.scope(snapshot) as (queries, sources):
                    runner = PersonConsolidator(service, inputs=ConsolidationInputs(queries, service.people, now_ms=now_ms),
                        sources=sources, extractor=None, settings=settings, now_ms=now_ms)
                    with store.transaction():
                        runner.rebuild(person)
                        store.execute('UPDATE knowledge_consolidation_state SET last_run_ms=? WHERE person_id=?', (now_ms, person))
                        store.execute("UPDATE knowledge_jobs SET state='done',updated_ms=? WHERE job_id=?", (now_ms, 'consolidation-night:' + person))
            await worker.projector.worker_snapshot(recompute)
            continue
        # No model call retains a history snapshot or Knowledge transaction.
        responses = []
        current = batch
        previous_tokens = worker.consolidation_extractor.tokens
        for attempt in range(2):
            try:
                if settings.token_budget is not None:
                    worker.consolidation_extractor.call_token_budget = settings.token_budget - total.tokens - (worker.consolidation_extractor.tokens - previous_tokens)
                response = await asyncio.to_thread(worker.consolidation_extractor, current, active)
                responses.append(response)
                break
            except Unparseable as exc:
                responses.append(exc)
                prefix = current.evidence[:max(1, len(current.evidence) // 2)]
                current = replace(current, evidence=prefix, watermark=(prefix[-1].sent_ms, prefix[-1].message_id))
            except Exception as exc:
                responses.append(exc)
                break
        class Replay:
            tokens = 0
            def __call__(self, batch, active):
                result = responses.pop(0)
                if isinstance(result, Exception):
                    raise result
                return result
        def publish(snapshot):
            worker._check(snapshot)
            with worker.producer.scope(snapshot) as (queries, sources):
                inputs = ConsolidationInputs(queries, service.people, now_ms=now_ms)
                original_select = inputs.select
                # The selected evidence is revalidated by run() against this fresh lease.
                inputs.select = lambda pid, **kw: batch if pid == person else original_select(pid, **kw)
                runner = PersonConsolidator(service, inputs=inputs, sources=sources, extractor=Replay(), settings=settings, now_ms=now_ms)
                report = runner.run(person)
                with store.transaction():
                    store.execute("UPDATE knowledge_jobs SET state=?,attempts=attempts+1,updated_ms=?,reason=? WHERE job_id=?",
                        ('failed' if report.failures else 'done', now_ms, 'failed' if report.failures else 'ok', 'consolidation-night:' + person))
                attempts = store.scalar("SELECT MAX(attempts) FROM knowledge_jobs WHERE kind='person_consolidation' AND scope_key=?", (person,)) or 0
                if report.failures and attempts >= 3:
                    logger.warning('knowledge_consolidation alert=job_failed_three_times')
                return report
        report = await worker.projector.worker_snapshot(publish)
        report.tokens = worker.consolidation_extractor.tokens - previous_tokens
        add_report(total, report)
    if not worker._cancel.is_set():
        store.set_meta('consolidation_last_night', str(day))
    total.runtime_ms = int((time.monotonic() - started) * 1000)
    logger.info(total.line())
