"""Synthetic exact-chat evidence, no runtime or provider access."""
import json
from types import SimpleNamespace

import pytest
from yeoman_gateway.knowledge._store import KnowledgeStore
from yeoman_gateway.knowledge.world_facts import VerifiedWorker, WorldFacts


@pytest.fixture
def facts(tmp_path):
    store = KnowledgeStore(tmp_path / 'knowledge.db')
    yield WorldFacts(store)
    store.close()


def write(facts, **overrides):
    args = dict(channel='whatsapp', chat_id='group', text='Acme IPO completed',
                source_url='https://example.com/ipo', confidence=.8,
                origin='reply_turn', origin_event_id='event-1')
    args.update(overrides)
    return facts.write(**args)


def test_schema_dedupe_scope_render_purge(facts):
    facts.store.ensure_world_fact_schema()
    first = write(facts)
    assert write(facts, source_url='https://other.example/ipo') == first
    assert len(facts.candidates('whatsapp', 'group', 'Acme')) == 1
    assert facts.render('whatsapp', 'dm', 'Acme') == ''
    assert facts.render('telegram', 'group', 'Acme') == ''
    text = facts.render('whatsapp', 'group', 'Acme')
    assert 'verified ' in text and 'source: other.example' in text and len(text) <= 600
    facts.invalidate(['event-1'])
    assert facts.render('whatsapp', 'group', 'Acme') == ''
    assert write(facts, text='Acme changed') == ''


class Provider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.messages = []

    async def chat(self, **kwargs):
        self.messages.append(kwargs['messages'])
        value = next(self.responses)
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(content=json.dumps(value), finish_reason='stop')


@pytest.mark.asyncio
async def test_extract_validation_and_no_answer(facts):
    provider = Provider([{'facts': [
        dict(text='Acme IPO', source_url='https://forged.example', effective_date='', confidence=.9),
        dict(text='Acme IPO', source_url='https://example.com', effective_date='', confidence=.6),
        dict(text='Acme IPO', source_url='https://example.com', effective_date='', confidence=.8),
    ]}])
    worker = VerifiedWorker(facts, provider, 'fake')
    await worker.extract(channel='whatsapp', chat_id='group', origin_event_id='e',
        question='When IPO?', results=[('web_search', '{"url":"https://example.com"}')])
    assert worker.dropped == 2
    assert len(facts.candidates('whatsapp', 'group', 'Acme')) == 1
    prompt = str(provider.messages)
    assert 'When IPO?' in prompt and 'answer' not in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_supersession(facts, failure):
    old = write(facts)
    provider = Provider([RuntimeError() if failure else dict(same_subject=True, contradicts=True, which=[old])])
    worker = VerifiedWorker(facts, provider, 'fake')
    await worker.publish(channel='whatsapp', chat_id='group', text='Acme IPO cancelled', source_url='https://example.com/new', confidence=.8, origin='reply_turn', origin_event_id='e2')
    rows = facts.candidates('whatsapp', 'group', 'Acme')
    assert len(rows) == (2 if failure else 1)


@pytest.mark.asyncio
async def test_queue_bound(facts):
    worker = VerifiedWorker(facts, Provider([]), 'fake', queue_size=2)
    seen = []

    async def extract(**job):
        seen.append(job['origin_event_id'])

    worker.extract = extract
    for i in range(3):
        worker.enqueue(dict(chat_id='group', origin_event_id=str(i)))
    assert worker.queue.qsize() == 2 and worker.dropped == 1
    await worker.task
    assert seen == ['1', '2']


def test_api_purge_projection(facts):
    from yeoman_gateway.knowledge.api import KnowledgeService
    write(facts)
    service = object.__new__(KnowledgeService)
    service._store = facts.store
    service._statements = SimpleNamespace(invalidate_event_ids=lambda *args, **kwargs: ())
    service.mark_person_notes_stale = lambda *args, **kwargs: None
    service.invalidate_event_sources(['event-1'])
    assert facts.render('whatsapp', 'group', 'Acme') == ''


@pytest.mark.asyncio
async def test_verifier_mapping(facts):
    worker = VerifiedWorker(facts, Provider([]), 'fake')
    worker.enqueue(dict(channel='whatsapp', chat_id='group', origin_event_id='target',
                        verdict_fact=dict(text='Acme IPO completed', source_url='https://example.com')))
    await worker.task
    row = facts.candidates('whatsapp', 'group', 'Acme')[0]
    assert row['origin'] == 'participation_verifier' and row['confidence'] == .8
    assert row['origin_event_id'] == 'target'


def test_off_and_config():
    from yeoman_gateway.knowledge import world_facts
    from yeoman_shared.config.schema import KnowledgeConfig
    assert world_facts.worker is None
    assert world_facts.recall('whatsapp', 'group', 'Acme') == ''
    assert KnowledgeConfig().verified_findings == 'off'
    assert KnowledgeConfig(verifiedFindings='on').verified_findings == 'on'


def test_cli(facts, monkeypatch):
    from typer.testing import CliRunner
    from yeoman_gateway.cli import knowledge_commands as cli
    fact_id = write(facts)
    monkeypatch.setattr(cli, '_world_fact_store', lambda: facts.store)
    monkeypatch.setattr(facts.store, 'close', lambda: None)
    runner = CliRunner()
    result = runner.invoke(cli.world_facts_app, ['list', '--chat', 'group'])
    assert result.exit_code == 0, result.output
    assert 'Acme IPO' in result.output
    result = runner.invoke(cli.world_facts_app, ['revoke', fact_id])
    assert result.exit_code == 0, result.output
    assert facts.render('whatsapp', 'group', 'Acme') == ''


@pytest.mark.parametrize("enabled", [False, True])
def test_raw_purge_reconciliation(facts, monkeypatch, enabled):
    from yeoman_gateway.history.queries import HistoryQueries
    from yeoman_gateway.knowledge import world_facts
    fact_id = write(facts)
    worker = VerifiedWorker(facts, Provider([]), 'fake')
    monkeypatch.setattr(world_facts, 'worker', worker if enabled else None)
    monkeypatch.setattr(world_facts, 'existing_facts', facts)
    monkeypatch.setattr(HistoryQueries, '__init__', lambda *args: None)
    monkeypatch.setattr(HistoryQueries, 'message', lambda *args: None)
    monkeypatch.setattr(HistoryQueries, 'native_message', lambda *args, **kwargs: None)
    world_facts.reconcile_purge(object())
    row = facts.store.query_one('SELECT status FROM knowledge_world_facts WHERE fact_id=?', (fact_id,))
    assert row['status'] == 'revoked'
    assert write(facts, text='Acme newer result') == ''


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['sent', 'failed', 'pending'])
async def test_delivery_receipt_gate(facts, monkeypatch, state):
    from yeoman_gateway.core.intents import SendOutboundIntent
    from yeoman_gateway.core.models import OutboundEvent
    from yeoman_gateway.knowledge import world_facts
    from yeoman_gateway.processing.dispatch import IntentEffectRouter
    jobs = []
    monkeypatch.setattr(world_facts, 'worker', SimpleNamespace(enqueue=jobs.append))
    router = object.__new__(IntentEffectRouter)
    router.manages = lambda *args: True

    async def run(**kwargs):
        return SimpleNamespace(state=state)

    router._run = run
    job = dict(channel='whatsapp', chat_id='group', origin_event_id='event', question='IPO?',
               results=[('web_search', '{"url":"https://example.com"}')])
    intent = SendOutboundIntent(event=OutboundEvent(channel='whatsapp', chat_id='group',
        content='SECRET ANSWER MUST NOT BE EXTRACTED', metadata={'message_id': 'event', '_verified_evidence': job}))
    await router.submit_outbound(intent, principal='synthetic')
    expected = {key: value for key, value in job.items() if not key.startswith('_')}
    assert jobs == ([expected] if state == 'sent' else [])
    assert 'SECRET ANSWER' not in str(jobs)


def test_render_budget(facts):
    for i in range(3):
        write(facts, text=f'Acme fact {i} ' + 'x' * 380, origin_event_id=f'e{i}')
    rendered = facts.render('whatsapp', 'group', 'Acme')
    assert 0 < len(rendered) <= 600
    assert rendered.count('(verified ') <= 3


@pytest.mark.asyncio
async def test_job_deadline(facts):
    import asyncio
    worker = VerifiedWorker(facts, Provider([]), 'fake', deadline=.01)

    async def stalled(**kwargs):
        await asyncio.Event().wait()

    worker.extract = stalled
    worker.enqueue(dict(chat_id='group', results=[]))
    await asyncio.wait_for(worker.task, timeout=30)
    assert worker.dropped == 1 and worker.queue.empty()


def test_reply_off_byte_identical(monkeypatch):
    from yeoman_gateway.adapters.responder_llm import LLMResponder
    from yeoman_gateway.knowledge import world_facts
    monkeypatch.setattr(world_facts, 'worker', None)
    responder = object.__new__(LLMResponder)
    responder.knowledge = SimpleNamespace(policy_revision=1,
        recall=lambda *args, **kwargs: SimpleNamespace(text='EXACT\nexisting optional knowledge'))
    responder.people = None
    rendered = responder._knowledge_statement_context(query='Acme', channel='telegram',
        chat_id='synthetic-dm', principal='synthetic-principal', is_owner=False)
    assert rendered == 'EXACT\nexisting optional knowledge'


@pytest.mark.asyncio
@pytest.mark.parametrize('denied', [False, True])
async def test_world_only_participation_revalidates(facts, monkeypatch, denied):
    from yeoman_gateway.knowledge import world_facts
    from yeoman_gateway.processing.participation_runtime import (
        ParticipationBlockedError,
        ParticipationRuntime,
    )
    runtime = object.__new__(ParticipationRuntime)
    selected = SimpleNamespace(text='', revision='v', reason='empty')
    calls = []

    def revalidate(*args):
        calls.append(True)
        return SimpleNamespace(text='', revision='v', reason='denied' if denied else 'empty')

    runtime._revalidate_knowledge = revalidate
    monkeypatch.setattr(world_facts, 'recall', lambda *args: 'dated evidence')
    context = {'_knowledge_selection': selected, '_world_fact_text': 'dated evidence',
               '_world_fact_query': 'Acme', 'selected_knowledge_text': 'dated evidence'}
    opportunity = SimpleNamespace(channel='whatsapp', chat_id='group')
    if denied:
        with pytest.raises(ParticipationBlockedError):
            await runtime._revalidate_selected_knowledge(opportunity, context)
    else:
        assert await runtime._revalidate_selected_knowledge(opportunity, context) is False
    assert calls == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize('fails', [False, True])
async def test_tool_delivery_waits_for_completed_turn(monkeypatch, fails):
    from yeoman_gateway.adapters.responder_llm import LLMResponder
    from yeoman_gateway.knowledge import world_facts
    jobs = []
    monkeypatch.setattr(world_facts, 'worker', SimpleNamespace(enqueue=jobs.append))
    responder = object.__new__(LLMResponder)

    async def generation(*args, **kwargs):
        job = dict(channel='whatsapp', chat_id='group', origin_event_id='event', question='IPO?',
                   results=[('web_search', '{"url":"https://example.com"}')], completed=False)
        world_facts.current_job.set(job)
        world_facts.delivered({'_verified_evidence': job})
        assert jobs == []
        if fails:
            raise RuntimeError('generation failed')
        return 'assistant answer excluded'

    responder._generate_reply_with_evidence = generation
    if fails:
        with pytest.raises(RuntimeError):
            await responder.generate_reply(None, None)
    else:
        assert await responder.generate_reply(None, None) == 'assistant answer excluded'
        assert len(jobs) == 1 and 'assistant answer excluded' not in str(jobs)
    assert world_facts.current_job.get() is None
    if fails:
        assert jobs == []


def test_offline_purge_disposition(facts, tmp_path):
    from yeoman_gateway.knowledge.world_facts import revoke_offline_purge
    from yeoman_shared.raw_archive.verify import AUDIT
    removed = write(facts, origin_event_id='whatsapp:group:native-1')
    retained = write(facts, text='Acme later fact', origin_event_id='native-2')
    root = tmp_path / 'raw'
    (root / AUDIT).parent.mkdir(parents=True, exist_ok=True)
    (root / AUDIT).write_text(json.dumps({'disposition': {
        'channel': 'whatsapp', 'chat_id': 'group', 'scope': 'chat', 'before_ms': 1234,
        'message_identities': ['native-1'], 'correlation_ids': []}}) + '\n')
    revoke_offline_purge(root, facts.store.db_path)
    rows = {r['fact_id']: r['status'] for r in facts.store.query('SELECT fact_id,status FROM knowledge_world_facts')}
    assert rows[removed] == 'revoked' and rows[retained] == 'active'


def test_origin_keys_do_not_collide_across_chats(facts):
    from yeoman_gateway.knowledge.world_facts import origin_key
    first = origin_key('telegram', 'dm-1', '1')
    second = origin_key('telegram', 'dm-2', '1')
    assert first != second
    assert origin_key('telegram', 'dm-1', first) == first
    removed = write(facts, channel='telegram', chat_id='dm-1', origin_event_id=first)
    retained = write(facts, channel='telegram', chat_id='dm-2', origin_event_id=second)
    facts.invalidate([first])
    rows = {r['fact_id']: r['status'] for r in facts.store.query('SELECT fact_id,status FROM knowledge_world_facts')}
    assert rows[removed] == 'revoked' and rows[retained] == 'active'


def test_fresh_independent_evidence_after_revocation(facts):
    fact_id = write(facts)
    facts.invalidate(['event-1'])
    assert write(facts) == ''
    assert write(facts, origin_event_id='event-2') == fact_id
    assert len(facts.candidates('whatsapp', 'group', 'Acme')) == 1
    assert facts.store.query_one('SELECT origin_event_id FROM knowledge_world_facts WHERE fact_id=?', (fact_id,))['origin_event_id'] == 'event-2'
