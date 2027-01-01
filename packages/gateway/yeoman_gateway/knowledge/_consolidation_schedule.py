"""Nightly discovery and bounded consolidation in the existing capture worker loop."""
from __future__ import annotations

import asyncio
import bisect
import json
import time
from dataclasses import replace
from typing import Any

from loguru import logger

from yeoman_gateway.history.queries import HistoryQueries
from yeoman_gateway.knowledge._consolidation import DAY_MS, Unparseable
from yeoman_gateway.knowledge._consolidation_discovery import (
    binding_rows,
    candidates,
    discovery_page,
    merge_page,
    states,
    watermark_json,
)
from yeoman_gateway.knowledge._consolidation_inputs import (
    CANDIDATE_PAGE_SIZE,
    ConsolidationInputs,
    PersonBatch,
)
from yeoman_gateway.knowledge._consolidation_run import ConsolidationReport, PersonConsolidator


def eligible(inputs: Any, store: Any, *, limit: int, all_eligible: bool = True) -> tuple[str, ...]:
    state = states(store)
    bindings = json.dumps(binding_rows(inputs.directory._index(), inputs.directory._evidence(inputs.reader)))
    watermarks = watermark_json(state)
    totals, cursor = {}, ''
    while True:
        rows, next_cursor = discovery_page(inputs.queries, bindings, watermarks, cursor)
        merge_page(totals, rows)
        if next_cursor is None:
            break
        cursor = next_cursor
    live = {str(pid) for pid in inputs.persons()}
    return candidates(totals, {p: r for p, r in state.items() if p in live},
                      limit=limit, all_eligible=all_eligible)


DISCOVERY_BUDGET_SECONDS = 5.0
# Two candidate proofs plus reply context target <250 ms at the measured volume.
# Leave scheduler/SQLite headroom below the one-second hard callback ceiling.
SNAPSHOT_BUDGET_SECONDS = 0.8
# Evidence is loaded in pages of message IDs. Every page resolves the person again
# (about 0.1 s on the real history), so a page reads messages until LOAD_PAGE_SECONDS
# have passed. A page that still misses the deadline is retried in halves.
PREPARE_PAGE_SIZE = 64
LOAD_PAGE_SECONDS = 0.15
# Finding candidates reads message-ID slices. On the real history a 5000-ID slice takes
# 0.15-0.75 s in an idle process, but live the callback shares the GIL with a gateway that
# keeps about half a core busy, and then slices overran for 4-6 of 20 people (measured
# 2027-01-01). A slice that misses the deadline is retried in halves, and the size grows
# back once a slice fits.
# A busy Knowledge lock is waited for outside the History lease, then retried.
KNOWLEDGE_BUSY_RETRIES = 3
KNOWLEDGE_BUSY_WAIT_SECONDS = 5.0


class SnapshotOverrunError(Exception):
    """Content-free cooperative deadline, including SQLite VM interruption."""

    def __init__(self, reason: str = 'deadline') -> None:
        super().__init__(reason)
        self.reason = reason


def _wait_until_free(lock: Any, timeout: float) -> None:
    if lock.acquire(timeout=timeout):
        lock.release()


async def short_snapshot(worker: Any, callback: Any, *, deadline: float | None = None):
    lock = worker._knowledge._store._lock
    for attempt in range(KNOWLEDGE_BUSY_RETRIES + 1):
        try:
            return await _short_snapshot_once(worker, callback, deadline=deadline)
        except SnapshotOverrunError as exc:
            if exc.reason != 'knowledge_busy' or attempt == KNOWLEDGE_BUSY_RETRIES:
                raise
            wait = KNOWLEDGE_BUSY_WAIT_SECONDS
            if deadline is not None:
                wait = min(wait, deadline - time.monotonic())
            if wait <= 0:
                raise
            # The callback never ran; wait without holding History, then retry.
            await asyncio.to_thread(_wait_until_free, lock, wait)
    raise AssertionError('unreachable')


async def _short_snapshot_once(worker: Any, callback: Any, *, deadline: float | None = None):
    def bounded(snapshot):
        until = min(deadline if deadline is not None else float('inf'), time.monotonic() + SNAPSHOT_BUDGET_SECONDS)
        def expired():
            return time.monotonic() >= until
        def check():
            if expired():
                raise SnapshotOverrunError()
        connection = snapshot.connection
        connection.set_progress_handler(expired, 1000)
        try:
            check()
            worker._check(snapshot)
            store = worker._knowledge._store
            # Never wait for another Knowledge operation while owning history.
            if not store._lock.acquire(blocking=False):
                raise SnapshotOverrunError('knowledge_busy')
            try:
                with store.transaction():
                    store._conn.set_progress_handler(expired, 1000)
                    try:
                        result = callback(snapshot)
                        check()
                    finally:
                        store._conn.set_progress_handler(None, 0)
                return result
            finally:
                store._lock.release()
        except Exception:
            # Directory/source adapters may wrap SQLite's interrupted error.
            if expired():
                raise SnapshotOverrunError() from None
            raise
        finally:
            connection.set_progress_handler(None, 0)
    try:
        return await worker.projector.worker_snapshot(bounded)
    finally:
        # Release admission and let projection/readers run between every callback.
        await asyncio.sleep(0)


async def discover_live(worker: Any, *, now_ms: int, limit: int) -> tuple[str, ...]:
    deadline = time.monotonic() + DISCOVERY_BUDGET_SECONDS
    def check():
        if time.monotonic() >= deadline:
            raise SnapshotOverrunError()
    service = worker._knowledge
    state = states(service._store)
    watermarks = watermark_json(state)
    def material(snapshot):
        inputs = ConsolidationInputs(HistoryQueries(snapshot), service.people, now_ms=now_ms)
        return snapshot.generation, service.people._index(), service.people._evidence(inputs.reader)
    generation, index, evidence = await short_snapshot(worker, material, deadline=deadline)
    bindings = json.dumps(await asyncio.to_thread(binding_rows, index, evidence, check))
    check()
    totals, cursor = {}, ''
    while True:
        check()
        def page(snapshot):
            if generation is not None and snapshot.generation != generation:
                raise SnapshotOverrunError('generation_changed')
            return snapshot.generation, discovery_page(HistoryQueries(snapshot), bindings, watermarks, cursor)
        generation, (rows, next_cursor) = await short_snapshot(worker, page, deadline=deadline)
        merge_page(totals, rows)
        if next_cursor is None:
            break
        cursor = next_cursor
    check()
    live = {str(pid) for pid in index.terminal_ids}
    return candidates(totals, {p: r for p, r in state.items() if p in live}, limit=limit)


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

    try:
        persons = await discover_live(worker, now_ms=now_ms, limit=settings.persons_per_night)
    except SnapshotOverrunError as exc:
        store.set_meta('consolidation_last_night', str(day))
        logger.warning('knowledge_consolidation discovery_overrun budget_seconds={} reason={}',
                       DISCOVERY_BUDGET_SECONDS, exc.reason)
        return
    with store.transaction():
        for person in persons:
            store.execute("INSERT INTO knowledge_jobs VALUES (?,?,?,'person_consolidation','[]','consolidate/1','queued',NULL,0,?,?,?)"
                " ON CONFLICT(job_id) DO UPDATE SET state='queued',due_ms=excluded.due_ms,updated_ms=excluded.updated_ms",
                ('consolidation-night:' + person, service.workspace_id, person, now_ms, now_ms, now_ms))

    for person in persons:
        if worker._cancel.is_set():
            break
        if settings.token_budget is not None and total.tokens >= settings.token_budget:
            break
        if settings.runtime_budget_seconds is not None and time.monotonic() - started >= settings.runtime_budget_seconds:
            break
        prepared: list[PersonBatch] = []
        prepare_generation = None
        prepared_after = None
        def prepare(snapshot, read):
            nonlocal prepare_generation, prepared_after
            if prepare_generation is not None and snapshot.generation != prepare_generation:
                raise SnapshotOverrunError('generation_changed')
            with worker.producer.scope(snapshot) as (queries, sources):
                runner = PersonConsolidator(service, inputs=ConsolidationInputs(queries, service.people, now_ms=now_ms),
                    sources=sources, extractor=None, settings=settings, now_ms=now_ms)
                after = runner.watermark(person)
                if prepared_after is not None and after != prepared_after:
                    raise SnapshotOverrunError('watermark_changed')
                result = read(runner, after)
                prepare_generation, prepared_after = snapshot.generation, after
                return result
        def check_runtime():
            if settings.runtime_budget_seconds is not None and time.monotonic() - started >= settings.runtime_budget_seconds:
                raise SnapshotOverrunError('runtime_budget')
        phase = 'prepare_find'
        try:
            # Find all candidate keys once, in bounded slices. The generation fence
            # keeps them valid while their evidence is then loaded a few at a time.
            keys: list[tuple[int, str]] = []
            cursor: str | None = ''
            slice_size = CANDIDATE_PAGE_SIZE
            while cursor is not None:
                if worker._cancel.is_set():
                    return
                check_runtime()
                def find(runner, after, cursor=cursor, size=slice_size):
                    return runner.inputs.candidate_page(person, after=after, cursor=cursor, size=size)
                try:
                    found, cursor = await short_snapshot(worker, lambda snapshot, read=find: prepare(snapshot, read))
                except SnapshotOverrunError as exc:
                    if exc.reason != 'deadline' or slice_size == 1:
                        raise
                    slice_size //= 2
                    continue
                keys.extend(found)
                slice_size = min(CANDIDATE_PAGE_SIZE, slice_size * 2)
            keys.sort()
            phase = 'prepare_load'
            active = []
            start, size = 0, PREPARE_PAGE_SIZE
            while start < len(keys):
                ids = tuple(message_id for _, message_id in keys[start:start + size])
                remaining = settings.messages_per_run - sum(len(p.evidence) for p in prepared)
                if remaining <= 0:
                    break
                if worker._cancel.is_set():
                    return
                check_runtime()
                def load(runner, after, ids=ids, remaining=remaining):
                    return runner.inputs.select(person, after=after, cap=remaining, message_ids=ids,
                        stop_at=time.monotonic() + LOAD_PAGE_SECONDS), runner.active(person)
                try:
                    part, active = await short_snapshot(worker, lambda snapshot, read=load: prepare(snapshot, read))
                except SnapshotOverrunError as exc:
                    if exc.reason != 'deadline' or size == 1:
                        raise
                    size //= 2
                    continue
                prepared.append(part)
                # Keys are sorted like select() reads them, so a stop leaves a suffix.
                start = bisect.bisect_right(keys, part.scanned_to, lo=start) if part.scanned_to else start + len(ids)
            batch = PersonBatch(person, tuple(e for p in prepared for e in p.evidence),
                tuple({r['message_id']: r for p in prepared for r in p.context}.values()),
                next((p.watermark for p in reversed(prepared) if p.evidence), prepared_after),
                tuple(f for p in prepared for f in p.fingerprints))
        except SnapshotOverrunError as exc:
            logger.warning('knowledge_consolidation snapshot_overrun phase={} reason={}', phase, exc.reason)
            continue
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
            try:
                await short_snapshot(worker, recompute)
            except SnapshotOverrunError as exc:
                logger.warning('knowledge_consolidation snapshot_overrun phase=recompute reason={}', exc.reason)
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
            if snapshot.generation != prepare_generation:
                raise SnapshotOverrunError('generation_changed')
            with worker.producer.scope(snapshot) as (queries, sources):
                inputs = ConsolidationInputs(queries, service.people, now_ms=now_ms)
                original_select = inputs.select
                # The selected evidence is revalidated by run() against this fresh lease.
                inputs.select = lambda pid, **kw: batch if pid == person else original_select(pid, **kw)
                runner = PersonConsolidator(service, inputs=inputs, sources=sources, extractor=Replay(), settings=settings, now_ms=now_ms)
                if runner.watermark(person) != prepared_after:
                    raise SnapshotOverrunError('watermark_changed')
                report = runner.run(person)
                with store.transaction():
                    store.execute("UPDATE knowledge_jobs SET state=?,attempts=attempts+1,updated_ms=?,reason=? WHERE job_id=?",
                        ('failed' if report.failures else 'done', now_ms, 'failed' if report.failures else 'ok', 'consolidation-night:' + person))
                attempts = store.scalar("SELECT MAX(attempts) FROM knowledge_jobs WHERE kind='person_consolidation' AND scope_key=?", (person,)) or 0
                if report.failures and attempts >= 3:
                    logger.warning('knowledge_consolidation alert=job_failed_three_times')
                return report
        try:
            report = await short_snapshot(worker, publish)
        except SnapshotOverrunError as exc:
            logger.warning('knowledge_consolidation snapshot_overrun phase=publish reason={}', exc.reason)
            continue
        report.tokens = worker.consolidation_extractor.tokens - previous_tokens
        add_report(total, report)
    if not worker._cancel.is_set():
        store.set_meta('consolidation_last_night', str(day))
    total.runtime_ms = int((time.monotonic() - started) * 1000)
    logger.info(total.line())
