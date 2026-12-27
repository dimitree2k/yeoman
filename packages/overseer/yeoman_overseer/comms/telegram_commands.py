"""Owner deploy commands on Telegram while the Gateway is down.

Normally the Gateway's Telegram channel answers ``/restore``, ``/deploy`` and
``/deploy status``. When a bad deploy keeps the Gateway from running, nothing polls
the bot, so the Overseer takes over: only while ``yeoman-gateway.service`` has been
inactive for two checks in a row (Telegram allows one poller per bot), it reads
pending updates without long polling and acts on the newest fresh owner command.
Updates are confirmed only up to that command, so later messages stay for the
Gateway; nothing else is ever answered.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from yeoman_shared import deploy_control

logger = logging.getLogger(__name__)

#: An older command (sent before the outage was noticed) is not replayed.
MAX_COMMAND_AGE_S = 15 * 60


async def gateway_unit_active() -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl", "--user", "is-active", "--quiet", "yeoman-gateway.service",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


class TelegramFallbackCommands:
    def __init__(
        self,
        bot_token: str,
        owners: frozenset[str],
        *,
        gateway_active: Callable[[], Awaitable[bool]] = gateway_unit_active,
        handle: Callable[[str], str] = deploy_control.handle_owner_command,
        client: httpx.AsyncClient | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._token = bot_token
        self._owners = owners
        self._gateway_active = gateway_active
        self._handle = handle
        self._client = client
        self._now = now
        self._down_checks = 0

    async def tick(self) -> str | None:
        """One check; returns the mode it acted on, if any."""
        if await self._gateway_active():
            self._down_checks = 0
            return None
        self._down_checks += 1
        if self._down_checks < 2 or not self._token or not self._owners:
            return None
        updates = await self._call("getUpdates", {"timeout": 0, "allowed_updates": ["message"]})
        command: tuple[int, str, Any] | None = None
        for update in updates or []:
            message = update.get("message") or {}
            sender = (message.get("from") or {}).get("id")
            chat = message.get("chat") or {}
            mode = deploy_control.parse_owner_command(message.get("text"))
            if (
                mode is not None
                and deploy_control.is_owner_private_chat(sender, chat.get("type"), self._owners)
                and self._now() - float(message.get("date") or 0) <= MAX_COMMAND_AGE_S
            ):
                command = (int(update["update_id"]), mode, chat.get("id"))
        if command is None:
            return None
        update_id, mode, chat_id = command
        await self._call("getUpdates", {"offset": update_id + 1, "timeout": 0, "limit": 1})
        logger.warning("Gateway down: acting on Telegram owner command %s", mode)
        reply = await asyncio.to_thread(self._handle, mode)
        await self._call("sendMessage", {
            "chat_id": chat_id,
            "text": f"(Gateway is down; the Overseer answered.)\n{reply}",
        })
        return mode

    async def _call(self, method: str, payload: dict[str, Any]) -> list[dict[str, Any]] | None:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        try:
            if self._client is not None:
                resp = await self._client.post(url, json=payload)
            else:
                async with httpx.AsyncClient(timeout=15) as client:
                    resp = await client.post(url, json=payload)
            resp.raise_for_status()
            result = resp.json().get("result")
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Telegram %s failed: %s", method, type(exc).__name__)
            return None
        return result if isinstance(result, list) else None
