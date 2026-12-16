from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from yeoman_gateway.adapters.policy_engine import EnginePolicyAdapter
from yeoman_gateway.adapters.responder_llm import LLMResponder
from yeoman_gateway.agent.tools.base import Tool
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.core.models import InboundEvent, PolicyDecision
from yeoman_gateway.media.router import ModelRouter
from yeoman_gateway.policy.engine import PolicyEngine
from yeoman_gateway.policy.schema import PolicyConfig
from yeoman_gateway.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from yeoman_gateway.session.manager import SessionManager
from yeoman_gateway.storage.private_handoff import PrivateHandoffStore
from yeoman_shared.config.schema import ModelProfile, ModelRoutingConfig


class _TextualToolThenAnswerProvider(LLMProvider):
    def __init__(self, first_response: str) -> None:
        super().__init__()
        self.first_response = first_response
        self.calls = 0
        self.second_messages: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content=self.first_response)
        if "The market answer could not be assembled" in str(messages[-1].get("content")):
            return LLMResponse(content="I can't put a reliable market answer together right now.")
        self.second_messages = messages
        return LLMResponse(content="eBay hat genug Baustellen: Search, Fees, Seller Trust.")

    def get_default_model(self) -> str:
        return "dummy/model"


class _RecordingDeepResearchTool(Tool):
    name = "deep_research"
    description = "record deep research calls"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "depth": {"type": "string"},
            "max_results": {"type": "integer"},
        },
        "required": ["query"],
    }

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "research result: eBay marketplace execution has declined"


class _RecordingMarketQuoteTool(Tool):
    name = "market_quote"
    description = "record market quote calls"
    parameters = {
        "type": "object",
        "properties": {
            "symbols": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["symbols"],
    }

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return '{"ok": true, "quotes": [{"symbol": "NVDA", "percent_change": -2.5}]}'


class _RecordingMarketIntelligenceTool(Tool):
    name = "market_intelligence"
    description = "record market intelligence calls"
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "symbols": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["query"],
    }

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return '{"ok": true, "quotes": [{"symbol": "AMD", "percent_change": 3.2}]}'


class _MarketAnswerProvider(LLMProvider):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__()
        self.responses = list(responses)
        self.calls = 0
        self.messages: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning, response_format
        self.calls += 1
        self.messages.append(messages)
        return self.responses.pop(0)

    def get_default_model(self) -> str:
        return "dummy/model"


class _MarketEvidenceTool(Tool):
    name = "market_intelligence"
    description = "return market evidence"
    parameters = {
        "type": "object",
        "properties": {"query": {"type": "string"}},
        "required": ["query"],
    }

    async def execute(self, **kwargs: Any) -> str:
        del kwargs
        return (
            '{"ok":true,"quotes":[{"symbol":"AMD","pct":9.2}],'
            '"news":[{"source":"Reuters","headline":"AMD rises after chip pricing report",'
            '"summary":"A report points to higher chip prices."}],"macro_context":[]}'
        )


class _ReasoningToolThenAnswerProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.second_messages: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content="I need fresh data.",
                reasoning_content="This requires a tool call before answering.",
                tool_calls=[
                    ToolCallRequest(
                        id="call_reasoning_1",
                        name="deep_research",
                        arguments={"query": "eBay strategic mistakes"},
                    )
                ],
            )
        self.second_messages = messages
        return LLMResponse(content="eBay hat genug Baustellen: Search, Fees, Seller Trust.")

    def get_default_model(self) -> str:
        return "deepseek-v4-flash"


class _RecordingProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        self.calls.append(
            {
                "messages": messages,
                "tools": tools,
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "reasoning": reasoning,
            }
        )
        return LLMResponse(content="kurz.")

    def get_default_model(self) -> str:
        return "fallback/model"


class _DeferredPromiseThenAnswerProvider(LLMProvider):
    def __init__(self, *, repeat_promise: bool = False) -> None:
        super().__init__()
        self.calls = 0
        self.repeat_promise = repeat_promise
        self.second_messages: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        if self.calls == 1 or self.repeat_promise:
            if self.calls == 2:
                self.second_messages = messages
            return LLMResponse(content="Ich muss erst aktuelle Marktdaten checken. Einen Moment.")
        self.second_messages = messages
        return LLMResponse(content="Heute ist Tech stark, Banken sind schwach, sonst wenig Drama.")

    def get_default_model(self) -> str:
        return "dummy/model"


class _GermanMarketPromiseThenAnswerProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0
        self.second_messages: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content="Ich rufe die aktuellen Marktdaten für NVIDIA ab.")
        self.second_messages = messages
        return LLMResponse(content="NVDA ist heute leicht grün; Haupttreiber sind AI-Capex und Analysten-Upgrades.")

    def get_default_model(self) -> str:
        return "dummy/model"


class _MarketPreflightAnswerProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[list[dict[str, Any]]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.calls.append(messages)
        return LLMResponse(content="NVDA: 212,06 $, +2,3 %. Gründe: AI-Capex bleibt stark; Edge/Jetson-Preisstory stützt Pricing-Power.")

    def get_default_model(self) -> str:
        return "dummy/model"


class _ClarifyingQuestionProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del messages, tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        return LLMResponse(content="Welche Aktie meinst du?")

    def get_default_model(self) -> str:
        return "dummy/model"


def _event() -> InboundEvent:
    return InboundEvent(
        channel="whatsapp",
        chat_id="group@g.us",
        sender_id="u1",
        content="Arvid, mach mal deep search zu eBay",
        is_group=True,
        mentioned_bot=True,
    )


def _decision() -> PolicyDecision:
    return PolicyDecision(
        accept_message=True,
        should_respond=True,
        allowed_tools=frozenset({"deep_research"}),
        reason="test",
    )


def test_responder_registers_extended_tavily_tools(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=_TextualToolThenAnswerProvider("done"),
        workspace=workspace,
        max_iterations=1,
    )

    try:
        assert {
            "web_search",
            "web_fetch",
            "web_map",
            "web_crawl",
            "deep_research",
            "market_quote",
            "market_intelligence",
            "delete_message",
        } <= responder.tool_names
    finally:
        # No async resources were opened in this test.
        pass



@pytest.fixture(autouse=True)
def _project_whatsapp_responder_history(monkeypatch, request, tmp_path):
    from tests.gateway.history_test_helpers import install_projected_responder_history

    install_projected_responder_history(monkeypatch, request, tmp_path)


@pytest.mark.asyncio
async def test_fenced_textual_tool_call_is_executed_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _TextualToolThenAnswerProvider(
        '```deep_research(query="eBay Inc. strategic mistakes", min_pages=10)\n```'
    )
    tool = _RecordingDeepResearchTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out == "eBay hat genug Baustellen: Search, Fees, Seller Trust."
    assert provider.calls == 2
    assert tool.calls == [{"query": "eBay Inc. strategic mistakes", "min_pages": 10}]
    assert provider.second_messages[-2]["role"] == "assistant"
    assert provider.second_messages[-2]["tool_calls"][0]["function"]["name"] == "deep_research"
    assert provider.second_messages[-1]["role"] == "tool"
    assert provider.second_messages[-1]["name"] == "deep_research"


@pytest.mark.asyncio
async def test_json_textual_tool_call_is_executed_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _TextualToolThenAnswerProvider(
        '{"tool": "deep_research", "arguments": {"query": "eBay failures", "max_results": 4}}'
    )
    tool = _RecordingDeepResearchTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out == "eBay hat genug Baustellen: Search, Fees, Seller Trust."
    assert provider.calls == 2
    assert tool.calls == [{"query": "eBay failures", "max_results": 4}]


@pytest.mark.asyncio
async def test_market_quote_textual_tool_call_is_executed_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _TextualToolThenAnswerProvider(
        '{"tool": "market_quote", "arguments": {"symbols": ["NVDA", "AMD"]}}'
    )
    tool = _RecordingMarketQuoteTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(
        _event(),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({"market_quote"}),
            reason="test",
        ),
    )

    await responder.aclose()

    assert out == "eBay hat genug Baustellen: Search, Fees, Seller Trust."
    assert provider.calls == 2
    assert tool.calls == [{"symbols": ["NVDA", "AMD"]}]


@pytest.mark.asyncio
async def test_market_intelligence_textual_tool_call_is_executed_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _TextualToolThenAnswerProvider(
        '{"tool": "market_intelligence", "arguments": {"query": "why is AMD moving?", "symbols": ["AMD"]}}'
    )
    tool = _RecordingMarketIntelligenceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(
        _event(),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({"market_intelligence"}),
            reason="test",
        ),
    )

    await responder.aclose()

    assert out == "I can't put a reliable market answer together right now."
    assert provider.calls == 4
    assert tool.calls == [{"query": "why is AMD moving?", "symbols": ["AMD"]}]


@pytest.mark.asyncio
async def test_market_intelligence_repairs_quote_only_answer_from_tool_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _MarketAnswerProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(
                        id="market_call_1",
                        name="market_intelligence",
                        arguments={"query": "why is AMD up?"},
                    )
                ],
            ),
            LLMResponse(content="AMD is up 9.2% today."),
            LLMResponse(
                content=(
                    '{"answer":"AMD is up 9.2%; a report points to higher chip prices, '
                    'but that catalyst is not a confirmed company announcement.",'
                    '"coverage":"catalyst",'
                    '"evidence_ids":["market_call_1:quote:0","market_call_1:news:0"]}'
                )
            ),
        ]
    )
    tool = _MarketEvidenceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=4,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(
        InboundEvent(
            channel="whatsapp",
            chat_id="group@g.us",
            sender_id="u1",
            content="Arvid, why is AMD up?",
            is_group=True,
            mentioned_bot=True,
        ),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({"market_intelligence"}),
            reason="test",
        ),
    )

    await responder.aclose()

    assert out == (
        "AMD is up 9.2%; a report points to higher chip prices, but that catalyst is not "
        "a confirmed company announcement."
    )
    assert provider.calls == 3
    assert any("quote-only" in str(message) for message in provider.messages[-1])


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (None, "chars=0 fenced=False json_object=none"),
        ("AMD is up today.", "chars=16 fenced=False json_object=none"),
        ('Sure: {"note": 1} done', "chars=22 fenced=False json_object=other"),
        (
            'Here it is:\n```json\n{"answer": "x", "coverage": "uncertain"}\n```\nThanks',
            "chars=71 fenced=True json_object=contract",
        ),
        ("{broken {", "chars=9 fenced=False json_object=none"),
    ],
)
def test_market_answer_reply_shape_describes_reply_without_text(
    content: str | None, expected: str
) -> None:
    from yeoman_gateway.adapters.responder_llm import _market_answer_reply_shape

    assert _market_answer_reply_shape(content) == expected


@pytest.mark.asyncio
async def test_market_answer_rejection_logs_reply_shape_not_text(tmp_path: Path) -> None:
    from loguru import logger

    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _MarketAnswerProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(
                        id="market_call_1",
                        name="market_intelligence",
                        arguments={"query": "is AMD trading?"},
                    )
                ],
            ),
            LLMResponse(content="Prose draft one about AMD."),
            LLMResponse(
                content=(
                    'Prose draft two: {"answer":"AMD is up 9.2%.","coverage":"uncertain",'
                    '"evidence_ids":["market_call_1:quote:0"]}'
                )
            ),
            LLMResponse(content="I can't put a reliable market answer together right now."),
        ]
    )
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=4,
    )
    responder.tools.register(_MarketEvidenceTool())
    warnings: list[str] = []
    sink = logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING")
    try:
        out = await responder.generate_reply(
            InboundEvent(
                channel="whatsapp",
                chat_id="group@g.us",
                sender_id="u1",
                content="Arvid, is AMD trading?",
                is_group=True,
                mentioned_bot=True,
            ),
            PolicyDecision(
                accept_message=True,
                should_respond=True,
                allowed_tools=frozenset({"market_intelligence"}),
                reason="test",
            ),
        )
    finally:
        logger.remove(sink)
        await responder.aclose()

    assert provider.calls == 4
    assert out == "I can't put a reliable market answer together right now."
    assert not any(c.isdigit() for c in out)
    market_warnings = [line for line in warnings if "market answer" in line.lower()]
    assert len(market_warnings) == 2
    assert "chars=26 fenced=False json_object=none" in market_warnings[0]
    assert "json_object=contract" in market_warnings[1]
    assert not any("Prose draft" in line for line in market_warnings)


@pytest.mark.asyncio
async def test_reasoning_content_is_replayed_after_tool_call(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _ReasoningToolThenAnswerProvider()
    tool = _RecordingDeepResearchTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out == "eBay hat genug Baustellen: Search, Fees, Seller Trust."
    assert provider.calls == 2
    assert provider.second_messages[-2]["role"] == "assistant"
    assert provider.second_messages[-2]["reasoning_content"] == (
        "This requires a tool call before answering."
    )
    assert provider.second_messages[-2]["tool_calls"][0]["id"] == "call_reasoning_1"
    assert provider.second_messages[-1]["role"] == "tool"


@pytest.mark.asyncio
async def test_deferred_work_promise_is_repaired_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _DeferredPromiseThenAnswerProvider()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out == "Heute ist Tech stark, Banken sind schwach, sonst wenig Drama."
    assert provider.calls == 2
    repair_messages = [
        message["content"]
        for message in provider.second_messages
        if message["role"] == "system"
    ]
    assert any("only promised future work" in message for message in repair_messages)
    assert any("call an available tool now" in message for message in repair_messages)


@pytest.mark.asyncio
async def test_german_market_fetch_promise_is_repaired_before_reply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _GermanMarketPromiseThenAnswerProvider()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )

    out = await responder.generate_reply(
        _event(),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({"market_intelligence"}),
            reason="test",
        ),
    )

    await responder.aclose()

    assert out == "NVDA ist heute leicht grün; Haupttreiber sind AI-Capex und Analysten-Upgrades."
    assert provider.calls == 2
    repair_messages = [
        message["content"]
        for message in provider.second_messages
        if message["role"] == "system"
    ]
    assert any("only promised future work" in message for message in repair_messages)


@pytest.mark.asyncio
async def test_v1_does_not_semantically_prefetch_market_tool_from_company_words(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _MarketPreflightAnswerProvider()
    tool = _RecordingMarketIntelligenceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )
    responder.tools.register(tool)

    out = await responder.generate_reply(
        InboundEvent(
            channel="whatsapp",
            chat_id="group@g.us",
            sender_id="u1",
            content="Arvid, was ist heute bei NVIDIA los? Bitte aktuelle Zahlen und die zwei wichtigsten Gründe, maximal 4 kurze Sätze.",
            is_group=True,
            mentioned_bot=True,
        ),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({"market_intelligence"}),
            reason="test",
        ),
    )

    await responder.aclose()

    assert out == "NVDA: 212,06 $, +2,3 %. Gründe: AI-Capex bleibt stark; Edge/Jetson-Preisstory stützt Pricing-Power."
    assert len(provider.calls) == 1
    assert tool.calls == []
    assert all(message["role"] != "tool" for message in provider.calls[0])


@pytest.mark.asyncio
async def test_repeated_deferred_work_promise_is_suppressed(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _DeferredPromiseThenAnswerProvider(repeat_promise=True)
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out is None
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_clarifying_question_is_not_treated_as_deferred_work(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _ClarifyingQuestionProvider()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        max_iterations=3,
    )

    out = await responder.generate_reply(_event(), _decision())

    await responder.aclose()

    assert out == "Welche Aktie meinst du?"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_responder_applies_resolved_profile_temperature(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _RecordingProvider()
    router = ModelRouter(
        ModelRoutingConfig(
            profiles={
                "assistant_default": ModelProfile(
                    kind="chat",
                    model="deepseek-v4-flash",
                    provider="deepseek",
                    temperature=0.42,
                    max_tokens=1234,
                )
            },
            routes={"assistant.reply": "assistant_default"},
        )
    )
    responder = LLMResponder(
        bus=MessageBus(),
        provider=_RecordingProvider(),
        workspace=workspace,
        model_router=router,
        routed_provider_factory=lambda model, provider_name: provider,
        max_iterations=1,
    )

    out = await responder.generate_reply(
        _event(),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset(),
            reason="test",
            model_profile="assistantDefault",
        ),
    )

    await responder.aclose()

    assert out == "kurz."
    assert provider.calls[0]["model"] == "deepseek-v4-flash"
    assert provider.calls[0]["temperature"] == 0.42
    assert provider.calls[0]["max_tokens"] == 1234


class _HandoffSendVoiceProvider(LLMProvider):
    def __init__(self, *, chat_id: str = "4915234038957") -> None:
        super().__init__()
        self.chat_id = chat_id

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del messages, tools, model, max_tokens, temperature, reasoning
        return LLMResponse(
            content=None,
            tool_calls=[
                ToolCallRequest(
                    id="voice_1",
                    name="send_voice",
                    arguments={
                        "chat_id": self.chat_id,
                        "content": "Glueckwunsch zur Million.",
                    },
                )
            ],
        )

    def get_default_model(self) -> str:
        return "test/model"


class _HandoffRepairThenAnswerProvider(LLMProvider):
    def __init__(self, *, chat_id: str = "4915234038957") -> None:
        super().__init__()
        self.calls = 0
        self.chat_id = chat_id

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del messages, tools, model, max_tokens, temperature, reasoning
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(
                content=None,
                tool_calls=[
                    ToolCallRequest(
                        id="voice_1",
                        name="send_voice",
                        arguments={
                            "chat_id": self.chat_id,
                            "content": "Glueckwunsch zur Million.",
                        },
                    )
                ],
            )
        return LLMResponse(content="Soll ich das hier in die Gruppe oder privat schicken?")

    def get_default_model(self) -> str:
        return "test/model"


class _HandoffTextProvider(LLMProvider):
    def __init__(self) -> None:
        super().__init__()
        self.messages: list[dict[str, Any]] = []

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        reasoning: dict[str, Any] | None = None,
    ) -> LLMResponse:
        del tools, model, max_tokens, temperature, reasoning
        self.messages = messages
        return LLMResponse(content="Sehr gern, und dann zurueck in die Gruppe damit.")

    def get_default_model(self) -> str:
        return "test/model"


class _HandoffDeliveredVoiceTool(Tool):
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return "send_voice"

    @property
    def description(self) -> str:
        return "test voice sender"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "chat_id": {"type": "string"},
            },
            "required": ["content"],
        }

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        target = str(kwargs.get("chat_id") or "").strip()
        if target and "@" not in target:
            target = f"{target}@s.whatsapp.net"
        return f"Voice message delivered to whatsapp:{target}."


def _handoff_decision(*, tools: frozenset[str] = frozenset({"send_voice"})) -> PolicyDecision:
    return PolicyDecision(
        accept_message=True,
        should_respond=True,
        allowed_tools=tools,
        reason="test",
    )


def _handoff_group_event(content: str) -> InboundEvent:
    return InboundEvent(
        channel="whatsapp",
        chat_id="group@g.us",
        sender_id="4915234038957",
        content=content,
        is_group=True,
        mentioned_bot=True,
    )


@pytest.mark.asyncio
async def test_private_voice_send_creates_handoff(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sessions = SessionManager(workspace, sessions_dir=workspace / "sessions")
    handoffs = PrivateHandoffStore(workspace / "private_handoffs.json")
    voice_tool = _HandoffDeliveredVoiceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=_HandoffSendVoiceProvider(),
        workspace=workspace,
        session_manager=sessions,
        private_handoff_store=handoffs,
        max_iterations=1,
    )
    responder.tools.register(voice_tool)

    out = await responder.generate_reply(
        _handoff_group_event("@bot schick mir das privat als Voice"),
        _handoff_decision(),
    )

    await responder.aclose()

    assert out is None
    assert len(voice_tool.calls) == 1

    handoff = handoffs.find_active(
        channel="whatsapp",
        chat_id="4915234038957@s.whatsapp.net",
        sender_id="4915234038957",
    )
    assert handoff is not None
    assert handoff.target_chat_id == "4915234038957@s.whatsapp.net"
    assert handoff.origin_chat_id == "group@g.us"
    assert handoff.remaining_replies == 5


@pytest.mark.asyncio
async def test_group_request_cannot_silently_dm_without_private_intent(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    voice_tool = _HandoffDeliveredVoiceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=_HandoffRepairThenAnswerProvider(chat_id="499999999999"),
        workspace=workspace,
        max_iterations=2,
    )
    responder.tools.register(voice_tool)

    out = await responder.generate_reply(
        _handoff_group_event("@bot gratuliere mir mal in einer Voice"),
        _handoff_decision(),
    )

    await responder.aclose()

    assert out == "Soll ich das hier in die Gruppe oder privat schicken?"
    assert voice_tool.calls == []




@pytest.mark.asyncio
async def test_private_delivery_requires_resolvable_target(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    voice_tool = _HandoffDeliveredVoiceTool()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=_HandoffRepairThenAnswerProvider(chat_id="499999999999"),
        workspace=workspace,
        max_iterations=2,
    )
    responder.tools.register(voice_tool)

    out = await responder.generate_reply(
        _handoff_group_event("@bot schick das privat rueber"),
        _handoff_decision(),
    )

    await responder.aclose()

    assert out == "Soll ich das hier in die Gruppe oder privat schicken?"
    assert voice_tool.calls == []


def test_policy_adapter_allows_active_private_handoff_without_chat_policy(tmp_path: Path) -> None:
    policy = PolicyConfig.model_validate(
        {
            "channels": {
                "whatsapp": {
                    "default": {
                        "whoCanTalk": {"mode": "owner_only"},
                        "whenToReply": {"mode": "all"},
                    }
                }
            }
        }
    )
    engine = PolicyEngine(policy, workspace=tmp_path, apply_channels={"whatsapp"})
    handoffs = PrivateHandoffStore(tmp_path / "private_handoffs.json")
    handoffs.open(
        channel="whatsapp",
        target_chat_id="4915234038957@s.whatsapp.net",
        target_sender_id="4915234038957",
        origin_chat_id="group@g.us",
        origin_label="group@g.us",
    )
    adapter = EnginePolicyAdapter(
        engine=engine,
        known_tools={"message", "send_voice", "web_search"},
        workspace=tmp_path,
        private_handoff_store=handoffs,
    )

    decision = adapter.evaluate(
        InboundEvent(
            channel="whatsapp",
            chat_id="45973447385305@lid",
            sender_id="4915234038957",
            content="Danke dir",
            is_group=False,
        )
    )

    assert decision.accept_message is True
    assert decision.should_respond is True
    assert decision.reason == "private_handoff"
    assert decision.allowed_tools == frozenset()
    assert decision.private_handoff_active is True
    assert decision.private_handoff_origin_chat_id == "group@g.us"
    assert decision.private_handoff_remaining_replies == 5


@pytest.mark.asyncio
async def test_private_handoff_reply_consumes_budget_and_prompts_final_boundary(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    handoffs = PrivateHandoffStore(workspace / "private_handoffs.json")
    opened = handoffs.open(
        channel="whatsapp",
        target_chat_id="4915234038957@s.whatsapp.net",
        target_sender_id="4915234038957",
        origin_chat_id="group@g.us",
        origin_label="Kegelgruppe",
    )
    for _ in range(4):
        handoffs.consume_reply(opened.id)
    active = handoffs.find_active(
        channel="whatsapp",
        chat_id="45973447385305@lid",
        sender_id="4915234038957",
    )
    assert active is not None
    provider = _HandoffTextProvider()
    responder = LLMResponder(
        bus=MessageBus(),
        provider=provider,
        workspace=workspace,
        private_handoff_store=handoffs,
        max_iterations=1,
    )

    out = await responder.generate_reply(
        InboundEvent(
            channel="whatsapp",
            chat_id="45973447385305@lid",
            sender_id="4915234038957",
            content="haha danke",
            is_group=False,
        ),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset(),
            reason="private_handoff",
            private_handoff_active=True,
            private_handoff_id=active.id,
            private_handoff_origin_chat_id=active.origin_chat_id,
            private_handoff_origin_label=active.origin_label,
            private_handoff_remaining_replies=active.remaining_replies,
        ),
    )

    await responder.aclose()

    assert out == "Sehr gern, und dann zurueck in die Gruppe damit."
    assert handoffs.find_active(
        channel="whatsapp",
        chat_id="45973447385305@lid",
        sender_id="4915234038957",
    ) is None
    prompt_text = "\n".join(
        str(message.get("content") or "") for message in provider.messages
    )
    assert "origin_chat: Kegelgruppe" in prompt_text
    assert "final allowed private reply" in prompt_text
    assert "Do not use a fixed template" in prompt_text
