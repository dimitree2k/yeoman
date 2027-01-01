"""GLM's native tool-call tags leaking into argument strings (synthetic data only)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from yeoman_gateway.adapters.responder_llm import LLMResponder
from yeoman_gateway.agent.tools.base import Tool
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.core.models import InboundEvent, PolicyDecision
from yeoman_gateway.providers.base import LLMProvider, LLMResponse, ToolCallRequest
from yeoman_gateway.providers.tool_call_markup import repair_leaked_arguments

_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "period": {"type": "string"},
        "group": {"type": "string"},
        "max_messages": {"type": "integer"},
        "exact": {"type": "boolean"},
        "tags": {"type": "array", "items": {"type": "string"}},
    },
}


def _leak(first: str, *rest: tuple[str, str]) -> str:
    return first + "".join(f"</arg_value><arg_key>{k}</arg_key>{v}" for k, v in rest)


def test_leaked_arguments_are_split_and_typed() -> None:
    leaked = {"group": _leak("Book Club", ("max_messages", "\t15"), ("period", "\t2d"))}

    assert repair_leaked_arguments(leaked, _SCHEMA) == {
        "group": "Book Club",
        "max_messages": 15,
        "period": "2d",
    }


def test_full_template_and_non_string_types_are_recovered() -> None:
    leaked = {
        "query": "tea</arg_value>\n<arg_key>exact</arg_key>\n<arg_value>true</arg_value>"
        '\n<arg_key>tags</arg_key>\n<arg_value>["a", "b"]</arg_value>',
        "max_messages": 5,
    }

    assert repair_leaked_arguments(leaked, _SCHEMA) == {
        "query": "tea",
        "exact": True,
        "tags": ["a", "b"],
        "max_messages": 5,
    }


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({"group": "Book Club", "period": "2d"}, id="clean"),
        pytest.param({"group": _leak("Book Club", ("unknown", "x"))}, id="undeclared-name"),
        pytest.param(
            {"group": _leak("Book Club", ("period", "2d")), "period": "3d"}, id="conflicting-value"
        ),
        pytest.param(
            {"group": _leak("Book Club", ("period", "2d"), ("period", "3d"))}, id="repeated-name"
        ),
        pytest.param({"group": _leak("Book Club", ("max_messages", "many"))}, id="wrong-type"),
        pytest.param({"period3d": _leak("", ("query", "tea"))}, id="name-itself-broken"),
        pytest.param({"group": "Book Club</arg_value><arg_key>period"}, id="cut-off"),
        pytest.param({"query": "what does <arg_key> mean"}, id="tag-as-text"),
        pytest.param(["not", "an", "object"], id="list-instead-of-object"),
        pytest.param(None, id="null-instead-of-object"),
    ],
)
def test_anything_ambiguous_is_left_alone(arguments: Any) -> None:
    assert repair_leaked_arguments(arguments, _SCHEMA) is None


def test_union_type_in_schema_is_left_alone() -> None:
    schema = {
        "type": "object",
        "properties": {"group": {"type": "string"}, "limit": {"type": ["integer", "null"]}},
    }

    assert repair_leaked_arguments({"group": _leak("Book Club", ("limit", "5"))}, schema) is None


class _LeakingProvider(LLMProvider):
    def __init__(self, tool: str, arguments: dict[str, Any]) -> None:
        super().__init__()
        self._call = ToolCallRequest(id="call_1", name=tool, arguments=arguments)
        self.calls = 0
        self.second_messages: list[dict[str, Any]] = []

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResponse:
        del kwargs
        self.calls += 1
        if self.calls == 1:
            return LLMResponse(content=None, tool_calls=[self._call])
        self.second_messages = messages
        return LLMResponse(content="They talked about tea.")

    def get_default_model(self) -> str:
        return "dummy/model"


class _RecordingTool(Tool):
    description = "record calls"
    parameters = _SCHEMA
    name = ""

    def __init__(self, name: str) -> None:
        self.name = name  # type: ignore[misc]
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "ok"


@pytest.fixture(autouse=True)
def _project_whatsapp_responder_history(monkeypatch, request, tmp_path):
    from tests.gateway.history_test_helpers import install_projected_responder_history

    install_projected_responder_history(monkeypatch, request, tmp_path)


async def _run(tmp_path: Path, tool_name: str, arguments: dict[str, Any]):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    provider = _LeakingProvider(tool_name, arguments)
    tool = _RecordingTool(tool_name)
    responder = LLMResponder(
        bus=MessageBus(), provider=provider, workspace=workspace, max_iterations=3
    )
    responder.tools.register(tool)
    await responder.generate_reply(
        InboundEvent(
            channel="whatsapp",
            chat_id="group@g.us",
            sender_id="u1",
            content="what did the book club say?",
            is_group=True,
            mentioned_bot=True,
        ),
        PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=frozenset({tool_name}),
            reason="test",
        ),
    )
    await responder.aclose()
    return provider, tool


@pytest.mark.asyncio
async def test_read_only_tool_runs_with_repaired_arguments(tmp_path: Path) -> None:
    provider, tool = await _run(
        tmp_path, "recall_conversation", {"group": _leak("Book Club", ("period", "\t2d"))}
    )

    assert tool.calls == [{"group": "Book Club", "period": "2d"}]
    # The model must see the clean call, or it copies its own broken one.
    replayed = provider.second_messages[-2]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(replayed) == {"group": "Book Club", "period": "2d"}


@pytest.mark.asyncio
async def test_tool_with_side_effects_is_never_rewritten(tmp_path: Path) -> None:
    leaked = {"query": _leak("text", ("group", "Book Club"))}

    _, tool = await _run(tmp_path, "write_file", leaked)

    assert tool.calls == [leaked]
