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
async def test_owner_restore_asks_then_starts(channel) -> None:
    ch, replies, handled = channel
    await ch._on_deploy_command(_update("/restore"), None)
    await ch._on_deploy_command(_update("/restore_yes"), None)
    assert handled == ["confirm_restore", "restore"]
    assert replies == ["ok confirm_restore", "ok restore"]


@pytest.mark.asyncio
async def test_owner_menu_is_scoped_to_the_owner_chat(channel) -> None:
    from types import SimpleNamespace

    ch, _, _ = channel
    calls: list[tuple[list, object]] = []

    async def set_my_commands(commands, scope=None):
        calls.append((commands, scope))

    ch._app = SimpleNamespace(bot=SimpleNamespace(set_my_commands=set_my_commands))
    await ch._register_owner_menu()
    assert len(calls) == 1
    commands, scope = calls[0]
    assert scope.chat_id == 123
    names = [c.command for c in commands]
    assert {"start", "help", "deploy_status", "restore", "deploy"} <= set(names)
    assert "restore_yes" not in names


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
