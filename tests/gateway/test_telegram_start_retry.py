"""A network timeout while Telegram starts is retried, and stopping a half-started bot is quiet."""

from __future__ import annotations

from typing import Any

import pytest
from telegram.error import TimedOut
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels import telegram as telegram_module
from yeoman_gateway.channels.telegram import TELEGRAM_SERVICE, TelegramChannel
from yeoman_shared.config.schema import TelegramConfig
from yeoman_shared.desired_state import DesiredStateStore
from yeoman_shared.utils.helpers import get_operational_store_path


@pytest.fixture(autouse=True)
def _fresh_budget():
    DesiredStateStore().set(TELEGRAM_SERVICE, "running")
    path = get_operational_store_path("telegram_connect_budget")
    path.unlink(missing_ok=True)
    yield
    path.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_timeout_during_start_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = TelegramChannel(TelegramConfig(token="123:abc"), MessageBus())
    calls: list[str] = []

    async def flaky_poll() -> None:
        calls.append("poll")
        if len(calls) == 1:
            raise TimedOut()
        channel._running = False  # second session "runs" and is then stopped

    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(telegram_module.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(channel, "_poll_until_held", flaky_poll)

    await channel.start()  # must not raise TimedOut out of start()

    assert calls == ["poll", "poll"]
    assert channel._connect_budget().attempts_within(3600) == 1


class _FakeUpdater:
    def __init__(self, running: bool) -> None:
        self.running = running
        self.stopped = False

    async def stop(self) -> None:
        if not self.running:
            raise RuntimeError("This Updater is not running!")
        self.stopped = True
        self.running = False


class _FakeApp:
    def __init__(self, *, app_running: bool, updater_running: bool) -> None:
        self.running = app_running
        self.updater = _FakeUpdater(updater_running)
        self.events: list[str] = []

    async def stop(self) -> None:
        if not self.running:
            raise RuntimeError("This Application is not running!")
        self.running = False
        self.events.append("stop")

    async def shutdown(self) -> None:
        self.events.append("shutdown")


@pytest.mark.asyncio
async def test_stop_after_failed_start_does_not_raise() -> None:
    channel = TelegramChannel(TelegramConfig(token="123:abc"), MessageBus())
    app: Any = _FakeApp(app_running=True, updater_running=False)
    channel._app = app

    await channel.stop()

    assert app.updater.stopped is False
    assert app.events == ["stop", "shutdown"]
    assert channel._app is None


@pytest.mark.asyncio
async def test_stop_of_running_bot_still_stops_everything() -> None:
    channel = TelegramChannel(TelegramConfig(token="123:abc"), MessageBus())
    app: Any = _FakeApp(app_running=True, updater_running=True)
    channel._app = app

    await channel.stop()

    assert app.updater.stopped is True
    assert app.events == ["stop", "shutdown"]
