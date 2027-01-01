"""Synthetic set-based discovery and bounded lease regressions."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from yeoman_gateway.history.live import HistoryBoundary
from yeoman_gateway.history.queries import HistoryQueries
from yeoman_gateway.knowledge._consolidation_discovery import binding_rows, discovery_page
from yeoman_gateway.knowledge._consolidation_inputs import ConsolidationInputs
from yeoman_gateway.knowledge._consolidation_schedule import (
    SnapshotOverrunError,
    discover_live,
    eligible,
    run_live_pass,
    short_snapshot,
)
from yeoman_gateway.knowledge._store import KnowledgeStore
from yeoman_gateway.people.bridges import history_person
from yeoman_shared.config.schema import ConsolidationConfig

from tests.gateway.people.resolver_fixtures import DirectoryCase


@pytest.fixture
def case(tmp_path):
    value = DirectoryCase(tmp_path, identities=False)
    yield value
    value.close()


def add_messages(case, people, count):
    case.hdb.executemany(
        "INSERT INTO messages(message_id,channel,chat_id,sender_contact_id,sender_identifier,"
        "sender_basis,direction,sent_ms,time_certainty,text,provenance,source_refs)"
        " VALUES (?,'whatsapp','g@g.us',?,?,'native_identifier','in',?,'native','synthetic','native','[]')",
        [(f'm{i:07}', str(people[i % len(people)]),
          f'{4915000000000 + people[i % len(people)]}@s.whatsapp.net', i + 1)
         for i in range(count)])


def worker_for(case, store):
    durations = []
    class Projector:
        inside = False
        async def worker_snapshot(self, callback):
            snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
            start = time.monotonic()
            self.inside = True
            try:
                return callback(snapshot)
            finally:
                durations.append(time.monotonic() - start)
                snapshot.close()
                self.inside = False
    return SimpleNamespace(projector=Projector(), _knowledge=SimpleNamespace(
        people=case.directory, _store=store), _check=lambda s: s.assert_current(1)), durations


def test_eligibility_counts_watermarks_dedup_and_order(case, tmp_path, monkeypatch):
    import yeoman_gateway.knowledge._consolidation_discovery as discovery
    monkeypatch.setattr(discovery, 'PAGE_SIZE', 7)
    people = [case.add_person(f'Synthetic {i}', ids=(('phone', str(4915000000000 + i)),)) for i in range(1, 4)]
    add_messages(case, people, 59)  # 20,20,19; both identifier and contact match.
    store = KnowledgeStore(tmp_path / 'k.db')
    store.ensure_consolidation_schema()
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        inputs = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000)
        assert eligible(inputs, store, limit=3) == ('1', '2')
        with store.transaction():
            store.execute("INSERT INTO knowledge_consolidation_state(person_id,watermark_sent_ms,watermark_message_id) VALUES ('1',1,'m0000000')")
            store.execute("INSERT INTO knowledge_consolidation_state(person_id,watermark_sent_ms,watermark_message_id,digest_statement_id,last_run_ms) VALUES ('3',100,'z','digest',5)")
        assert eligible(inputs, store, limit=3) == ('2', '1', '3')
        assert eligible(inputs, store, limit=1) == ('2',)
    finally:
        snapshot.close()
        store.close()


def test_temporal_bindings_match_bridge(case):
    a = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    b = case.add_person('Synthetic B', ids=(('phone', '4915000000002'),))
    c = case.add_person('Synthetic C')
    case.add_id(a, 'wa_lid', '310001', end=50)
    case.add_id(b, 'wa_lid', '310001', start=50)
    case.add_id(c, 'phone', '4915000000003', hidden=True)
    case.add_id(a, 'history_contact', str(a), start=10, end=90)
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        inputs = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=100)
        rows = binding_rows(case.directory._index(), case.directory._evidence(inputs.reader))
        # Compare attribution at temporal boundaries, including aliases and duplicates.
        for pid in (a, b, c):
            person = history_person(pid, inputs.reader)
            for kind, attrs in [('id', person.identifiers), ('contact', person.contact_intervals)]:
                values = {r[2] for r in rows if r[:2] == (str(pid), kind)} | {v.value for v in attrs}
                for value in values:
                    for at in (0, 9, 10, 49, 50, 89, 90, 100):
                        expected = any(v.value == value and (v.valid_from_ms is None or v.valid_from_ms <= at)
                                       and (v.valid_until_ms is None or at < v.valid_until_ms) for v in attrs)
                        actual = any(p == str(pid) and k == kind and v == value
                                     and (lo is None or lo <= at) and (hi is None or at < hi)
                                     for p, k, v, lo, hi in rows)
                        assert actual == expected, (pid, kind, value, at)
    finally:
        snapshot.close()


def test_sql_rejects_unverified_and_deduplicates_intervals(case):
    pid = case.add_person('Synthetic', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 8)
    case.hdb.execute("UPDATE messages SET sender_basis='push_name' WHERE message_id='m0000001'")
    case.hdb.execute("UPDATE messages SET direction='out' WHERE message_id='m0000002'")
    case.hdb.execute("UPDATE messages SET time_certainty='capture_time_approx' WHERE message_id='m0000003'")
    case.hdb.execute("UPDATE messages SET channel='telegram' WHERE message_id='m0000004'")
    case.hdb.execute("UPDATE messages SET sent_ms=NULL WHERE message_id='m0000005'")
    case.hdb.execute("INSERT INTO message_events(event_id,kind,channel,chat_id,target_message_id,actor_basis,time_certainty,payload_json,provenance,source_refs) VALUES ('d','delete','whatsapp','g@g.us','m0000006','unknown','unknown','{}','native','[]')")
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        rows, cursor = discovery_page(HistoryQueries(snapshot), json.dumps([
            ['1', 'id', '4915000000001@s.whatsapp.net', None, None],
            ['1', 'id', '4915000000001@s.whatsapp.net', 0, 100],
            ['1', 'contact', '1', None, None]]), json.dumps({'1': [1, 'm0000000']}), '')
        assert cursor == 'm0000007'
        assert rows[0]['verified_count'] == 2
        assert (rows[0]['first_ms'], rows[0]['first_id']) == (8, 'm0000007')
    finally:
        snapshot.close()


@pytest.mark.parametrize('wrapped', [False, True])
def test_sql_deadline_interrupts_and_releases_snapshot(case, tmp_path, monkeypatch, wrapped):
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    store = KnowledgeStore(tmp_path / 'k.db')
    worker, durations = worker_for(case, store)
    monkeypatch.setattr(schedule, 'SNAPSHOT_BUDGET_SECONDS', .01)
    def expensive(snapshot):
        try:
            snapshot.connection.execute('WITH RECURSIVE n(x) AS (VALUES(0) UNION ALL SELECT x+1 FROM n WHERE x<100000000) SELECT sum(x) FROM n').fetchone()
        except sqlite3.Error:
            if wrapped:
                from yeoman_gateway.people.resolver import PeopleUnavailable
                raise PeopleUnavailable() from None
            raise
    try:
        async def run():
            with pytest.raises(SnapshotOverrunError):
                await short_snapshot(worker, expensive)
            assert await short_snapshot(worker, lambda s: s.connection.execute('SELECT 1').fetchone()[0]) == 1
        asyncio.run(run())
        assert max(durations) < 1
    finally:
        store.close()


def test_discovery_overrun_logs_once_and_waits_until_next_night(case, tmp_path, monkeypatch):
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    store = KnowledgeStore(tmp_path / 'k.db')
    worker, _ = worker_for(case, store)
    worker.consolidation_settings = ConsolidationConfig(mode='shadow')
    logs = []
    monkeypatch.setattr(schedule.logger, 'warning', lambda *args: logs.append(args))
    monkeypatch.setattr(schedule, 'DISCOVERY_BUDGET_SECONDS', 0)
    try:
        asyncio.run(run_live_pass(worker, now_ms=1000))
        asyncio.run(run_live_pass(worker, now_ms=1001))
        assert len(logs) == 1
        assert logs[0][0].startswith('knowledge_consolidation discovery_overrun ')
        assert store.scalar('SELECT COUNT(*) FROM knowledge_jobs') == 0
        assert store.int_meta('consolidation_last_night', -1) == 0
    finally:
        store.close()


@pytest.mark.perf
def test_discovery_1500_people_20000_messages(case, tmp_path):
    # Setup is outside timing, in transactions; all history is synthetic.
    case.hdb.execute('BEGIN')
    case.writer.execute('BEGIN')
    people = [case.add_person(f'Synthetic {i}', ids=(('phone', str(4915000000000 + i)),)) for i in range(1, 1501)]
    # Skew: 1,000 people have 20 messages each; 500 have no messages.
    add_messages(case, people[:1000], 20000)
    case.hdb.commit()
    case.writer.commit()
    from yeoman_gateway.knowledge._history_upgrade import upgrade_history_knowledge
    source = tmp_path / 'v2.db'
    store = KnowledgeStore(source)
    store.set_meta('migration_complete', '1')
    store.close()
    upgrade_history_knowledge(source=source, target=tmp_path / 'k.db')
    store = KnowledgeStore(tmp_path / 'k.db', create=False)
    case.hdb.execute('UPDATE messages SET native_message_id=message_id')
    store.ensure_consolidation_schema()
    worker, durations = worker_for(case, store)
    try:
        started = time.monotonic()
        result = asyncio.run(discover_live(worker, now_ms=100000, limit=1500))
        elapsed = time.monotonic() - started
        p95 = sorted(durations)[int(.95 * (len(durations) - 1))]
        print(f'discovery_total_s={elapsed:.6f} snapshot_max_s={max(durations):.6f} snapshot_p95_s={p95:.6f} callbacks={len(durations)} candidates={len(result)}')
        assert len(result) == 1000
        assert elapsed <= 5
        assert max(durations) <= 1
        assert p95 <= .250

        # Exercise preparation/publication too, on the same full-volume history.
        # Authored messages are sparse (1,000 rows apart); a cap of 17 forces multiple preparation pages.
        import threading

        from yeoman_gateway.knowledge._history_capture import HistoryCaptureProducer
        from yeoman_gateway.knowledge.api import KnowledgeService
        from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
        service = KnowledgeService(store=store, workspace_id='synthetic', people=case.directory,
            source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None))
        worker._knowledge = service
        worker.producer = HistoryCaptureProducer(service)
        worker._cancel = threading.Event()
        worker.consolidation_settings = ConsolidationConfig(mode='shadow', persons_per_night=1, messages_per_run=17)
        class Extract:
            tokens = 0
            calls = 0
            def __call__(self, batch, active):
                assert not worker.projector.inside
                assert not case.history_reader._snapshots
                assert len(batch.evidence) == 17
                self.calls += 1
                return ()
        worker.consolidation_extractor = Extract()
        durations.clear()
        asyncio.run(run_live_pass(worker, now_ms=100000))
        print(f'live_measured_callbacks={len(durations)} live_measured_max_s={max(durations):.6f}')
        assert worker.consolidation_extractor.calls == 1
        assert store.scalar("SELECT watermark_sent_ms FROM knowledge_consolidation_state WHERE person_id='1'") == 16001
        p95 = sorted(durations)[int(.95 * (len(durations) - 1))]
        print(f'live_snapshot_max_s={max(durations):.6f} live_snapshot_p95_s={p95:.6f} live_callbacks={len(durations)}')
        assert max(durations) <= 1
        assert p95 <= .250
    finally:
        store.close()


def test_prepare_pages_match_full_selection_with_shuffled_ids(case):
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    other = case.add_person('Synthetic B', ids=(('phone', '4915000000002'),))
    add_messages(case, [pid, other], 35)
    # Lexical message-ID order deliberately opposes timestamp order.
    case.hdb.execute('UPDATE messages SET sent_ms=100-sent_ms')
    def select(**kw):
        snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
        try:
            return ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000).select(str(pid), **kw)
        finally:
            snapshot.close()
    def candidate_keys(after):
        snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
        try:
            inputs = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000)
            keys, cursor, slices = [], '', 0
            while cursor is not None:
                found, cursor = inputs.candidate_page(str(pid), after=after, cursor=cursor, size=4)
                keys.extend(found)
                slices += 1
            assert slices > 1
            return sorted(keys)
        finally:
            snapshot.close()
    expected = select(cap=10)
    keys = candidate_keys((0, ''))
    assert len(keys) == len(set(keys)) == 18
    # A watermark excludes everything up to and including itself.
    assert candidate_keys(keys[4]) == keys[5:]
    evidence, fingerprints, context = [], [], {}
    for start in range(0, len(keys), 4):
        part = select(cap=10-len(evidence), message_ids=tuple(k[1] for k in keys[start:start + 4]))
        evidence.extend(part.evidence)
        fingerprints.extend(part.fingerprints)
        context.update({r['message_id']: r for r in part.context})
        if len(evidence) == 10:
            break
    assert start > 0
    assert tuple(evidence) == expected.evidence
    assert tuple(fingerprints) == expected.fingerprints
    assert tuple(context.values()) == expected.context
    assert part.watermark == expected.watermark


def test_candidate_page_and_evidence_load_never_scan_the_whole_history(case):
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 20)
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        inputs = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000)
        executed = []
        original = inputs.queries._rows
        def record(sql, parameters=()):
            executed.append((sql, parameters))
            return original(sql, parameters)
        inputs.queries._rows = record
        keys, cursor = inputs.candidate_page(str(pid), after=(0, ''), size=5)
        assert len(keys) == 5 and cursor == 'm0000004'
        inputs.select(str(pid), message_ids=('m0000001', 'm0000002'), include_context=False)
        slices = [q for q in executed if 'FROM messages_current WHERE message_id' in q[0] and 'json_each' in q[0]]
        assert len(slices) == 2
        for sql, parameters in slices:
            plan = [r[3] for r in case.hdb.execute('EXPLAIN QUERY PLAN ' + sql, parameters)]
            assert any(d.startswith('SEARCH m USING INDEX sqlite_autoindex_messages_1 (message_id') for d in plan), plan
    finally:
        snapshot.close()


def test_live_pass_finds_candidates_once_then_loads_by_id(case, tmp_path, monkeypatch):
    """Every two-message page used to rescan all history and overran the deadline at real volume."""
    from yeoman_gateway.knowledge._history_capture import HistoryCaptureProducer
    from yeoman_gateway.knowledge._history_upgrade import upgrade_history_knowledge
    from yeoman_gateway.knowledge.api import KnowledgeService
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 24)
    case.hdb.execute('UPDATE messages SET native_message_id=message_id')
    source = KnowledgeStore(tmp_path / 'v2.db')
    source.set_meta('migration_complete', '1')
    source.close()
    upgrade_history_knowledge(source=tmp_path / 'v2.db', target=tmp_path / 'k.db')
    store = KnowledgeStore(tmp_path / 'k.db', create=False)
    worker, _ = worker_for(case, store)
    service = KnowledgeService(store=store, workspace_id='synthetic', people=case.directory,
        source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None))
    worker._knowledge = service
    worker.producer = HistoryCaptureProducer(service)
    worker._cancel = threading.Event()
    worker.consolidation_settings = ConsolidationConfig(mode='shadow', persons_per_night=1, messages_per_run=9)
    batches, full_scans = [], []
    class Extract:
        tokens = 0
        calls = 0
        def __call__(self, batch, active):
            batches.append([e.message_id for e in batch.evidence])
            return ()
    worker.consolidation_extractor = Extract()
    original = HistoryQueries._rows
    def record(self, sql, parameters=()):
        if 'instr(' in sql and 'ORDER BY sent_ms' in sql:
            full_scans.append(sql)
        return original(self, sql, parameters)
    monkeypatch.setattr(HistoryQueries, '_rows', record)
    try:
        asyncio.run(run_live_pass(worker, now_ms=100000))
        assert batches == [[f'm{i:07}' for i in range(9)]]
        assert full_scans == []
        assert store.scalar('SELECT watermark_sent_ms FROM knowledge_consolidation_state') == 9
    finally:
        store.close()


@pytest.mark.parametrize(('method', 'phase'), [
    ('candidate_page', 'prepare_find'), ('select', 'prepare_load')])
def test_prepare_overrun_names_the_slow_step(case, tmp_path, monkeypatch, method, phase):
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    from yeoman_gateway.knowledge._history_capture import HistoryCaptureProducer
    from yeoman_gateway.knowledge._history_upgrade import upgrade_history_knowledge
    from yeoman_gateway.knowledge.api import KnowledgeService
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 24)
    source = KnowledgeStore(tmp_path / 'v2.db')
    source.set_meta('migration_complete', '1')
    source.close()
    upgrade_history_knowledge(source=tmp_path / 'v2.db', target=tmp_path / 'k.db')
    store = KnowledgeStore(tmp_path / 'k.db', create=False)
    worker, _ = worker_for(case, store)
    worker._knowledge = KnowledgeService(store=store, workspace_id='synthetic', people=case.directory,
        source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None))
    worker.producer = HistoryCaptureProducer(worker._knowledge)
    worker._cancel = threading.Event()
    worker.consolidation_settings = ConsolidationConfig(mode='shadow', persons_per_night=1)
    logs = []
    monkeypatch.setattr(schedule.logger, 'warning', lambda text, *args: logs.append(text.format(*args)))
    def overrun(self, *args, **kwargs):
        raise SnapshotOverrunError()
    monkeypatch.setattr(ConsolidationInputs, method, overrun)
    try:
        asyncio.run(run_live_pass(worker, now_ms=100000))
        assert logs == [f'knowledge_consolidation snapshot_overrun phase={phase} reason=deadline']
    finally:
        store.close()


def test_slow_load_page_is_retried_in_halves(case, tmp_path, monkeypatch):
    """A page that misses the deadline must not skip the person: it is split, then loaded."""
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    from yeoman_gateway.knowledge._history_capture import HistoryCaptureProducer
    from yeoman_gateway.knowledge._history_upgrade import upgrade_history_knowledge
    from yeoman_gateway.knowledge.api import KnowledgeService
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 24)
    source = KnowledgeStore(tmp_path / 'v2.db')
    source.set_meta('migration_complete', '1')
    source.close()
    upgrade_history_knowledge(source=tmp_path / 'v2.db', target=tmp_path / 'k.db')
    store = KnowledgeStore(tmp_path / 'k.db', create=False)
    worker, _ = worker_for(case, store)
    worker._knowledge = KnowledgeService(store=store, workspace_id='synthetic', people=case.directory,
        source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None))
    worker.producer = HistoryCaptureProducer(worker._knowledge)
    worker._cancel = threading.Event()
    worker.consolidation_settings = ConsolidationConfig(mode='shadow', persons_per_night=1, messages_per_run=20)
    batches, logs, pages = [], [], []
    class Extract:
        tokens = 0
        def __call__(self, batch, active):
            batches.append([e.message_id for e in batch.evidence])
            return ()
    worker.consolidation_extractor = Extract()
    monkeypatch.setattr(schedule.logger, 'warning', lambda text, *args: logs.append(text.format(*args)))
    original = ConsolidationInputs.select
    def select(self, *args, message_ids=None, **kwargs):
        pages.append(len(message_ids))
        if len(message_ids) > 5:
            raise SnapshotOverrunError()
        return original(self, *args, message_ids=message_ids, **kwargs)
    monkeypatch.setattr(ConsolidationInputs, 'select', select)
    monkeypatch.setattr(schedule, 'PREPARE_PAGE_SIZE', 16)
    try:
        asyncio.run(run_live_pass(worker, now_ms=100000))
        assert logs == []
        assert batches == [[f'm{i:07}' for i in range(20)]]
        assert pages[:4] == [16, 8, 4, 4]
    finally:
        store.close()


def test_slow_find_slice_is_retried_in_halves(case, tmp_path, monkeypatch):
    """A cold-cache find slice that misses the deadline must not skip the person."""
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    from yeoman_gateway.knowledge._history_capture import HistoryCaptureProducer
    from yeoman_gateway.knowledge._history_upgrade import upgrade_history_knowledge
    from yeoman_gateway.knowledge.api import KnowledgeService
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 24)
    source = KnowledgeStore(tmp_path / 'v2.db')
    source.set_meta('migration_complete', '1')
    source.close()
    upgrade_history_knowledge(source=tmp_path / 'v2.db', target=tmp_path / 'k.db')
    store = KnowledgeStore(tmp_path / 'k.db', create=False)
    worker, _ = worker_for(case, store)
    worker._knowledge = KnowledgeService(store=store, workspace_id='synthetic', people=case.directory,
        source_authority=RuntimeKnowledgeSources(), policy_authority=RuntimeKnowledgePolicy(engine=None))
    worker.producer = HistoryCaptureProducer(worker._knowledge)
    worker._cancel = threading.Event()
    worker.consolidation_settings = ConsolidationConfig(mode='shadow', persons_per_night=1, messages_per_run=20)
    batches, logs, sizes = [], [], []
    class Extract:
        tokens = 0
        def __call__(self, batch, active):
            batches.append([e.message_id for e in batch.evidence])
            return ()
    worker.consolidation_extractor = Extract()
    monkeypatch.setattr(schedule.logger, 'warning', lambda text, *args: logs.append(text.format(*args)))
    original = ConsolidationInputs.candidate_page
    def candidate_page(self, *args, size, **kwargs):
        sizes.append(size)
        if size > 4:
            raise SnapshotOverrunError()
        return original(self, *args, size=size, **kwargs)
    monkeypatch.setattr(ConsolidationInputs, 'candidate_page', candidate_page)
    monkeypatch.setattr(schedule, 'CANDIDATE_PAGE_SIZE', 16)
    try:
        asyncio.run(run_live_pass(worker, now_ms=100000))
        assert logs == []
        assert batches == [[f'm{i:07}' for i in range(20)]]
        assert sizes[:5] == [16, 8, 4, 8, 4]
    finally:
        store.close()


def test_discovery_plan_uses_primary_and_automatic_join_indexes(case):
    from yeoman_gateway.knowledge._consolidation_discovery import DISCOVERY_SQL
    plan = case.hdb.execute('EXPLAIN QUERY PLAN ' + DISCOVERY_SQL,
        {'cursor': '', 'size': 500, 'bindings': '[]', 'watermarks': '{}'}).fetchall()
    detail = '\n'.join(r[3] for r in plan)
    assert 'sqlite_autoindex_messages_1 (message_id>?)' in detail
    assert 'AUTOMATIC' in detail and 'sender_identifier=?' in detail
    assert 'AUTOMATIC' in detail and 'sender_contact_id=?' in detail


def test_snapshot_deadline_rolls_back_knowledge_writes(case, tmp_path, monkeypatch):
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    store = KnowledgeStore(tmp_path / 'k.db')
    worker, _ = worker_for(case, store)
    clock = [0.0]
    monkeypatch.setattr(schedule.time, 'monotonic', lambda: clock[0])
    def write_then_expire(snapshot):
        with store.transaction():
            store.set_meta('must_rollback', 'yes')
        clock[0] = 2.0
    try:
        with pytest.raises(SnapshotOverrunError):
            asyncio.run(short_snapshot(worker, write_then_expire))
        assert store.scalar("SELECT value FROM knowledge_meta WHERE key='must_rollback'") is None
    finally:
        store.close()


def _hold_knowledge_lock(store, seconds):
    held, release = threading.Event(), threading.Event()
    def hold():
        with store._lock:
            held.set()
            release.wait(seconds)
    thread = threading.Thread(target=hold)
    thread.start()
    assert held.wait(5)
    return thread, release


def test_busy_knowledge_lock_waits_outside_history_then_runs(case, tmp_path):
    store = KnowledgeStore(tmp_path / 'k.db')
    worker, _ = worker_for(case, store)
    thread, release = _hold_knowledge_lock(store, 0.3)
    try:
        # A briefly busy Knowledge lock must not skip the person for the night.
        assert asyncio.run(short_snapshot(worker, lambda s: 'ran')) == 'ran'
        assert not worker.projector.inside
    finally:
        release.set()
        thread.join()
        store.close()


def test_knowledge_lock_busy_past_wait_budget_reports_reason(case, tmp_path, monkeypatch):
    import yeoman_gateway.knowledge._consolidation_schedule as schedule
    monkeypatch.setattr(schedule, 'KNOWLEDGE_BUSY_WAIT_SECONDS', 0.05)
    store = KnowledgeStore(tmp_path / 'k.db')
    worker, _ = worker_for(case, store)
    calls = []
    thread, release = _hold_knowledge_lock(store, 30)
    try:
        with pytest.raises(SnapshotOverrunError) as raised:
            asyncio.run(short_snapshot(worker, calls.append))
        assert raised.value.reason == 'knowledge_busy'
        assert calls == []
    finally:
        release.set()
        thread.join()
        store.close()


def test_select_skips_mention_lookups_that_cannot_match(case, monkeypatch):
    """mention() answers with a phone identifier; contacts that are none never match it."""
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 6)
    case.hdb.execute("""UPDATE messages SET mentions_json='["4915000000002@s.whatsapp.net"]'""")
    calls = []
    original = HistoryQueries.mention
    def mention(self, *args, **kwargs):
        calls.append(args)
        return original(self, *args, **kwargs)
    monkeypatch.setattr(HistoryQueries, 'mention', mention)
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        batch = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000).select(str(pid))
        assert [e.message_id for e in batch.evidence] == [f'm{i:07}' for i in range(6)]
        assert calls == []
    finally:
        snapshot.close()


def test_select_stops_at_its_time_limit_and_says_where(case):
    pid = case.add_person('Synthetic A', ids=(('phone', '4915000000001'),))
    add_messages(case, [pid], 6)
    ids = tuple(f'm{i:07}' for i in range(6))
    snapshot = case.history_reader.open_snapshot(HistoryBoundary(1, ()))
    try:
        inputs = ConsolidationInputs(HistoryQueries(snapshot), case.directory, now_ms=1000)
        stopped = inputs.select(str(pid), message_ids=ids, stop_at=time.monotonic())
        assert [e.message_id for e in stopped.evidence] == ['m0000000']
        assert stopped.scanned_to == (1, 'm0000000')
        full = inputs.select(str(pid), message_ids=ids, stop_at=time.monotonic() + 60)
        assert len(full.evidence) == 6 and full.scanned_to is None
    finally:
        snapshot.close()
