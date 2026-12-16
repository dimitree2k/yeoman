"""Synthetic consolidation integration tests; no runtime inputs."""
from yeoman_gateway.knowledge._store import KnowledgeStore


def test_additive_schema_idempotent(tmp_path):
    store = KnowledgeStore(tmp_path / 'knowledge.db')
    store.set_meta('schema_version', '3')
    store.ensure_consolidation_schema()
    with store.transaction():
        store.execute("INSERT INTO knowledge_consolidation_state(person_id) VALUES ('p')")
        store.execute("INSERT INTO knowledge_jobs VALUES ('j','w','p','person_consolidation','[]',"
                      "'consolidate/1','queued',NULL,0,0,0,0)")
    store.ensure_consolidation_schema()
    assert store.query_one('SELECT runs FROM knowledge_consolidation_state')['runs'] == 0
    assert store.query_one('SELECT kind FROM knowledge_jobs')['kind'] == 'person_consolidation'
    store.close()


def test_input_selection(monkeypatch):
    from types import SimpleNamespace

    from yeoman_gateway.knowledge import _consolidation_inputs as inputs
    binding = SimpleNamespace(value='123@s.whatsapp.net', valid_from_ms=None, valid_until_ms=None)
    person = SimpleNamespace(identifiers=(binding,), contact_intervals=(), names=())
    monkeypatch.setattr(inputs, 'history_person', lambda *args: person)
    monkeypatch.setattr(inputs, '_proof', lambda q, mid, **kw: (None, 'p', 'h', q.audience(mid)))
    rows = [dict(message_id=str(i), sent_ms=i, sender_basis=basis,
                 sender_identifier='123@s.whatsapp.net', sender_contact_id='h', chat_id='g',
                 current_text='synthetic', native_message_id=str(i), media_json='{"transcript":{"text":"voice"}}')
            for i, basis in [(1, 'push_name'), (2, 'native_identifier'), (3, 'owner_attested')]]
    class Queries:
        snapshot = object()
        def _rows(self, *args):
            return rows
        def audience(self, mid):
            return SimpleNamespace(status='known', members=frozenset({'p'}))
        def reply_window(self, **kw):
            assert kw['before'] == kw['after'] == 2
            return []
    batch = inputs.ConsolidationInputs(Queries(), object(), now_ms=10).select('1', cap=1)
    assert [s.message_id for s in batch.evidence] == ['2']
    assert batch.watermark == (2, '2')
    assert '[derived transcript] voice' in batch.evidence[0].text


def test_extraction_route_and_strict_json(monkeypatch):
    from types import SimpleNamespace

    import pytest
    from yeoman_gateway.knowledge import _consolidation_extract as extract
    from yeoman_gateway.knowledge._consolidation import Unparseable
    from yeoman_gateway.knowledge._consolidation_inputs import PersonBatch
    selected = []
    class Provider:
        async def chat(self, **kw):
            assert 'consolidate/1' in kw['messages'][0]['content']
            return SimpleNamespace(content='garbage', usage={'total_tokens': 7})
    def client(**kw):
        selected.append(kw['route_key'])
        return SimpleNamespace(_provider=Provider(), _model='test', _max_tokens=10,
                               _temperature=0, _reasoning=None)
    monkeypatch.setattr(extract, 'StatementExtractor', client)
    config = SimpleNamespace(knowledge=SimpleNamespace(consolidation=SimpleNamespace(route='knowledge.consolidate', runtime_budget_seconds=None)),
                             models=SimpleNamespace(routes={'memory.capture.extract': 'test'}))
    extractor = extract.ConsolidationExtractor(config)
    with pytest.raises(Unparseable):
        extractor(PersonBatch('1', (), (), (0, '')), [])
    assert selected == ['memory.capture.extract']
    assert extractor.tokens == 7


def _runner(tmp_path, monkeypatch, *, unknown=False):
    from types import SimpleNamespace

    from yeoman_gateway.history.queries import HistoryQueries
    from yeoman_gateway.knowledge._consolidation import Evidence
    from yeoman_gateway.knowledge._consolidation_inputs import PersonBatch
    from yeoman_gateway.knowledge._consolidation_run import PersonConsolidator
    from yeoman_gateway.knowledge._history_sources import HistoryKnowledgeSources

    from tests.gateway.test_knowledge_consolidation import candidate
    from tests.gateway.test_knowledge_source_registration import GROUP, OTHER, SENDER, _Runtime
    runtime = _Runtime(tmp_path, history_members=() if unknown else (SENDER, OTHER))
    runtime.project_message(chat_id=GROUP, message_id='synthetic')
    snapshot = runtime.history.snapshot()
    queries = HistoryQueries(snapshot)
    row = queries.native_message(chat_id=GROUP, native_id='synthetic')
    source = HistoryKnowledgeSources(queries, {}, runtime.knowledge.history_source_ledger, runtime.knowledge._legacy_authority)
    mid = row['message_id']
    e = Evidence(mid, row['sent_ms'], row['current_text'], '1', 'native_identifier', GROUP, frozenset())
    batch = PersonBatch('1', (e,), (), (e.sent_ms, mid))
    inputs = SimpleNamespace(queries=queries, reader=None,
        select=lambda person, after, cap: batch if after < batch.watermark else PersonBatch('1', (), (), after))
    monkeypatch.setattr(runtime.knowledge, 'directory_subject_ids', lambda *args, **kw: (row['sender_contact_id'],))
    settings = SimpleNamespace(mode='shadow', messages_per_run=10, consolidation_weights_version='consolidation/1',
        default_half_life_days=180, holdings_half_life_days=60, plans_half_life_days=60, stable_personal_half_life_days=1095)
    c = candidate(subject='1', as_of=e.sent_ms, excerpt='Freitag', source_message_ids=[mid])
    runner = PersonConsolidator(runtime.knowledge, inputs=inputs, sources=source, extractor=lambda *args: (c,),
                               settings=settings, now_ms=e.sent_ms)
    return runtime, snapshot, queries, source, runner


def test_atomic_commit_and_resume(tmp_path, monkeypatch):
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    try:
        with runtime.knowledge.history_scope(queries, source):
            report = runner.run('1')
            assert report.failures == 0
            assert report.inserted == report.digests == 1
            assert runner.watermark('1')[0] > 0
            assert runner.run('1').inserted == 0
            node = runner.store.query_one("SELECT * FROM memory2_nodes WHERE kind='person_digest'")
            assert node['content'] == ''
    finally:
        snapshot.close()
        runtime.close()


def test_rollback_and_retry(tmp_path, monkeypatch):
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    original = runner.rebuild
    try:
        with runtime.knowledge.history_scope(queries, source):
            def fail(person):
                original(person)
                raise RuntimeError('synthetic interruption before watermark')
            runner.rebuild = fail
            assert runner.run('1').failures == 1
            assert runner.watermark('1') == (0, '')
            assert not runner.active('1')
            runner.rebuild = original
            assert runner.run('1').inserted == 1
    finally:
        snapshot.close()
        runtime.close()


def test_unparseable_retry_and_failure(tmp_path, monkeypatch):
    from yeoman_gateway.knowledge._consolidation import Unparseable
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    try:
        calls = []
        def fail(batch, active):
            calls.append(len(batch.evidence))
            raise Unparseable('synthetic')
        runner.extractor = fail
        with runtime.knowledge.history_scope(queries, source):
            report = runner.run('1')
            assert report.unparseable == 2
            assert report.failures == 1
            assert runner.watermark('1') == (0, '')
            job = runner.store.query_one("SELECT * FROM knowledge_jobs WHERE kind='person_consolidation'")
            assert job['attempts'] == 2 and job['state'] == 'failed'
    finally:
        snapshot.close()
        runtime.close()


def test_digest_per_reader_and_modes(tmp_path, monkeypatch):
    from yeoman_gateway.knowledge.models import RecallQuery, TrustedReadContext

    from tests.gateway.test_knowledge_source_registration import GROUP, OTHER, SENDER
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    service = runtime.knowledge
    try:
        with service.history_scope(queries, source):
            assert runner.run('1').inserted == 1
            subject = queries.native_message(chat_id=GROUP, native_id='synthetic')['sender_contact_id']
            context = TrustedReadContext('whatsapp:' + SENDER, 'whatsapp', GROUP,
                frozenset({'whatsapp:' + SENDER, 'whatsapp:' + OTHER}), 'test', 1, 'reply', runner.now_ms)
            query = RecallQuery(text='synthetic', person_ids=(subject,), limit=5)
            baseline = service.recall(query, context=context)
            service.consolidation_mode = 'shadow'
            assert service.recall(query, context=context) == baseline
            service.consolidation_mode = 'off'
            assert service.recall(query, context=context) == baseline
            service.consolidation_mode = 'on'
            result = service.recall(query, context=context)
            assert result.statement_ids and '[since ' in result.text
            assert len(result.text.splitlines()) <= 12
            assert service.revalidate(result, context=context).statement_ids == result.statement_ids
            from dataclasses import replace
            denied = service.recall(query, context=replace(context, principal_id='whatsapp:999',
                recipient_principals=frozenset({'whatsapp:999'})))
            assert not denied.text
            unasked = service.recall(query, context=replace(context, owner=True, is_direct=True,
                owner_lookup_person_ids=()))
            assert not unasked.text
    finally:
        snapshot.close()
        runtime.close()


def test_typed_config_defaults():
    import pytest
    from pydantic import ValidationError
    from yeoman_shared.config.schema import KnowledgeConfig
    config = KnowledgeConfig()
    assert config.consolidation.mode == 'off'
    assert config.consolidation.messages_per_run == 40
    assert config.consolidation.token_budget is None
    assert config.consolidation.stable_personal_half_life_days == 1095
    with pytest.raises(ValidationError):
        KnowledgeConfig(consolidation={'mode': 'guess'})
    with pytest.raises(ValidationError):
        KnowledgeConfig(consolidation={'messages_per_run': 0})


def test_backfill_eligibility_and_order(tmp_path):
    from yeoman_gateway.knowledge._consolidation import Evidence
    from yeoman_gateway.knowledge._consolidation_inputs import PersonBatch
    from yeoman_gateway.knowledge._consolidation_schedule import eligible
    store = KnowledgeStore(tmp_path / 'k.db')
    store.ensure_consolidation_schema()
    class Inputs:
        def persons(self):
            return (1, 2, 3)
        def select(self, person, after, cap):
            n = 19 if person == '1' else 20
            sources = tuple(Evidence(str(i), int(person) * 100 + i, '', person,
                'native_identifier', 'g', None) for i in range(n))[:cap]
            return PersonBatch(person, sources, (), (0, ''))
    assert eligible(Inputs(), store, limit=1) == ('2',)
    assert eligible(Inputs(), store, limit=3) == ('2', '3')
    store.close()


def test_cli_live_refusal_before_io():
    from pathlib import Path

    import pytest
    from yeoman_gateway.knowledge._consolidation_cli import check_paths
    with pytest.raises(ValueError, match='live_paths_require_live'):
        check_paths((Path('/home/dm/.yeoman/data/knowledge/knowledge.db'), Path('/tmp/h.db'), Path('/tmp/p.db')))


def test_cli_command_refusal():
    from typer.testing import CliRunner
    from yeoman_gateway.cli.knowledge_commands import knowledge_app
    result = CliRunner().invoke(knowledge_app, ['consolidate', 'run',
        '--knowledge-db', '/home/dm/.yeoman/data/knowledge/knowledge.db',
        '--history-db', '/tmp/h.db', '--people-db', '/tmp/p.db', '--all-eligible', '--dry-run'])
    assert result.exit_code == 2
    assert 'invalid_input_or_unavailable' in result.stdout


def test_shadow_writes_do_not_enter_recall(tmp_path, monkeypatch):
    from yeoman_gateway.knowledge.models import RecallQuery, TrustedReadContext

    from tests.gateway.test_knowledge_source_registration import GROUP, OTHER, SENDER
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    service = runtime.knowledge
    try:
        with service.history_scope(queries, source):
            subject = queries.native_message(chat_id=GROUP, native_id='synthetic')['sender_contact_id']
            context = TrustedReadContext('whatsapp:' + SENDER, 'whatsapp', GROUP,
                frozenset({'whatsapp:' + SENDER, 'whatsapp:' + OTHER}), 'test', 1, 'reply', runner.now_ms)
            query = RecallQuery(text='synthetic', person_ids=(subject,), limit=5)
            before = service.recall(query, context=context)
            assert runner.run('1').inserted == 1
            service.consolidation_mode = 'shadow'
            after = service.recall(query, context=context)
            # Context revision may track source writes; prompt bytes and evidence stay identical.
            assert after.text == before.text
            assert after.statement_ids == before.statement_ids
            assert after.source_refs == before.source_refs
            service.consolidation_mode = 'on'
            assert service.recall(query, context=context).statement_ids
    finally:
        snapshot.close()
        runtime.close()


def test_gold_on_semantics_flag(monkeypatch, tmp_path):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from yeoman_gateway.evaluation import knowledge_gold as gold
    service = SimpleNamespace(_retrieval=SimpleNamespace())
    @contextmanager
    def readonly(**kw):
        yield service, object()
    @contextmanager
    def people(path):
        yield object()
    monkeypatch.setattr(gold, 'readonly_knowledge', readonly)
    monkeypatch.setattr(gold, 'readonly_db', people)
    cases = SimpleNamespace(items=[])
    assert gold.recall_items(cases, knowledge_db=tmp_path/'k', history_db=tmp_path/'h',
        people_db=tmp_path/'p', consolidation_recall='on') == []
    assert service.consolidation_mode == 'on'
    assert service._retrieval.owner_lookup_all_chats is False


def test_retry_halves_batch_and_advances_only_prefix(tmp_path, monkeypatch):
    from dataclasses import replace

    from yeoman_gateway.knowledge._consolidation import Unparseable
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    try:
        initial = runner.inputs.select('1', after=(0, ''), cap=10)
        extra = tuple(replace(initial.evidence[0], message_id='context-only-' + str(i),
                              sent_ms=initial.evidence[0].sent_ms + i) for i in range(1, 4))
        batch = replace(initial, evidence=initial.evidence + extra, watermark=(extra[-1].sent_ms, extra[-1].message_id))
        runner.inputs.select = lambda *args, **kw: batch
        calls = []
        def extract(batch, active):
            calls.append(len(batch.evidence))
            if len(calls) == 1:
                raise Unparseable('synthetic')
            return ()
        # The second source has to exist for publication revalidation. Use a one-source
        # retry prefix by starting with two sources, so only the real first is committed.
        batch = replace(batch, evidence=batch.evidence[:2])
        runner.extractor = extract
        with runtime.knowledge.history_scope(queries, source):
            result = runner.run('1')
            assert calls == [2, 1]
            assert not result.failures
            assert runner.watermark('1') == initial.watermark
    finally:
        snapshot.close()
        runtime.close()


def test_world_query_not_intercepted(tmp_path, monkeypatch):
    from yeoman_gateway.knowledge.models import KnowledgeContext, RecallQuery, TrustedReadContext

    from tests.gateway.test_knowledge_source_registration import GROUP, OTHER, SENDER
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    try:
        with runtime.knowledge.history_scope(queries, source):
            runtime.knowledge.consolidation_mode = 'on'
            expected = KnowledgeContext(text='synthetic world tool evidence')
            monkeypatch.setattr(runtime.knowledge._retrieval, 'recall', lambda *args, **kw: expected)
            context = TrustedReadContext('whatsapp:' + SENDER, 'whatsapp', GROUP,
                frozenset({'whatsapp:' + SENDER, 'whatsapp:' + OTHER}), 'test', 1, 'reply', runner.now_ms)
            assert runtime.knowledge.recall(RecallQuery(text='world query'), context=context) is expected
    finally:
        snapshot.close()
        runtime.close()


def test_unknown_audience_kept_for_judge_not_writer(tmp_path, monkeypatch):
    import json

    from yeoman_gateway.knowledge.models import RecallQuery, TrustedReadContext

    from tests.gateway.test_knowledge_source_registration import GROUP, SENDER
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch, unknown=True)
    try:
        from dataclasses import replace
        original = runner.inputs.select('1', after=(0, ''), cap=10)
        batch = replace(original, evidence=(replace(original.evidence[0], audience=None),))
        runner.inputs.select = lambda *args, **kw: batch
        errors = []
        persist = runner.persist
        def capture_error(*args):
            try:
                return persist(*args)
            except Exception as exc:
                errors.append(repr(exc))
                raise
        runner.persist = capture_error
        with runtime.knowledge.history_scope(queries, source):
            result = runner.run('1')
            assert result.failures == 0, errors
            row = runner.store.query_one("SELECT n.meta_json,s.visibility_scope FROM memory2_nodes n"
                " JOIN knowledge_statements s ON s.statement_id=n.id WHERE s.extractor_version='consolidate/1'")
            assert json.loads(row['meta_json'])['judge_only'] is True
            assert row['visibility_scope'] == 'author_only'
            subject = queries.native_message(chat_id=GROUP, native_id='synthetic')['sender_contact_id']
            context = TrustedReadContext('whatsapp:' + SENDER, 'whatsapp', GROUP,
                frozenset({'whatsapp:' + SENDER}), 'test', 1, 'reply', runner.now_ms)
            runtime.knowledge.consolidation_mode = 'on'
            assert not runtime.knowledge.recall(RecallQuery(person_ids=(subject,)), context=context).text
    finally:
        snapshot.close()
        runtime.close()


def test_offline_dryrun_byteidentical_with_real_directory(tmp_path):
    from yeoman_gateway.knowledge._consolidation_cli import run_copy

    from tests.gateway.test_eval_knowledge_gold import copies
    k, p, h, person = copies.__wrapped__(tmp_path)
    before = [path.read_bytes() for path in (k, p, h)]
    result = run_copy(knowledge_db=k, people_db=p, history_db=h, persons=str(person),
                      all_eligible=False, max_persons=1, dry_run=True)
    assert result.persons == 1
    assert [path.read_bytes() for path in (k, p, h)] == before


def test_copy_pipeline_all_merge_outcomes(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from yeoman_gateway.knowledge import _consolidation_extract
    from yeoman_gateway.knowledge._consolidation_cli import run_copy
    from yeoman_shared.config.schema import ConsolidationConfig

    from tests.gateway.convhist.test_hist_queries import message
    from tests.gateway.test_eval_knowledge_gold import copies
    from tests.gateway.test_knowledge_consolidation import candidate
    k, p, h, person = copies.__wrapped__(tmp_path)
    with sqlite3.connect(h) as db:
        db.execute("DELETE FROM messages WHERE message_id <> 'm1'")
        for mid, ms in [('m2', 200), ('m3', 300), ('m4', 400)]:
            message(db, mid, ms=ms, identifier='4915000000001@s.whatsapp.net', text='Synthetic fact')
    class Extract:
        tokens = 0
        def __init__(self, config):
            pass
        def __call__(self, batch, active):
            e = batch.evidence[0]
            value = 'A' if e.message_id in ('m1', 'm2') else 'B' if e.message_id == 'm3' else 'C'
            relation = 'new' if not active else 'same' if value == 'A' else 'contradicts' if value == 'B' else 'unclear'
            return (candidate(subject=str(person), value=value, as_of=e.sent_ms, excerpt='Synthetic',
                source_message_ids=[e.message_id], relation=relation,
                target_statement_id=active[0]['statement_id'] if active else None),)
    monkeypatch.setattr(_consolidation_extract, 'ConsolidationExtractor', Extract)
    config = SimpleNamespace(knowledge=SimpleNamespace(consolidation=ConsolidationConfig(messages_per_run=1)))
    results = [run_copy(knowledge_db=k, history_db=h, people_db=p, persons=str(person),
        all_eligible=False, max_persons=1, dry_run=False, config=config) for _ in range(4)]
    assert [r.failures for r in results] == [0, 0, 0, 0]
    assert results[0].inserted == 1
    assert results[1].corroborated == 1
    assert results[2].superseded == 1
    assert results[3].unclear == 1
    with sqlite3.connect(k) as db:
        old = db.execute("SELECT statement_id,valid_until_ms,superseded_by,supersession_reason FROM knowledge_statements"
                         " WHERE extractor_version='consolidate/1' AND status='superseded'").fetchone()
        assert old[1] == 300 and old[2] and old[3] == 'state_change'
        assert db.execute('SELECT COUNT(*) FROM knowledge_statement_sources WHERE statement_id=?', (old[0],)).fetchone()[0] == 2
        assert db.execute('SELECT watermark_sent_ms,runs FROM knowledge_consolidation_state').fetchone() == (400, 4)


def test_self_fact_in_own_dm_only(tmp_path, monkeypatch):
    from yeoman_gateway.knowledge.models import RecallQuery, TrustedReadContext

    from tests.gateway.test_knowledge_source_registration import GROUP, OTHER, SENDER
    runtime, snapshot, queries, source, runner = _runner(tmp_path, monkeypatch)
    try:
        with runtime.knowledge.history_scope(queries, source):
            assert runner.run('1').inserted == 1
            subject = queries.native_message(chat_id=GROUP, native_id='synthetic')['sender_contact_id']
            runtime.knowledge.consolidation_mode = 'on'
            context = TrustedReadContext('whatsapp:' + SENDER, 'whatsapp', SENDER + '@s.whatsapp.net',
                frozenset({'whatsapp:' + SENDER}), 'test', 1, 'reply', runner.now_ms, is_direct=True)
            query = RecallQuery(person_ids=(subject,))
            assert runtime.knowledge.recall(query, context=context).statement_ids
            from dataclasses import replace
            other = replace(context, principal_id='whatsapp:' + OTHER, chat_id=OTHER + '@s.whatsapp.net',
                recipient_principals=frozenset({'whatsapp:' + OTHER}))
            assert not runtime.knowledge.recall(query, context=other).text
    finally:
        snapshot.close()
        runtime.close()


def test_existing_worker_schedules_without_model_snapshot_lease(tmp_path):
    import asyncio
    import sqlite3

    from yeoman_gateway.history.reader import HistorySnapshot
    from yeoman_gateway.knowledge._history_capture import (
        HistoryCaptureProducer,
        HistoryCaptureWorker,
    )
    from yeoman_gateway.knowledge.api import KnowledgeService
    from yeoman_gateway.knowledge.runtime import RuntimeKnowledgePolicy, RuntimeKnowledgeSources
    from yeoman_gateway.people.resolver import PeopleResolver
    from yeoman_shared.config.schema import ConsolidationConfig

    from tests.gateway.test_eval_knowledge_gold import copies
    k, p, h, person = copies.__wrapped__(tmp_path)
    store = KnowledgeStore(k, create=False)
    store.ensure_consolidation_schema()
    with store.transaction():
        store.execute('INSERT INTO knowledge_consolidation_state(person_id) VALUES (?)', (str(person),))
    directory = PeopleResolver(p, immutable=True)
    db = sqlite3.connect(h)
    snapshot = HistorySnapshot(1, (), db)
    service = KnowledgeService(store=store, workspace_id='test', source_authority=RuntimeKnowledgeSources(),
        policy_authority=RuntimeKnowledgePolicy(engine=None), people=directory)
    class Projector:
        inside = False
        def health(self):
            return {'status': 'ready', 'generation': 1}
        async def worker_snapshot(self, callback):
            self.inside = True
            try:
                return callback(snapshot)
            finally:
                self.inside = False
    projector = Projector()
    class Extract:
        tokens = 0
        calls = 0
        def __call__(self, batch, active):
            assert not projector.inside
            self.calls += 1
            self.tokens += 9
            return ()
    extractor = Extract()
    worker = HistoryCaptureWorker(projector=projector, knowledge=service,
        producer=HistoryCaptureProducer(service), extractor=lambda items: ())
    worker.legacy_capture = False
    worker.consolidation_settings = ConsolidationConfig(mode='shadow')
    worker.consolidation_extractor = extractor
    try:
        asyncio.run(worker.run_due(now_ms=1000))
        assert extractor.calls == 1
        assert store.query_one('SELECT runs FROM knowledge_consolidation_state WHERE person_id=?', (str(person),))['runs'] == 1
        asyncio.run(worker.run_due(now_ms=1001))
        assert extractor.calls == 1
        assert store.scalar("SELECT COUNT(*) FROM knowledge_jobs WHERE kind='person_consolidation' AND state='done'") == 2
    finally:
        snapshot.close()
        directory.close()
        service.close()


def test_consolidation_only_worker_needs_no_capture_route(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from yeoman_gateway.app.bootstrap import build_statement_capture
    from yeoman_gateway.knowledge import _capture_worker, _consolidation_extract
    from yeoman_shared.config.schema import Config
    config = Config()
    config.knowledge.consolidation.mode = 'shadow'
    config.knowledge.capture_enabled = False
    def no_capture(**kw):
        raise AssertionError('ordinary capture route must stay unused')
    monkeypatch.setattr(_capture_worker, 'StatementExtractor', no_capture)
    monkeypatch.setattr(_consolidation_extract, 'ConsolidationExtractor', lambda *args: object())
    service = SimpleNamespace(_store=object())
    worker = build_statement_capture(config, knowledge=service, processing=None, projector=object())
    assert worker is not None
    assert worker.legacy_capture is False
    assert service.consolidation_mode == 'shadow'


def test_matching_facts_follow_digest_within_limit():
    from yeoman_gateway.knowledge._consolidation_recall import matching_facts
    rows = [{'statement_id': 'a', 'content': 'Synthetic asset position'},
            {'statement_id': 'b', 'content': 'Synthetic residence'}]
    assert matching_facts(rows, 'asset', limit=1) == rows[:1]
    assert matching_facts(rows, '', limit=5) == []
    assert matching_facts(rows, 'asset', limit=0) == []


def test_source_identity_change_is_part_of_commit_fence():
    from yeoman_gateway.knowledge._consolidation_inputs import evidence_fingerprint
    row = {'message_id': 'synthetic', 'sender_identifier': 'a', 'sender_contact_id': 'person-a',
           'sender_basis': 'native_identifier', 'current_text': 'same text'}
    assert evidence_fingerprint(row) != evidence_fingerprint({**row, 'sender_contact_id': 'person-b'})
    assert evidence_fingerprint(row) != evidence_fingerprint({**row, 'sender_basis': 'push_name'})
