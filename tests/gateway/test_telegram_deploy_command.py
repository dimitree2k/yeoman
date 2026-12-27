"""Owner /restore and /deploy on Telegram bypass the message pipeline."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels.telegram import TelegramChannel
from yeoman_shared import deploy_control
from yeoman_shared.config.schema import TelegramConfig


def _update(text: str, *, user_id: int = 123, chat_type: str = "private"):
    message = SimpleNamespace(text=text, chat=SimpleNamespace(type=chat_type))
    return SimpleNamespace(message=message, effective_user=SimpleNamespace(id=user_id))


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch):
    channel = TelegramChannel(TelegramConfig(token="123:abc"), MessageBus())
    replies: list[str] = []
    handled: list[str] = []

    async def archived(update, context) -> bool:
        return True

    async def reply(update, text: str, **_: object) -> None:
        replies.append(text)

    monkeypatch.setattr(channel, "_archive_native_update", archived)
    monkeypatch.setattr(channel, "_reply_text", reply)
    monkeypatch.setattr(deploy_control, "telegram_owner_ids", lambda: frozenset({"123"}))
    monkeypatch.setattr(
        deploy_control, "handle_owner_command", lambda mode: handled.append(mode) or f"ok {mode}"
    )
    return channel, replies, handled


@pytest.mark.asyncio
async def test_owner_restore_starts_the_restore(channel) -> None:
    ch, replies, handled = channel
    await ch._on_deploy_command(_update("/restore"), None)
    assert handled == ["restore"] and replies == ["ok restore"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update", [_update("/restore", user_id=999), _update("/restore", chat_type="group")]
)
async def test_others_get_no_reply(channel, update) -> None:
    ch, replies, handled = channel
    await ch._on_deploy_command(update, None)
    assert handled == [] and replies == []


@pytest.mark.asyncio
async def test_unknown_arguments_get_usage(channel) -> None:
    ch, replies, handled = channel
    await ch._on_deploy_command(_update("/deploy everything"), None)
    assert handled == [] and replies[0].startswith("Usage:")
