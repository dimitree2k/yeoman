"""Synthetic verification, prompt and participation delivery boundaries; no network."""
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from yeoman_gateway.adapters.responder_llm import build_participation_draft_prompt
from yeoman_gateway.agent.context import ContextBuilder
from yeoman_gateway.processing.participation import (
    JUDGE_RESPONSE_FORMAT,
    ParticipationDecisionError,
    ParticipationJudge,
)
from yeoman_gateway.processing.participation_verification import (
    ParticipationVerifier,
    VerificationResult,
)
from yeoman_gateway.providers.base import LLMResponse, ToolCallRequest

from tests.gateway.test_participation_integration import COMMENT, _opportunity, _runtime
from tests.gateway.test_participation_judge import _Client, _context, _payload
from tests.gateway.test_participation_judge import _opportunity as judge_opportunity

URL = "https://example.test/announcement"


def verdict(kind="supported", sources=None):
    import json
    return LLMResponse(content=json.dumps({"verdict": kind, "evidence": "On 2026-12-16 the company announced its listing.",
                                           "sources": [URL] if sources is None else sources}))


def tool_call(name="web_search", count=1):
    return LLMResponse(content=None, tool_calls=[ToolCallRequest(str(i), name, {"query": "synthetic claim"}) for i in range(count)])


class Tools:
    def __init__(self, result=None, missing=False):
        self.result = result or f"Results for: query\n1. Announcement\n   {URL}\n  Listed today."
        self.missing = missing
        self.calls = []

    def get_definitions(self):
        return [{"type": "function", "function": {"name": name}} for name in (['exec'] if self.missing else ['web_search', 'web_fetch', 'exec'])]

    def disabled_tools(self):
        return {}

    def get(self, name):
        async def execute(**kwargs):
            self.calls.append(name)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result
        return SimpleNamespace(validate_params=lambda params: [], execute=execute)


def verifier(replies, *, tools=None, deadline=30):
    provider = SimpleNamespace(chat=AsyncMock(side_effect=replies))
    return ParticipationVerifier(provider=provider, tools=tools or Tools(), model="fake", deadline_seconds=deadline)


@pytest.mark.parametrize("kind", ["supported", "contradicted"])
async def test_verified_evidence_is_first_and_writer_is_called(tmp_path, kind):
    verify = verifier([tool_call(), verdict(kind)])
    captured = []
    class Submission:
        async def verify(self, *, opportunity, decision):
            return await verify.verify(claim=decision.check_claim, chat_id=opportunity.chat_id)
        async def generate_draft(self, *, opportunity, decision, context):
            context['target_message_id'] = decision.target_message_id
            captured.append(build_participation_draft_prompt(context, decision.purpose))
            return "a verified synthetic comment"
        async def submit(self, **kwargs):
            return SimpleNamespace(state="sent", accepted=True, effect_id=kwargs['effect_id'])
    runtime, _, _, log = _runtime(tmp_path, decision=replace(COMMENT, verification="needed", check_claim="Company listed today"), submission=Submission())
    result = await runtime.evaluate_participation(_opportunity())
    assert result['status'] != 'generation_failed'
    assert len(captured) == 1
    prompt = captured[0]
    transcript = prompt[prompt.index('[VERIFIED EVIDENCE]\n'):]
    assert transcript.index('[VERIFIED EVIDENCE]') < transcript.index('[CURRENT]')
    assert f'Verdict: {kind}' in transcript and URL in transcript
    for call in verify.provider.chat.call_args_list:
        assert {d['function']['name'] for d in call.kwargs['tools']} == {'web_search', 'web_fetch'}
    log._conn.close()


@pytest.mark.parametrize(('replies','tools','reason'), [
    ([tool_call(), verdict('unclear')], None, 'unclear'),
    ([tool_call(), verdict(sources=[])], None, 'no_sources'),
    ([tool_call(), verdict()], Tools(result=RuntimeError('synthetic')), 'tool_error'),
    ([tool_call(), verdict(sources=['https://example.test'])], Tools(result='{"error":"failed","url":"https://example.test"}'), 'tool_error'),
    ([], Tools(missing=True), 'no_tools'),
])
async def test_verification_failure_releases_hold_and_records_silence(tmp_path, replies, tools, reason):
    verify = verifier(replies, tools=tools)
    generate = AsyncMock()
    submission = SimpleNamespace(verify=lambda **kw: verify.verify(claim='synthetic', chat_id='synthetic'), generate_draft=generate)
    runtime, _, _, log = _runtime(tmp_path, decision=replace(COMMENT, verification='needed', check_claim='synthetic'), submission=submission)
    result = await runtime.evaluate_participation(_opportunity())
    assert result['reason'] == f'verification_failed:{reason}'
    generate.assert_not_called()
    rows = log._conn.execute('SELECT disposition, reason FROM opportunity_dispositions').fetchall()
    assert any(row[0] == 'verification_failed' and row[1] == f'verification_failed:{reason}' for row in rows)
    log._conn.close()


async def test_deadline_and_process_serialization():
    import asyncio
    started = asyncio.Event()
    async def stalled(**kwargs):
        started.set()
        await asyncio.Event().wait()
    v = verifier([])
    v.provider.chat = stalled
    # The timeout is the behavior under test, not an event/thread wait budget.
    v.deadline_seconds = 0.1
    task = asyncio.create_task(v.verify(claim='x', chat_id='synthetic'))
    await asyncio.wait_for(started.wait(), 30)
    second = await verifier([]).verify(claim='x', chat_id='synthetic')
    assert second.reason == 'busy'
    assert (await task).reason == 'timeout'


@pytest.mark.parametrize(('replies','reason','count'), [
    ([tool_call(count=3)], 'tool_call_cap', 0),
    ([tool_call(), tool_call(), tool_call()], 'tool_call_cap', 2),
    ([tool_call('exec')], 'tool_not_allowed', 0),
    ([verdict(), verdict()], 'invalid_response', 0),
])
async def test_call_cap_and_source_provenance(replies, reason, count):
    tools = Tools()
    v = verifier(replies, tools=tools)
    result = await v.verify(claim='synthetic', chat_id='synthetic')
    assert result.reason == reason
    assert len(tools.calls) == count
    if count == 2:
        assert v.provider.chat.call_args_list[-1].kwargs['tools'] is None


@pytest.mark.parametrize(('fields','detail'), [
    ({'verification': 'needed', 'check_claim': ''}, 'invalid_check_claim'),
    ({'verification': 'needed', 'check_claim': 'x' * 241}, 'invalid_verification'),
    ({'verification': 'maybe'}, 'invalid_verification'),
])
async def test_judge_validates_verification(fields, detail):
    judge = ParticipationJudge(client=_Client(_payload(action='comment', **fields)))
    with pytest.raises(ParticipationDecisionError) as error:
        await judge.decide(judge_opportunity(), _context())
    assert error.value.detail == detail


async def test_none_is_inert_and_schema_requires_both_fields():
    judge = ParticipationJudge(client=_Client(_payload()))
    decision = await judge.decide(judge_opportunity(), _context())
    assert decision.verification == 'none' and decision.check_claim == ''
    schema = JUDGE_RESPONSE_FORMAT['json_schema']['schema']
    assert {'verification', 'check_claim'} <= set(schema['required'])
    assert 'Current local datetime:' in judge._client.calls[0][0]['content']


def test_writer_and_direct_prompt_rules():
    from yeoman_gateway.adapters.responder_llm import _PARTICIPATION_DRAFT_RULES
    assert 'Without a [VERIFIED EVIDENCE] block' in _PARTICIPATION_DRAFT_RULES
    assert 'never contradict it' in _PARTICIPATION_DRAFT_RULES
    rules = ContextBuilder._build_fact_verification_guardrails()
    assert 'fetch was attempted in this turn and failed' in rules
    assert 'recall_conversation (when available) was searched in this turn' in rules
    assert 'recent messages' in rules


@pytest.mark.parametrize('reason', ['timeout', 'no_tools'])
async def test_failed_or_unavailable_verifier_is_silent(tmp_path, reason):
    generate = AsyncMock()
    submission = SimpleNamespace(generate_draft=generate)
    if reason == 'timeout':
        submission.verify = AsyncMock(return_value=VerificationResult(reason='timeout'))
    runtime, _, _, log = _runtime(tmp_path, decision=replace(COMMENT, verification='needed', check_claim='synthetic'), submission=submission)
    result = await runtime.evaluate_participation(_opportunity())
    assert result['reason'] == f'verification_failed:{reason}'
    generate.assert_not_called()
    assert log._conn.execute("SELECT COUNT(*) FROM opportunity_dispositions WHERE disposition='verification_failed'").fetchone()[0] == 1
    log._conn.close()


async def test_two_calls_then_verdict_and_fetch_url_provenance():
    import json
    tools = Tools(result=json.dumps({'url': URL, 'text': 'Synthetic dated announcement'}))
    v = verifier([tool_call(), tool_call('web_fetch'), verdict()], tools=tools)
    result = await v.verify(claim='synthetic', chat_id='synthetic')
    assert result.verdict == 'supported'
    assert tools.calls == ['web_search', 'web_fetch']
    assert v.provider.chat.call_args_list[-1].kwargs['tools'] is None


@pytest.mark.parametrize('configured', [False, True])
async def test_verifier_route_or_chat_reply_profile(monkeypatch, configured):
    from yeoman_gateway.adapters.responder_llm import LLMResponder
    from yeoman_gateway.processing import participation_verification as module
    chosen = []
    reply = SimpleNamespace(model='reply-model', reasoning=None)
    verify_profile = SimpleNamespace(model='verify-model', reasoning=None)
    class Router:
        def resolve(self, key, *, channel):
            assert (key, channel) == ('participation.verify', 'whatsapp')
            if not configured:
                raise KeyError(key)
            return verify_profile
    responder = object.__new__(LLMResponder)
    responder._model_router = Router()
    responder._profile_for_name = lambda name: reply if name == 'chat-profile' else None
    responder._provider_for_profile = lambda profile: chosen.append(profile) or 'provider'
    responder.provider = 'default-provider'
    responder.model = 'default-model'
    responder.tools = Tools()
    async def verify(self, **kwargs):
        assert self.model == ('verify-model' if configured else 'reply-model')
        return VerificationResult(reason='unclear')
    monkeypatch.setattr(module.ParticipationVerifier, 'verify', verify)
    await responder.verify_participation_claim(claim='synthetic', channel='whatsapp', chat_id='synthetic', reply_profile='chat-profile')
    assert chosen == [verify_profile if configured else reply]


def test_verification_fields_change_rejudgement_signature():
    from yeoman_gateway.processing.participation_runtime import _decision_signature
    needed = replace(COMMENT, verification='needed', check_claim='claim one')
    assert _decision_signature(COMMENT) != _decision_signature(needed)
    assert _decision_signature(needed) != _decision_signature(replace(needed, check_claim='claim two'))


async def test_verification_log_is_one_content_free_line():
    from loguru import logger
    lines = []
    sink = logger.add(lambda message: lines.append(message.record['message']))
    try:
        result = await verifier([tool_call(), verdict()]).verify(claim='private synthetic claim', chat_id='synthetic')
    finally:
        logger.remove(sink)
    assert result.verdict == 'supported'
    records = [line for line in lines if line.startswith('participation_verification ')]
    assert len(records) == 1
    assert 'outcome=supported tool_calls=1 latency_ms=' in records[0]
    assert 'model=fake' in records[0]
    assert 'private synthetic claim' not in records[0] and URL not in records[0]


@pytest.mark.parametrize(('replies', 'tools', 'reason'), [
    ([tool_call(), RuntimeError('provider failed after search')], None, 'provider_error'),
    ([tool_call(), verdict(sources=[])], Tools(result=ValueError('tool failed')), 'tool_error'),
])
async def test_error_reason_tracks_the_failed_step(replies, tools, reason):
    result = await verifier(replies, tools=tools).verify(claim='synthetic', chat_id='synthetic')
    assert result.verdict == 'unclear' and result.reason == reason


async def test_verdict_before_any_tool_call_gets_one_retry():
    tools = Tools()
    v = verifier([verdict(), tool_call(), verdict()], tools=tools)
    result = await v.verify(claim='synthetic', chat_id='synthetic')
    assert result.verdict == 'supported'
    assert tools.calls == ['web_search']
    retry = v.provider.chat.call_args_list[1].kwargs
    from yeoman_gateway.processing.participation_verification import NO_TOOL_RETRY
    assert {'role': 'user', 'content': NO_TOOL_RETRY} in retry['messages']
    assert retry['tools'] is not None


async def test_one_failed_fetch_does_not_discard_the_search_evidence():
    import json

    class Mixed(Tools):
        def get(self, name):
            async def execute(**kwargs):
                self.calls.append(name)
                if name == 'web_fetch':
                    return json.dumps({'error': 'blocked', 'url': 'https://blocked.test/page'})
                return self.result
            return SimpleNamespace(validate_params=lambda params: [], execute=execute)

    tools = Mixed()
    v = verifier([tool_call(), tool_call('web_fetch'), verdict()], tools=tools)
    result = await v.verify(claim='synthetic', chat_id='synthetic')
    assert result.verdict == 'supported' and result.sources == (URL,)
    assert tools.calls == ['web_search', 'web_fetch']
    blocked = await verifier([tool_call('web_fetch'), tool_call(), verdict(sources=['https://blocked.test/page'])],
                             tools=Mixed()).verify(claim='synthetic', chat_id='synthetic')
    assert blocked.reason == 'invalid_response'


def test_check_targets_the_members_claim_as_of_now():
    from yeoman_gateway.adapters.responder_llm import _PARTICIPATION_DRAFT_RULES
    from yeoman_gateway.processing.participation import JUDGE_SYSTEM_PROMPT as SYSTEM_PROMPT
    from yeoman_gateway.processing.participation_verification import VERIFICATION_PROMPT
    assert "check_claim is the member's own claim as they stated it, as of now" in SYSTEM_PROMPT
    assert 'Knowledge lines hold only as of their verified date' in SYSTEM_PROMPT
    assert 'unclear, never contradicted' in VERIFICATION_PROMPT
    assert 'news from the last few days' in VERIFICATION_PROMPT
    assert 'It covers only its checked claim' in _PARTICIPATION_DRAFT_RULES


async def test_verdict_carries_the_checked_claim_into_the_writer_block():
    result = await verifier([tool_call(), verdict('contradicted')]).verify(claim='synthetic event happened today', chat_id='synthetic')
    assert result.claim == 'synthetic event happened today'
    block = result.render()
    assert block.index('Checked claim: synthetic event happened today') < block.index('Verdict: contradicted')
    assert 'Checked claim' not in VerificationResult('supported', 'e', (URL,), 'now').render()


async def test_unclear_check_stays_within_two_calls_and_is_silent(tmp_path):
    tools = Tools()
    verify = verifier([tool_call(count=2), verdict('unclear')], tools=tools)
    generate = AsyncMock()
    submission = SimpleNamespace(verify=lambda **kw: verify.verify(claim='synthetic', chat_id='synthetic'), generate_draft=generate)
    runtime, _, _, log = _runtime(tmp_path, decision=replace(COMMENT, verification='needed', check_claim='synthetic'), submission=submission)
    result = await runtime.evaluate_participation(_opportunity())
    assert result['reason'] == 'verification_failed:unclear'
    assert len(tools.calls) == 2
    generate.assert_not_called()
    log._conn.close()
