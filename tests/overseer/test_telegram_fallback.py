from __future__ import annotations

import httpx
import pytest
from yeoman_overseer.comms.telegram_commands import TelegramFallbackCommands

NOW = 1_800_000_000.0


def _update(uid: int, text: str, *, sender: int = 123, chat: str = "private", age: float = 5) -> dict:
    return {"update_id": uid, "message": {
        "text": text, "date": NOW - age, "from": {"id": sender}, "chat": {"id": sender, "type": chat},
    }}


def _poller(updates: list[dict], *, active: bool = False):
    calls: list[tuple[str, dict]] = []
    handled: list[str] = []

    def transport(request: httpx.Request) -> httpx.Response:
        import json

        method = request.url.path.rsplit("/", 1)[-1]
        calls.append((method, json.loads(request.content)))
        return httpx.Response(200, json={"ok": True, "result": updates if method == "getUpdates" else {}})

    async def gateway_active() -> bool:
        return active

    poller = TelegramFallbackCommands(
        "TOKEN", frozenset({"123"}),
        gateway_active=gateway_active,
        handle=lambda mode: handled.append(mode) or f"started {mode}",
        client=httpx.AsyncClient(transport=httpx.MockTransport(transport)),
        now=lambda: NOW,
    )
    return poller, calls, handled


@pytest.mark.asyncio
async def test_acts_only_after_two_down_checks_and_confirms_up_to_the_command() -> None:
    poller, calls, handled = _poller([_update(1, "hi"), _update(2, "/restore_yes"), _update(3, "later")])
    assert await poller.tick() is None
    assert calls == []
    assert await poller.tick() == "restore"
    assert handled == ["restore"]
    methods = [m for m, _ in calls]
    assert methods == ["getUpdates", "getUpdates", "sendMessage"]
    assert calls[1][1]["offset"] == 3
    assert "Overseer" in calls[2][1]["text"]


@pytest.mark.asyncio
async def test_never_polls_while_the_gateway_runs() -> None:
    poller, calls, handled = _poller([_update(1, "/restore")], active=True)
    for _ in range(3):
        assert await poller.tick() is None
    assert calls == [] and handled == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        _update(1, "/restore", sender=999),
        _update(1, "/restore", chat="group"),
        _update(1, "/restore", age=3600),
        _update(1, "please restore"),
    ],
)
async def test_ignores_everything_but_a_fresh_owner_command(update: dict) -> None:
    poller, calls, handled = _poller([update])
    await poller.tick()
    assert await poller.tick() is None
    assert handled == []
    assert [m for m, _ in calls] == ["getUpdates"]
