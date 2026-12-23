import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from yeoman_gateway.adapters.responder_llm import build_participation_draft_prompt
from yeoman_gateway.app.bootstrap import _build_participation_consistency
from yeoman_gateway.policy.schema import SpontaneityPolicy, SpontaneityPolicyOverride
from yeoman_gateway.processing.participation import JUDGE_SYSTEM_PROMPT, _JudgeContext
from yeoman_gateway.processing.participation_consistency import ParticipationConsistency
from yeoman_gateway.processing.participation_runtime import _evening_capacity


@pytest.mark.parametrize('reply,expected', [
    ({'consistent': True, 'problem': ''}, True),
    ({'consistent': False, 'problem': 'retells the image'}, False),
    ({'consistent': 'true', 'problem': ''}, False),
    ({'consistent': True, 'problem': 'x' * 161}, True),
    ({'problem': 'missing verdict'}, False),
    ('invalid', False),
])
async def test_consistency(reply, expected):
    client = SimpleNamespace(chat=AsyncMock(return_value=json.dumps(reply)))
    checker = ParticipationConsistency(client=client)
    assert await checker.check(context={'target_message_id': 't', 'messages': [
        {'message_id': 't', 'text': 'fixture', 'media_summary': 'image fixture'}]}, draft='joke') is expected
    assert '[CURRENT]' in client.chat.call_args.args[0][1]['content']


async def test_fenced_reply_is_parsed():
    client = SimpleNamespace(chat=AsyncMock(return_value='```json\n{"consistent": false, "problem": "wrong year"}\n```'))
    checker = ParticipationConsistency(client=client)
    assert not await checker.check(context={'target_message_id': 't', 'messages': [{'message_id': 't', 'text': 'x'}]}, draft='x')
    client.chat.return_value = '```json\n{"consistent": true, "problem": ""}\n```'
    assert await checker.check(context={'target_message_id': 't', 'messages': [{'message_id': 't', 'text': 'x'}]}, draft='x')


async def test_error_fails_closed():
    checker = ParticipationConsistency(client=SimpleNamespace(chat=AsyncMock(side_effect=RuntimeError)))
    assert not await checker.check(context={'target_message_id': 't', 'messages': [{'message_id': 't'}]}, draft='x')


@pytest.mark.parametrize('kind', ['light_humor', 'cold_joke'])
def test_writer_humor(kind):
    prompt = build_participation_draft_prompt({'target_message_id': 't', 'messages': [{'message_id': 't', 'text': 'fixture'}]}, 'fixture subject', contribution_type=kind)
    assert 'own punchline' in prompt
    assert 'A possible angle' in build_participation_draft_prompt({'target_message_id': 't', 'messages': [{'message_id': 't', 'text': 'fixture'}]}, 'fixture subject')


def test_judge_rules():
    for rule in ['60 minutes', 'factual or temporal premise', 'observation must add a fact', 'Explaining a meme']:
        assert rule in JUDGE_SYSTEM_PROMPT


@pytest.mark.parametrize('hour,remaining,expected', [(12, 3, 2), (18, 3, 3), (12, 1, 0), (19, 1, 1)])
def test_evening_capacity(hour, remaining, expected):
    now = datetime(2026, 12, 21, hour).astimezone()
    snapshot = {'spontaneity_evening_reserve': 1, 'spontaneity_evening_starts_at': '18:00'}
    assert _evening_capacity(snapshot, int(now.timestamp()*1000), remaining) == expected
    assert _evening_capacity({}, int(now.timestamp()*1000), remaining) == remaining


@pytest.mark.parametrize('cls', [SpontaneityPolicy, SpontaneityPolicyOverride])
def test_schema(cls):
    assert cls(dailyCap=3, eveningReserve=1, eveningStartsAt='18:00').evening_reserve == 1
    for kwargs in [{'dailyCap': 1, 'eveningReserve': 2}, {'eveningReserve': -1}, {'eveningStartsAt': '24:00'}]:
        with pytest.raises(ValidationError):
            cls(**kwargs)


def test_bootstrap_constructs_checker():
    assert isinstance(_build_participation_consistency(SimpleNamespace()), ParticipationConsistency)


@pytest.mark.parametrize('kind,intent,run_check', [
    ('light_humor', 'initiate', True), ('cold_joke', 'continue', True),
    ('observation', 'initiate', True), ('light_humor', 'direct', False),
    ('answer_open_question', 'initiate', False), ('correct_error', 'initiate', False),
])
@pytest.mark.parametrize('consistent', [True, False])
async def test_production_submission_calls_check(kind, intent, run_check, consistent):
    from yeoman_gateway.app.bootstrap import _ParticipationSubmission
    checker = SimpleNamespace(check=AsyncMock(return_value=consistent))
    responder = SimpleNamespace(generate_participation_draft=AsyncMock(return_value='fixture draft'))
    submission = _ParticipationSubmission(responder=responder, writer_profile='fixture', consistency=checker)
    result = await submission.generate_draft(
        opportunity=SimpleNamespace(channel='whatsapp', chat_id='fixture@g.us'),
        decision=SimpleNamespace(contribution_type=kind, intent=intent, purpose='subject', target_message_id='t'),
        context={'messages': [{'message_id': 't', 'text': 'fixture'}]},
    )
    assert result == ('' if run_check and not consistent else 'fixture draft')
    assert checker.check.await_count == int(run_check)
    assert responder.generate_participation_draft.call_args.kwargs['context']['contribution_type'] == kind


async def test_bootstrap_route_fallback(monkeypatch):
    import yeoman_gateway.processing.model_route as routes
    calls = []

    class Client:
        def __init__(self, *, config, route_key):
            calls.append(route_key)

        async def chat(self, *args, **kwargs):
            return '{"consistent":true,"problem":""}'

    monkeypatch.setattr(routes, 'RouteClient', Client)
    for configured in [{'participation.judge': 'judge'}, {'participation.consistency': 'check', 'participation.judge': 'judge'}]:
        checker = _build_participation_consistency(SimpleNamespace(models=SimpleNamespace(routes=configured)))
        assert await checker.check(context={'target_message_id': 't', 'messages': [{'message_id': 't', 'text': 'fixture'}]}, draft='fixture')
    assert calls == ['participation.judge', 'participation.consistency']


def test_judge_shows_own_comment_age():
    context = _JudgeContext.from_mapping({'now_ms': 1800000000000, 'messages': [
        {'message_id': 'own', 'from_arvid': True, 'timestamp': 1799999400, 'text': 'fixture'}]})
    assert 'Arvid, 10 min ago' in context.rendered


def test_evening_policy_reaches_snapshot():
    from pathlib import Path

    from yeoman_gateway.policy.engine import PolicyEngine
    from yeoman_gateway.policy.schema import PolicyConfig
    engine = PolicyEngine(PolicyConfig.model_validate({'defaults': {'spontaneity': {
        'dailyCap': 3, 'eveningReserve': 1, 'eveningStartsAt': '19:30'}}}), workspace=Path('/tmp'))
    effective = engine.resolve_policy('whatsapp', 'fixture@g.us')
    assert effective.spontaneity_evening_reserve == 1
    assert effective.spontaneity_evening_starts_at == '19:30'


@pytest.mark.parametrize('kind,humor_profile,expected', [
    ('light_humor', 'humor', 'humor'), ('cold_joke', 'humor', 'humor'),
    ('observation', 'humor', 'main'), ('answer_open_question', 'humor', 'main'),
    ('light_humor', '', 'main'),
])
async def test_humor_writer_profile_by_type(kind, humor_profile, expected):
    from yeoman_gateway.app.bootstrap import _ParticipationSubmission
    responder = SimpleNamespace(generate_participation_draft=AsyncMock(return_value='fixture draft'))
    submission = _ParticipationSubmission(
        responder=responder, writer_profile='main', humor_writer_profile=humor_profile,
        consistency=SimpleNamespace(check=AsyncMock(return_value=True)))
    await submission.generate_draft(
        opportunity=SimpleNamespace(channel='whatsapp', chat_id='fixture@g.us'),
        decision=SimpleNamespace(contribution_type=kind, intent='initiate', purpose='subject', target_message_id='t'),
        context={'messages': [{'message_id': 't', 'text': 'fixture'}]},
    )
    assert responder.generate_participation_draft.call_args.kwargs['model_profile'] == expected


def test_ready_writer_profile_unknown_route_is_empty():
    from yeoman_gateway.app.bootstrap import _ready_writer_profile
    config = SimpleNamespace(models=SimpleNamespace(routes={}, profiles={}))
    assert _ready_writer_profile(config, 'participation.writer_humor') == ''
