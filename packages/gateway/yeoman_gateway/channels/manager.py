"""Channel manager for coordinating chat channels."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from loguru import logger
from yeoman_shared.config.schema import Config

from yeoman_gateway.bus.events import OutboundMessage, ReactionMessage
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels.base import BaseChannel
from yeoman_gateway.core.control_ack import CONTROL_ACK_KEY, OwnerControlAcknowledgements
from yeoman_gateway.observability import private_log_identifier, safe_log_token
from yeoman_gateway.providers.openai_compatible import resolve_openai_compatible_credentials

if TYPE_CHECKING:
    from yeoman_shared.raw_archive.writer import RawArchive

    from yeoman_gateway.media.document_cache import DocumentCache
    from yeoman_gateway.media.router import ModelRouter
    from yeoman_gateway.media.storage import MediaStorage
    from yeoman_gateway.providers.factory import ProviderFactory
    from yeoman_gateway.session.manager import SessionManager



def build_raw_archive(config: Config) -> RawArchive | None:
    """The append-only raw archive for all channels, or None if owner-disabled."""
    raw_cfg = config.raw
    if not raw_cfg.enabled:
        logger.warning("raw message archive disabled by config (owner decision required)")
        return None
    from yeoman_shared.raw_archive.writer import RawArchive as RawArchiveWriter

    return RawArchiveWriter(
        media_enabled=raw_cfg.media.enabled,
        max_video_bytes=raw_cfg.media.max_video_bytes,
    )


class ChannelManager:
    """
    Manages chat channels and coordinates message routing.

    Responsibilities:
    - Initialize enabled channels (Telegram, WhatsApp, etc.)
    - Start/stop channels
    - Route outbound messages
    """

    # Class-level defaults so a partially constructed manager (tests, tooling) cannot
    # raise in the dispatcher loop; the composed gateway installs both explicitly.
    _global_pause_probe: Callable[[str, str], str | None] | None = None
    _control_acks: OwnerControlAcknowledgements | None = None

    def __init__(
        self,
        config: Config,
        bus: MessageBus,
        session_manager: "SessionManager | None" = None,
        model_router: "ModelRouter | None" = None,
        media_storage: "MediaStorage | None" = None,
        provider_factory: "ProviderFactory | None" = None,
        document_cache: "DocumentCache | None" = None,
        processing_gate: Any | None = None,
        processing_signals: Any | None = None,
        reaction_action: Any | None = None,
        ambient_judge: Any | None = None,
        video_understanding: Any | None = None,
    ):
        self.config = config
        self.bus = bus
        self.session_manager = session_manager
        self.model_router = model_router
        self.media_storage = media_storage
        self.provider_factory = provider_factory
        self.document_cache = document_cache
        self.processing_gate = processing_gate
        self.processing_signals = processing_signals
        self.reaction_action = reaction_action
        self.ambient_judge = ambient_judge
        self.video_understanding = video_understanding
        self.channels: dict[str, BaseChannel] = {}
        self._dispatch_task: asyncio.Task | None = None
        self._reaction_dispatch_task: asyncio.Task | None = None
        # The owner's global response pause is authoritative at the transport itself.
        # Every send, reaction and presence call in this class passes the same check, so
        # direct effect transports and the queued dispatchers cannot diverge.
        self._global_pause_probe = None
        self._control_acks = None

        self._init_channels()

    def set_global_pause_probe(
        self, probe: Callable[[str, str], str | None] | None
    ) -> None:
        """Install the owner global-pause probe (``(channel, chat_id) -> reason|None``)."""
        self._global_pause_probe = probe

    def set_control_acknowledgements(
        self, acknowledgements: OwnerControlAcknowledgements | None
    ) -> None:
        """Install the registry that authenticates owner-control acknowledgements."""
        self._control_acks = acknowledgements

    def _pause_denial(
        self,
        channel: str,
        chat_id: str,
        *,
        content: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> str | None:
        """The reason to refuse this transport call, or ``None`` to allow it.

        The check runs immediately before the channel method and is fail-closed: an
        unreadable pause state refuses. Only an authenticated, single-use owner-control
        acknowledgement may pass a global pause - and claiming it consumes the token.
        """
        probe = self._global_pause_probe
        if probe is None:
            return None
        try:
            reason = probe(channel, chat_id)
        except Exception as exc:  # noqa: BLE001 - unreadable fence state must not send
            logger.error(
                "global pause probe failed channel={} chat={} error_type={}",
                channel,
                chat_id,
                type(exc).__name__,
            )
            return "pause_state_unreadable"
        if not reason:
            return None
        acks = self._control_acks
        if acks is not None and isinstance(metadata, Mapping) and acks.claim(
            metadata.get(CONTROL_ACK_KEY),
            channel=channel,
            chat_id=chat_id,
            content=str(content),
        ):
            return None
        return str(reason)

    @staticmethod
    def _refusal(reason: str) -> Exception:
        from yeoman_gateway.processing.models import GlobalPauseRefused

        return GlobalPauseRefused(f"owner global response pause active ({reason})")

    def _denied(self, kind: str, channel: str, chat_id: str, reason: str) -> None:
        logger.warning(
            "refusing {} during owner global pause channel={} chat={} reason={}",
            kind,
            safe_log_token(channel, max_length=40),
            private_log_identifier(chat_id),
            reason,
        )

    def _init_channels(self) -> None:
        """Initialize channels based on config."""
        self.raw_archive = build_raw_archive(self.config)

        # Telegram channel
        if self.config.channels.telegram.enabled:
            try:
                from yeoman_gateway.channels.telegram import TelegramChannel

                self.channels["telegram"] = TelegramChannel(
                    self.config.channels.telegram,
                    self.bus,
                    groq_api_key=self.config.providers.groq.api_key,
                    session_manager=self.session_manager,
                )
                self.channels["telegram"].set_raw_archive(self.raw_archive)
                self.channels["telegram"].set_video_understanding(self.video_understanding)
                logger.info("Telegram channel enabled")
            except ImportError as e:
                logger.warning(f"Telegram channel not available: {e}")

        # WhatsApp channel
        if self.config.channels.whatsapp.enabled:
            try:
                from yeoman_gateway.channels.whatsapp import WhatsAppChannel

                openai_compat = resolve_openai_compatible_credentials(self.config)
                self.channels["whatsapp"] = WhatsAppChannel(
                    self.config.channels.whatsapp,
                    self.bus,
                    model_router=self.model_router,
                    media_storage=self.media_storage,
                    provider_factory=self.provider_factory,
                    document_cache=self.document_cache,
                    groq_api_key=self.config.providers.groq.api_key or None,
                    openai_api_key=openai_compat.api_key if openai_compat else None,
                    openai_api_base=openai_compat.api_base if openai_compat else None,
                    openai_extra_headers=openai_compat.extra_headers if openai_compat else None,
                )
                self.channels["whatsapp"].set_raw_archive(self.raw_archive)
                self.channels["whatsapp"].set_video_understanding(self.video_understanding)
                if self.processing_gate is not None:
                    setter = getattr(self.channels["whatsapp"], "set_processing_gate", None)
                    if setter is not None:
                        setter(self.processing_gate)
                if self.processing_signals is not None:
                    signal_setter = getattr(
                        self.channels["whatsapp"], "set_processing_signals", None
                    )
                    if signal_setter is not None:
                        signal_setter(self.processing_signals)
                if self.reaction_action is not None:
                    reaction_setter = getattr(
                        self.channels["whatsapp"], "set_reaction_action", None
                    )
                    if reaction_setter is not None:
                        reaction_setter(self.reaction_action)
                if self.ambient_judge is not None:
                    judge_setter = getattr(self.channels["whatsapp"], "set_ambient_judge", None)
                    if judge_setter is not None:
                        judge_setter(self.ambient_judge)
                logger.info("WhatsApp channel enabled")
            except ImportError as e:
                logger.warning(f"WhatsApp channel not available: {e}")

        # Discord channel
        if self.config.channels.discord.enabled:
            try:
                from yeoman_gateway.channels.discord import DiscordChannel

                self.channels["discord"] = DiscordChannel(self.config.channels.discord, self.bus)
                logger.info("Discord channel enabled")
            except ImportError as e:
                logger.warning(f"Discord channel not available: {e}")

        # Feishu channel
        if self.config.channels.feishu.enabled:
            try:
                from yeoman_gateway.channels.feishu import FeishuChannel

                self.channels["feishu"] = FeishuChannel(self.config.channels.feishu, self.bus)
                logger.info("Feishu channel enabled")
            except ImportError as e:
                logger.warning(f"Feishu channel not available: {e}")

    async def _start_channel(self, name: str, channel: BaseChannel) -> None:
        """Start a channel and log any exceptions."""
        try:
            await channel.start()
        except Exception as e:
            logger.error(f"Failed to start channel {name} error_type={type(e).__name__}: {e}")

    async def start_all(self) -> None:
        """Start all channels and the outbound dispatcher."""
        if not self.channels:
            logger.warning("No channels enabled")
            return

        # Start outbound and reaction dispatchers
        self._dispatch_task = asyncio.create_task(self._dispatch_outbound())
        self._reaction_dispatch_task = asyncio.create_task(self._dispatch_reactions())

        # Start channels
        tasks = []
        for name, channel in self.channels.items():
            logger.info(f"Starting {name} channel...")
            tasks.append(asyncio.create_task(self._start_channel(name, channel)))

        # Wait for all to complete (they should run forever)
        await asyncio.gather(*tasks, return_exceptions=True)

    def pause_intake(self) -> None:
        """Ask every channel that supports it to stop taking new inbound messages."""
        for name, channel in self.channels.items():
            pause = getattr(channel, "pause_intake", None)
            if not callable(pause):
                continue
            try:
                pause()
            except Exception as e:  # noqa: BLE001 - a stop must go on
                logger.warning("channel_pause_intake_failed channel={} error_type={}", name, type(e).__name__)

    async def stop_all(self) -> None:
        """Stop all channels and the dispatcher."""
        logger.info("Stopping all channels...")

        # Stop dispatchers
        if self._dispatch_task:
            self._dispatch_task.cancel()
            try:
                await self._dispatch_task
            except asyncio.CancelledError:
                pass
        if self._reaction_dispatch_task:
            self._reaction_dispatch_task.cancel()
            try:
                await self._reaction_dispatch_task
            except asyncio.CancelledError:
                pass

        # Stop all channels
        for name, channel in self.channels.items():
            try:
                await channel.stop()
                logger.info(f"Stopped {name} channel")
            except Exception as e:
                logger.error(f"Error stopping {name} error_type={type(e).__name__}: {e}")

    async def _dispatch_outbound(self) -> None:
        """Dispatch outbound messages to the appropriate channel."""
        logger.info("Outbound dispatcher started")

        while True:
            try:
                msg = await asyncio.wait_for(self.bus.consume_outbound(), timeout=1.0)

                channel = self.channels.get(msg.channel)
                if channel:
                    denied = self._pause_denial(
                        msg.channel,
                        msg.chat_id,
                        content=str(msg.content or ""),
                        metadata=msg.metadata,
                    )
                    if denied is not None:
                        self._denied("queued outbound", msg.channel, msg.chat_id, denied)
                        continue
                    try:
                        logger.debug(
                            "Outbound dispatch start channel={} chat={} reply_to={} media_count={} content_len={}",
                            msg.channel,
                            msg.chat_id,
                            bool(msg.reply_to),
                            len(msg.media or []),
                            len(msg.content or ""),
                        )
                        reported = await channel.send(msg)
                        if isinstance(reported, dict) and (reported.get("provider_message_id") or reported.get("client_message_id")):
                            from yeoman_gateway.knowledge.world_facts import delivered
                            delivered(msg.metadata)
                        logger.debug(
                            "Outbound dispatch success channel={} chat={}",
                            msg.channel,
                            msg.chat_id,
                        )
                    except Exception as e:
                        logger.error(f"Error sending to {msg.channel}: {e}")
                else:
                    logger.warning(f"Unknown channel: {msg.channel}")

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    async def _dispatch_reactions(self) -> None:
        """Dispatch reaction messages to the appropriate channel."""
        logger.info("Reaction dispatcher started")

        while True:
            try:
                msg = await asyncio.wait_for(self.bus.consume_reaction(), timeout=1.0)

                channel = self.channels.get(msg.channel)
                if channel:
                    denied = self._pause_denial(
                        msg.channel, msg.chat_id, metadata=msg.metadata
                    )
                    if denied is not None:
                        self._denied("queued reaction", msg.channel, msg.chat_id, denied)
                        continue
                    try:
                        logger.debug(
                            "Reaction dispatch channel={} chat={} message_id={} emoji={}",
                            msg.channel,
                            msg.chat_id,
                            msg.message_id,
                            msg.emoji,
                        )
                        await channel.send_reaction(msg)
                        logger.debug(
                            "Reaction dispatch success channel={} chat={}",
                            msg.channel,
                            msg.chat_id,
                        )
                    except Exception as e:
                        logger.error(f"Error sending reaction to {msg.channel}: {e}")
                else:
                    logger.warning(f"Unknown channel for reaction: {msg.channel}")

            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break

    async def set_typing(self, channel_name: str, chat_id: str, enabled: bool) -> None:
        """Best-effort typing indicator dispatch to a specific channel."""
        channel = self.channels.get(channel_name)
        if channel is None:
            return

        method_name = "start_typing" if enabled else "stop_typing"
        method = getattr(channel, method_name, None)
        if not callable(method):
            return

        denied = self._pause_denial(channel_name, chat_id)
        if denied is not None:
            self._denied("typing indicator", channel_name, chat_id, denied)
            return

        try:
            await method(chat_id)
        except Exception as e:
            logger.debug(
                "Failed to toggle typing channel={} chat={} enabled={}: {}",
                channel_name,
                chat_id,
                enabled,
                e,
            )

    async def set_recording(self, channel_name: str, chat_id: str) -> None:
        """Switch presence to recording indicator (microphone icon)."""
        channel = self.channels.get(channel_name)
        if channel is None:
            return
        method = getattr(channel, "start_recording", None)
        if not callable(method):
            return
        denied = self._pause_denial(channel_name, chat_id)
        if denied is not None:
            self._denied("recording indicator", channel_name, chat_id, denied)
            return
        try:
            await method(chat_id)
        except Exception as e:
            logger.debug(
                "Failed to set recording channel={} chat={}: {}",
                channel_name,
                chat_id,
                e,
            )

    async def send_now(self, message: OutboundMessage) -> dict[str, Any] | None:
        """Send one already-authorized message directly through its channel.

        This is the transport adapter for approved effects: the call returns only after
        the channel accepted the message, and raises otherwise. It deliberately bypasses
        the outbound queue, because the effect gateway - not the queue - owns durability
        and retry semantics for these messages.
        """
        channel = self.channels.get(message.channel)
        if channel is None:
            raise RuntimeError(f"channel not available: {message.channel}")
        denied = self._pause_denial(
            message.channel,
            message.chat_id,
            content=str(message.content or ""),
            metadata=message.metadata,
        )
        if denied is not None:
            self._denied("direct send", message.channel, message.chat_id, denied)
            raise self._refusal(denied)
        return await channel.send(message)

    async def send_reaction_now(self, message: ReactionMessage) -> dict[str, Any] | None:
        """Transport adapter for approved reaction effects."""
        channel = self.channels.get(message.channel)
        if channel is None:
            raise RuntimeError(f"channel not available: {message.channel}")
        sender = getattr(channel, "send_reaction", None)
        if sender is None:
            raise RuntimeError(f"channel does not support reactions: {message.channel}")
        denied = self._pause_denial(
            message.channel, message.chat_id, metadata=message.metadata
        )
        if denied is not None:
            self._denied("direct reaction", message.channel, message.chat_id, denied)
            raise self._refusal(denied)
        return await sender(message)

    async def send_poll_now(
        self,
        chat_id: str,
        question: str,
        options: list[str],
        max_selections: int,
        client_message_id: str,
    ) -> str | None:
        """Send one WhatsApp poll directly; the owner's global pause applies as for text."""
        channel = self.channels.get("whatsapp")
        sender = getattr(channel, "send_poll", None) if channel is not None else None
        if sender is None:
            raise RuntimeError("channel does not support polls: whatsapp")
        denied = self._pause_denial("whatsapp", chat_id, content=question)
        if denied is not None:
            self._denied("direct poll", "whatsapp", chat_id, denied)
            raise self._refusal(denied)
        result = await sender(chat_id, question, options, max_selections, client_message_id)
        return str(result) if result else None

    async def lookup_poll_results_now(
        self, chat_id: str, poll_id: str, forget: bool = False
    ) -> dict[str, Any] | None:
        """Vote counts for one WhatsApp poll this account sent; it sends nothing."""
        channel = self.channels.get("whatsapp")
        lookup = getattr(channel, "lookup_poll_results", None) if channel is not None else None
        if lookup is None:
            raise RuntimeError("channel does not support poll results: whatsapp")
        result = await lookup(chat_id, poll_id, forget=forget)
        return result if isinstance(result, dict) else None

    async def lookup_message(
        self, channel: str, chat_id: str, message_id: str
    ) -> dict[str, object]:
        """Resolve one exact provider message through a channel that supports lookup."""
        target = self.channels.get(channel)
        lookup = getattr(target, "lookup_message", None) if target is not None else None
        if not callable(lookup):
            return {"status": "unsupported"}
        result = await lookup(chat_id, message_id)
        return result if isinstance(result, dict) else {"status": "unsupported"}

    def get_channel(self, name: str) -> BaseChannel | None:
        """Get a channel by name."""
        return self.channels.get(name)

    @property
    def enabled_channels(self) -> list[str]:
        """Get list of enabled channel names."""
        return list(self.channels.keys())
