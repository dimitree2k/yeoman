"""A sticker is a reaction, not a request (live 2026-12-10, molty python).

A winter-scene sticker sent right after Arvid's answer got a paragraph about not
identifying people in photos and a request for context. The sticker reacted to the
answer; it asked nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from yeoman_gateway.agent.context import ContextBuilder

from tests.gateway.test_replies_since_message import _reply


@pytest.fixture
def _responder_history(monkeypatch, request, tmp_path):
    from tests.gateway.history_test_helpers import install_projected_responder_history

    install_projected_responder_history(monkeypatch, request, tmp_path)


def test_a_sticker_turn_is_framed_as_a_reaction() -> None:
    text = ContextBuilder._with_sticker_context(
        "[Sticker]\n[sticker_description] A person in the snow.", {"media_kind": "sticker"}
    )

    block = text.split("\n\n", 1)[1]
    assert block.startswith("[Sticker Message]")
    assert "reaction" in block
    assert "Never describe the sticker, identify anyone in it" in block
    assert "::reaction::<emoji>" in block
    assert "[SKIP]" in block


def test_other_media_gets_no_sticker_block() -> None:
    assert ContextBuilder._with_sticker_context("hi", {}) == "hi"
    assert ContextBuilder._with_sticker_context("hi", None) == "hi"
    assert ContextBuilder._with_sticker_context("[Image]", {"media_kind": "image"}) == "[Image]"


def test_repair_guardrail_asks_back_casually_instead_of_explaining() -> None:
    rules = ContextBuilder._build_conversational_repair_guardrails()

    assert "'wdym?'" in rules
    assert "Do not explain what you cannot do" in rules


@pytest.mark.asyncio
@pytest.mark.usefixtures("_responder_history")
async def test_skip_on_a_sticker_sends_nothing(tmp_path: Path) -> None:
    result, shown = await _reply(tmp_path, {"media_kind": "sticker"})

    assert result is None
    assert any("[Sticker Message]" in content for content in shown)
