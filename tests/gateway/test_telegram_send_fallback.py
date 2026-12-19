"""Telegram send: plain-text fallback only for rejected markup, not network errors."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from telegram.error import BadRequest, TimedOut
from yeoman_gateway.bus.events import OutboundMessage
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels.telegram import TelegramChannel
from yeoman_shared.config.schema import TelegramConfig


def _channel(failure: Exception) -> tuple[TelegramChannel, list[dict]]:
    calls: list[dict] = []

    async def send_message(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise failure
        return SimpleNamespace(message_id=len(calls))

    channel = TelegramChannel(TelegramConfig(), MessageBus())
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))  # type: ignore[assignment]
    return channel, calls


def _send(channel: TelegramChannel) -> None:
    message = OutboundMessage(channel="telegram", chat_id="1001", content="**bold** text")
    asyncio.run(channel.send(message))


def test_network_timeout_retries_with_formatting_kept() -> None:
    channel, calls = _channel(TimedOut())
    _send(channel)
    assert len(calls) == 2
    assert calls[1]["parse_mode"] == "HTML"
    assert calls[1]["text"] == calls[0]["text"]
    assert "<b>bold</b>" in calls[1]["text"]


def test_rejected_markup_falls_back_to_plain_text() -> None:
    channel, calls = _channel(BadRequest("Can't parse entities"))
    _send(channel)
    assert len(calls) == 2
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "**bold** text"
