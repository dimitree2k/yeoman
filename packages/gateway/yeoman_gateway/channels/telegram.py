"""Telegram channel implementation using python-telegram-bot."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from typing import TYPE_CHECKING, Any

from loguru import logger
from telegram import BotCommand, BotCommandScopeChat, Update
from telegram.constants import MessageEntityType
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    NetworkError,
    RetryAfter,
    TelegramError,
    TimedOut,
)
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from yeoman_shared.config.schema import TelegramConfig
from yeoman_shared.connect_budget import ConnectBudget
from yeoman_shared.desired_state import DesiredStateStore
from yeoman_shared.raw_archive.writer import (
    RawArchive,
    RawArchiveCapacityError,
    RawEvent,
    append_async,
    append_with_media_async,
)
from yeoman_shared.utils.helpers import get_data_path, get_operational_store_path
from yeoman_shared.utils.topic_chat import split_topic_chat_id, topic_chat_id

from yeoman_gateway.bus.events import OutboundMessage
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels.base import BaseChannel

if TYPE_CHECKING:
    from pathlib import Path

    from yeoman_gateway.session.manager import SessionManager

# Owner intent key for this channel (``yeoman overseer pause telegram``).
TELEGRAM_SERVICE = "yeoman-gateway/telegram"
_HOLD_POLL_S = 30.0


def _markdown_to_telegram_html(text: str) -> str:
    """
    Convert markdown to Telegram-safe HTML.
    """
    if not text:
        return ""

    # 1. Extract and protect code blocks (preserve content from other processing)
    code_blocks: list[str] = []

    def save_code_block(m: re.Match) -> str:
        code_blocks.append(m.group(1))
        return f"\x00CB{len(code_blocks) - 1}\x00"

    text = re.sub(r"```[\w]*\n?([\s\S]*?)```", save_code_block, text)

    # 2. Extract and protect inline code
    inline_codes: list[str] = []

    def save_inline_code(m: re.Match) -> str:
        inline_codes.append(m.group(1))
        return f"\x00IC{len(inline_codes) - 1}\x00"

    text = re.sub(r"`([^`]+)`", save_inline_code, text)

    # 3. Headers # Title -> just the title text
    text = re.sub(r"^#{1,6}\s+(.+)$", r"\1", text, flags=re.MULTILINE)

    # 4. Blockquotes > text -> just the text (before HTML escaping)
    text = re.sub(r"^>\s*(.*)$", r"\1", text, flags=re.MULTILINE)

    # 5. Escape HTML special characters
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    # 6. Links [text](url) - must be before bold/italic to handle nested cases
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', text)

    # 7. Bold **text** or __text__
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text)
    text = re.sub(r"__(.+?)__", r"<b>\1</b>", text)

    # 8. Italic _text_ (avoid matching inside words like some_var_name)
    text = re.sub(r"(?<![a-zA-Z0-9])_([^_]+)_(?![a-zA-Z0-9])", r"<i>\1</i>", text)

    # 9. Strikethrough ~~text~~
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)

    # 10. Bullet lists - item -> • item
    text = re.sub(r"^[-*]\s+", "• ", text, flags=re.MULTILINE)

    # 11. Restore inline code with HTML tags
    for i, code in enumerate(inline_codes):
        # Escape HTML in code content
        escaped = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = text.replace(f"\x00IC{i}\x00", f"<code>{escaped}</code>")

    # 12. Restore code blocks with HTML tags
    for i, code in enumerate(code_blocks):
        # Escape HTML in code content
        escaped = code.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text = text.replace(f"\x00CB{i}\x00", f"<pre><code>{escaped}</code></pre>")

    return text


def raw_event_for_update(update: Any) -> RawEvent:
    """The native Telegram update as one raw archive line (V1 spec §4.0)."""
    message = getattr(update, "effective_message", None)
    if message is None:
        for key in (
            "message",
            "edited_message",
            "channel_post",
            "edited_channel_post",
            "business_message",
            "edited_business_message",
        ):
            message = getattr(update, key, None)
            if message is not None:
                break
    chat = getattr(update, "effective_chat", None) or getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None) if chat is not None else None
    if chat_id is None:
        chat_id = getattr(message, "chat_id", "")
    message_id = getattr(message, "message_id", "") if message is not None else ""
    return RawEvent(
        channel="telegram",
        kind="update",
        direction="in",
        native=update.to_dict(),
        native_id=str(getattr(update, "update_id", "") or ""),
        chat_id=str(chat_id or ""),
        correlation_id=str(message_id or ""),
    )


class TelegramChannel(BaseChannel):
    """
    Telegram channel using long polling.

    Simple and reliable - no webhook/public IP needed.
    """

    name = "telegram"

    # Commands registered with Telegram's command menu
    BOT_COMMANDS = [
        BotCommand("start", "Start the bot"),
        BotCommand("reset", "Reset conversation history"),
        BotCommand("help", "Show available commands"),
    ]

    def __init__(
        self,
        config: TelegramConfig,
        bus: MessageBus,
        groq_api_key: str = "",
        session_manager: SessionManager | None = None,
    ):
        super().__init__(config, bus)
        self.config: TelegramConfig = config
        self.groq_api_key = groq_api_key
        self.session_manager = session_manager
        self._app: Application | None = None
        self._chat_ids: dict[str, int] = {}  # Map sender_id to chat_id for replies
        self._typing_tasks: dict[str, asyncio.Task] = {}  # chat_id -> typing loop task
        self._bot_id: int | None = None
        self._bot_username: str = ""
        self._stopping_due_to_conflict = False
        self._token_rejected = False
        self._budget_stop = False
        self._budget: ConnectBudget | None = None
        self._last_poll_error_at = 0.0
        self._raw_archive: RawArchive | None = None
        self._stopping_due_to_raw_archive_capacity = False
        self._capacity_stop_task: asyncio.Task[None] | None = None

    def set_raw_archive(self, archive: RawArchive | None) -> None:
        """Attach the append-only raw archive (V1 spec §4.0)."""
        self._raw_archive = archive

    async def _archive_native_update(self, update: Update, context: Any) -> bool:
        if self._stopping_due_to_raw_archive_capacity:
            return False
        if context is not None and getattr(context, "_yeoman_raw_archived_update", None) is update:
            return True
        try:
            await append_async(self._raw_archive, raw_event_for_update(update))
        except RawArchiveCapacityError:
            self._stop_for_raw_archive_capacity()
            return False
        if context is not None:
            context._yeoman_raw_archived_update = update
        return True

    async def _on_update(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Archive every polled update before filters or command handlers run."""
        await self._archive_native_update(update, context)
        message = getattr(update, "message", None)
        if message is not None and getattr(message, "forum_topic_created", None) is not None:
            # In threaded mode Telegram can deliver a new topic as this service message
            # alone, without the text that started it (live 2026-11-10). Nothing can be
            # answered, but it must not vanish silently.
            logger.info(
                "telegram_topic_created chat={} thread={} has_text={}",
                message.chat_id,
                getattr(message, "message_thread_id", None),
                bool(getattr(message, "text", None) or getattr(message, "caption", None)),
            )

    @staticmethod
    def _conversation_chat_id(message: Any) -> str:
        """Each topic is its own conversation: ``<chat>:<topic>`` (plain chat otherwise)."""
        thread = getattr(message, "message_thread_id", None)
        topic = thread if getattr(message, "is_topic_message", False) else None
        return topic_chat_id(getattr(message, "chat_id", ""), topic)

    @staticmethod
    def _address(chat_id: str) -> tuple[int, dict[str, int]]:
        """Telegram chat and topic kwargs for a (possibly topic-scoped) chat id."""
        base, topic = split_topic_chat_id(str(chat_id))
        return int(base), ({"message_thread_id": topic} if topic is not None else {})

    def _stop_for_raw_archive_capacity(self) -> None:
        if self._stopping_due_to_raw_archive_capacity:
            return
        self._stopping_due_to_raw_archive_capacity = True
        self._running = False
        logger.error(
            "Telegram raw archive capacity reached; stopping until storage is repaired "
            "and Telegram is explicitly restarted"
        )
        self._capacity_stop_task = asyncio.create_task(self.stop())

    async def start(self) -> None:
        """Start the Telegram bot with long polling."""
        if not self.config.token:
            logger.error("Telegram bot token not configured")
            return

        if self._capacity_stop_task is not None:
            await self._capacity_stop_task
            self._capacity_stop_task = None
            self._stopping_due_to_raw_archive_capacity = False

        self._running = True
        held_logged = False
        while self._running:
            self._token_rejected = False
            if DesiredStateStore().is_held(TELEGRAM_SERVICE):
                if not held_logged:
                    record = DesiredStateStore().get(TELEGRAM_SERVICE)
                    logger.info(
                        f"Telegram channel paused ({record.reason or record.desired}); not polling"
                    )
                    held_logged = True
                await asyncio.sleep(_HOLD_POLL_S)
                continue
            held_logged = False
            budget = self._connect_budget()
            decision = budget.decide()
            if decision.action == "wait":
                if not self._budget_stop:
                    logger.warning(
                        "Telegram reconnect budget {} ({} today); next try in {:.0f} min",
                        decision.why,
                        budget.attempts_within(86_400),
                        decision.wait_s / 60,
                    )
                    self._budget_stop = True
                await asyncio.sleep(min(decision.wait_s, _HOLD_POLL_S))
                continue
            if decision.probe or self._budget_stop:
                budget.record_attempt(probe=decision.probe)
            self._budget_stop = False
            try:
                await self._poll_until_held()
            except (InvalidToken, Forbidden) as exc:
                await self._shutdown_app()
                self._hold_needs_human(exc)
            except NetworkError as exc:
                # BadRequest subclasses NetworkError but is a rejected request, not a blip.
                if isinstance(exc, BadRequest):
                    raise
                await self._shutdown_app()
                if not self._running:
                    return
                # A blip while connecting must not end the channel: spend budget and retry.
                self._count_network_error()
                logger.warning(
                    "Telegram start failed with a network error {}: {}; retrying",
                    exc.__class__.__name__,
                    exc,
                )
                await asyncio.sleep(_HOLD_POLL_S)

    async def _poll_until_held(self) -> None:
        """Run one polling session; returns when stopped or when the owner pauses Telegram."""
        # Build the application
        builder = Application.builder().token(self.config.token)
        if self.config.proxy:
            builder = builder.proxy(self.config.proxy).get_updates_proxy(self.config.proxy)
        self._app = builder.build()

        # Capture every update before command/filter dispatch; handlers share this context.
        self._app.add_handler(TypeHandler(Update, self._on_update), group=-1)

        # Add command handlers
        self._app.add_handler(CommandHandler("start", self._on_start))
        self._app.add_handler(CommandHandler("reset", self._on_reset))
        self._app.add_handler(CommandHandler("help", self._on_help))
        self._app.add_handler(CommandHandler(
            ["restore", "deploy", "restore_yes", "deploy_yes", "deploy_status"],
            self._on_deploy_command,
        ))

        # Add message handler for text, photos, voice, documents
        self._app.add_handler(
            MessageHandler(
                (
                    filters.TEXT
                    | filters.PHOTO
                    | filters.VOICE
                    | filters.AUDIO
                    | filters.Document.ALL
                )
                & ~filters.COMMAND,
                self._on_message,
            )
        )

        logger.info("Starting Telegram bot (polling mode)...")

        # Initialize and start polling
        await self._app.initialize()
        await self._app.start()

        # Get bot info and register command menu
        bot_info = await self._app.bot.get_me()
        logger.info(f"Telegram bot @{bot_info.username} connected")
        self._bot_id = bot_info.id
        self._bot_username = (bot_info.username or "").lower()

        try:
            await self._app.bot.set_my_commands(self.BOT_COMMANDS)
            logger.debug("Telegram bot commands registered")
        except Exception as e:
            logger.warning(f"Failed to register bot commands: {e}")
        await self._register_owner_menu()

        # Start polling (this runs until stopped)
        await self._app.updater.start_polling(
            allowed_updates=["message"],
            drop_pending_updates=True,  # Ignore old messages on startup
            bootstrap_retries=3,
            error_callback=self._on_polling_error,
        )

        # Keep running until stopped, paused, or out of reconnect budget
        ticks = 0
        self._last_poll_error_at = time.time()
        while self._running:
            await asyncio.sleep(1)
            ticks += 1
            if self._budget_stop:
                logger.warning(
                    "Telegram network errors used the reconnect budget; stopping polling"
                )
                await self._shutdown_app()
                return
            budget = self._connect_budget()
            quiet_s = time.time() - self._last_poll_error_at
            if quiet_s >= budget.healthy_after_s and (
                budget.exhausted or budget.attempts_within(86_400)
            ):
                budget.reset()  # quiet for healthy_after_s: the network is fine again
            if self._token_rejected or (
                ticks % int(_HOLD_POLL_S) == 0 and DesiredStateStore().is_held(TELEGRAM_SERVICE)
            ):
                logger.info("Telegram channel paused by owner; stopping polling")
                await self._shutdown_app()
                return

    async def stop(self) -> None:
        """Stop the Telegram bot."""
        self._running = False

        # Cancel all typing indicators
        for chat_id in list(self._typing_tasks):
            self._stop_typing(chat_id)

        await self._shutdown_app()

    async def _shutdown_app(self) -> None:
        if self._app:
            logger.info("Stopping Telegram bot...")
            app, self._app = self._app, None
            # A session that failed while starting may never have begun polling.
            if app.updater is not None and app.updater.running:
                await app.updater.stop()
            if app.running:
                await app.stop()
            await app.shutdown()

    async def send(self, msg: OutboundMessage) -> None:
        """Send a message through Telegram."""
        if self._stopping_due_to_raw_archive_capacity:
            raise RawArchiveCapacityError("Telegram raw archive capacity reached")
        if not self._app:
            logger.warning("Telegram bot not running")
            return

        # Stop typing indicator for this chat
        self._stop_typing(msg.chat_id)
        correlation_id = uuid.uuid4().hex
        request_native = {"chat_id": msg.chat_id, "content": msg.content, "media": list(msg.media)}
        try:
            await append_async(
                self._raw_archive,
                RawEvent(
                    channel="telegram",
                    kind="outbound_request",
                    direction="out",
                    native=request_native,
                    chat_id=str(msg.chat_id),
                    correlation_id=correlation_id,
                ),
            )
        except RawArchiveCapacityError:
            self._stop_for_raw_archive_capacity()
            raise

        try:
            # chat_id should be the Telegram chat ID (integer)
            chat_id, topic = self._address(msg.chat_id)
            # Convert markdown to Telegram HTML
            html_content = _markdown_to_telegram_html(msg.content)
            sent = await self._app.bot.send_message(
                chat_id=chat_id, text=html_content, parse_mode="HTML", **topic
            )
        except ValueError:
            logger.error(f"Invalid chat_id: {msg.chat_id}")
            return
        except Exception as e:
            # A network failure is not a markup problem: retry once with the same
            # formatting. BadRequest subclasses NetworkError but means rejected markup.
            network = isinstance(e, NetworkError) and not isinstance(e, BadRequest)
            if network:
                logger.warning(f"Telegram send network error, retrying once: {e}")
            else:
                logger.warning(f"HTML parse failed, falling back to plain text: {e}")
            try:
                chat_id, topic = self._address(msg.chat_id)
                if network:
                    sent = await self._app.bot.send_message(
                        chat_id=chat_id, text=html_content, parse_mode="HTML", **topic
                    )
                else:
                    sent = await self._app.bot.send_message(
                        chat_id=chat_id, text=msg.content, **topic
                    )
            except Exception as e2:
                logger.error(f"Error sending Telegram message: {e2}")
                return

        try:
            await append_async(
                self._raw_archive,
                RawEvent(
                    channel="telegram",
                    kind="outbound_result",
                    direction="out",
                    native={"message_id": getattr(sent, "message_id", None)},
                    native_id=str(getattr(sent, "message_id", "") or ""),
                    chat_id=str(msg.chat_id),
                    correlation_id=correlation_id,
                ),
            )
        except RawArchiveCapacityError:
            logger.error(
                "Telegram send succeeded but its raw archive result could not be retained; "
                "preserving the send result"
            )
            self._stop_for_raw_archive_capacity()

    async def _on_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /start command."""
        if not update.message or not update.effective_user:
            return
        if not await self._archive_native_update(update, context):
            return

        user = update.effective_user
        await self._reply_text(
            update,
            f"👋 Hi {user.first_name}! I'm yeoman.\n\n"
            "Send me a message and I'll respond!\n"
            "Type /help to see available commands.",
        )

    async def _on_reset(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /reset command — clear conversation history."""
        if not update.message or not update.effective_user:
            return
        if not await self._archive_native_update(update, context):
            return

        chat_id = self._conversation_chat_id(update.message)
        session_key = f"{self.name}:{chat_id}"

        if self.session_manager is None:
            logger.warning("/reset called but session_manager is not available")
            await self._reply_text(update, "⚠️ Session management is not available.")
            return

        session = self.session_manager.get_or_create(session_key)
        msg_count = len(session.messages)
        session.clear()
        self.session_manager.save(session)

        logger.info(f"Session reset for {session_key} (cleared {msg_count} messages)")
        await self._reply_text(update, "🔄 Conversation history cleared. Let's start fresh!")

    async def _register_owner_menu(self) -> None:
        """Deploy commands appear in the menu of the owner's private chat only."""
        from yeoman_shared import deploy_control

        if self._app is None:
            return
        owners = await asyncio.to_thread(deploy_control.telegram_owner_ids)
        commands = list(self.BOT_COMMANDS) + [
            BotCommand(name, description) for name, description in deploy_control.OWNER_MENU
        ]
        for owner in sorted(owners):
            try:
                await self._app.bot.set_my_commands(
                    commands, scope=BotCommandScopeChat(chat_id=int(owner))
                )
            except Exception as exc:  # noqa: BLE001 - the menu is a convenience
                logger.warning("telegram_owner_menu_failed error={}", type(exc).__name__)

    async def _on_deploy_command(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Owner ``/restore``, ``/deploy`` and ``/deploy status`` (private chat only).

        Runs outside the message pipeline so it works while WhatsApp, History or the
        model providers are broken. Anyone else gets no reply at all.
        """
        from yeoman_shared import deploy_control

        message = update.message
        user = update.effective_user
        if message is None or user is None:
            return
        if not await self._archive_native_update(update, context):
            return
        owners = await asyncio.to_thread(deploy_control.telegram_owner_ids)
        if not deploy_control.is_owner_private_chat(user.id, message.chat.type, owners):
            logger.warning("telegram_deploy_command_refused user={}", user.id)
            return
        mode = deploy_control.parse_owner_command(message.text)
        if mode is None:
            await self._reply_text(update, "Usage: /restore, /deploy or /deploy_status")
            return
        logger.info("telegram_deploy_command mode={}", mode)
        reply = await asyncio.to_thread(deploy_control.handle_owner_command, mode)
        await self._reply_text(update, reply)

    async def _on_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle /help command — show available commands."""
        if not update.message:
            return
        if not await self._archive_native_update(update, context):
            return

        help_text = (
            "🐈 <b>yeoman commands</b>\n\n"
            "/start — Start the bot\n"
            "/reset — Reset conversation history\n"
            "/help — Show this help message\n\n"
            "Just send me a text message to chat!"
        )
        await self._reply_text(update, help_text, parse_mode="HTML")

    async def _reply_text(
        self, update: Update, text: str, *, parse_mode: str | None = None
    ) -> None:
        message = update.message
        if self._stopping_due_to_raw_archive_capacity or message is None:
            return
        correlation_id = uuid.uuid4().hex
        request_native = {
            "method": "reply_text",
            "chat_id": message.chat_id,
            "reply_to_message_id": message.message_id,
            "text": text,
        }
        if parse_mode is not None:
            request_native["parse_mode"] = parse_mode
        try:
            await append_async(
                self._raw_archive,
                RawEvent(
                    channel="telegram",
                    kind="outbound_request",
                    direction="out",
                    native=request_native,
                    chat_id=str(message.chat_id),
                    correlation_id=correlation_id,
                ),
            )
        except RawArchiveCapacityError:
            self._stop_for_raw_archive_capacity()
            return

        if parse_mode is None:
            sent = await message.reply_text(text)
        else:
            sent = await message.reply_text(text, parse_mode=parse_mode)
        try:
            await append_async(
                self._raw_archive,
                RawEvent(
                    channel="telegram",
                    kind="outbound_result",
                    direction="out",
                    native={"message_id": getattr(sent, "message_id", None)},
                    native_id=str(getattr(sent, "message_id", "") or ""),
                    chat_id=str(message.chat_id),
                    correlation_id=correlation_id,
                ),
            )
        except RawArchiveCapacityError:
            logger.error(
                "Telegram command reply succeeded but its raw archive result could not be retained; "
                "preserving the reply result"
            )
            self._stop_for_raw_archive_capacity()

    async def _on_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Handle incoming messages (text, photos, voice, documents)."""
        if not update.message or not update.effective_user:
            return
        if not await self._archive_native_update(update, context):
            return

        message = update.message
        user = update.effective_user
        chat_id = message.chat_id

        # Use stable numeric ID, but keep username for allowlist compatibility
        sender_id = str(user.id)
        if user.username:
            sender_id = f"{sender_id}|{user.username}"

        # Store chat_id for replies
        self._chat_ids[sender_id] = chat_id

        # Build content from text and/or media
        content_parts = []
        media_paths = []

        # Text content
        if message.text:
            content_parts.append(message.text)
        if message.caption:
            content_parts.append(message.caption)

        # Handle media files
        media_file: object | None = None
        media_type = None

        if message.photo:
            media_file = message.photo[-1]  # Largest photo
            media_type = "image"
        elif message.voice:
            media_file = message.voice
            media_type = "voice"
        elif message.audio:
            media_file = message.audio
            media_type = "audio"
        elif message.video:
            media_file = message.video
            media_type = "video"
        elif message.video_note:
            media_file = message.video_note
            media_type = "video"
        elif message.animation:
            media_file = message.animation
            media_type = "video"
        elif message.document:
            media_file = message.document
            media_type = "file"

        # Download media if present
        if media_file and self._app:
            try:
                file = await self._app.bot.get_file(media_file.file_id)
                ext = self._get_extension(media_type, getattr(media_file, "mime_type", None))

                # Save to workspace/media/

                media_dir = get_data_path() / "media"
                media_dir.mkdir(parents=True, exist_ok=True)

                file_path = media_dir / f"{media_file.file_id[:16]}{ext}"
                await file.download_to_drive(str(file_path))

                media_paths.append(str(file_path))
                try:
                    await append_with_media_async(
                        self._raw_archive,
                        RawEvent(
                            channel="telegram",
                            kind="media",
                            direction="in",
                            native={
                                "update_id": getattr(update, "update_id", ""),
                                "file_id": media_file.file_id,
                            },
                            native_id=str(getattr(update, "update_id", "") or ""),
                            chat_id=str(chat_id),
                            correlation_id=str(getattr(message, "message_id", "") or ""),
                        ),
                        file_path,
                        kind={
                            "image": "image",
                            "voice": "audio",
                            "audio": "audio",
                            "video": "video",
                        }.get(str(media_type), "document"),
                    )
                except RawArchiveCapacityError:
                    self._stop_for_raw_archive_capacity()
                    return

                # Handle voice transcription
                if media_type == "voice" or media_type == "audio":
                    from yeoman_gateway.providers.transcription import GroqTranscriptionProvider

                    transcriber = GroqTranscriptionProvider(api_key=self.groq_api_key)
                    transcription = await transcriber.transcribe(file_path)
                    if transcription:
                        logger.info(f"Transcribed {media_type}: {transcription[:50]}...")
                        content_parts.append(f"[transcription: {transcription}]")
                    else:
                        content_parts.append(f"[{media_type}: {file_path}]")
                elif media_type == "video" and self._video_understanding is not None:
                    content_parts.extend(
                        await self._understand_video(file_path, caption=message.caption)
                    )
                else:
                    content_parts.append(f"[{media_type}: {file_path}]")

                logger.debug(f"Downloaded {media_type} to {file_path}")
            except Exception as e:
                logger.error(f"Failed to download media: {e}")
                content_parts.append(f"[{media_type}: download failed]")

        content = "\n".join(content_parts) if content_parts else "[empty message]"

        logger.debug(f"Telegram message from {sender_id}: {content[:50]}...")

        str_chat_id = self._conversation_chat_id(message)
        mention_meta = self._mention_metadata(message)

        # Stop processing if another handler reached the raw archive capacity limit.
        if self._stopping_due_to_raw_archive_capacity:
            return

        # Start typing indicator before processing
        self._start_typing(str_chat_id)

        # Forward to the message bus
        await self._handle_message(
            sender_id=sender_id,
            chat_id=str_chat_id,
            content=content,
            media=media_paths,
            metadata={
                "message_id": message.message_id,
                "user_id": user.id,
                "username": user.username,
                "first_name": user.first_name,
                "is_group": message.chat.type != "private",
                "mentioned_bot": mention_meta["mentioned_bot"],
                "reply_to_bot": mention_meta["reply_to_bot"],
                "reply_to_message_id": mention_meta["reply_to_message_id"],
                "reply_to_participant": mention_meta["reply_to_participant"],
                "reply_to_text": mention_meta["reply_to_text"],
            },
        )

    def _mention_metadata(self, message) -> dict[str, object]:
        """Extract mention/reply-to-bot metadata for policy decisions."""
        text = message.text or message.caption or ""
        entities = list(message.entities or []) + list(message.caption_entities or [])

        mentioned_bot = False
        if self._bot_username:
            for ent in entities:
                if ent.type == MessageEntityType.MENTION:
                    mention = text[ent.offset : ent.offset + ent.length].lstrip("@").lower()
                    if mention == self._bot_username:
                        mentioned_bot = True
                        break
                if ent.type == MessageEntityType.TEXT_MENTION and ent.user and self._bot_id:
                    if ent.user.id == self._bot_id:
                        mentioned_bot = True
                        break

        reply_to_bot = False
        reply_to_message_id = None
        reply_to_participant = None
        reply_to_text = None
        reply_message = getattr(message, "reply_to_message", None)
        if reply_message:
            raw_message_id = getattr(reply_message, "message_id", None)
            reply_to_message_id = str(raw_message_id) if raw_message_id is not None else None
            reply_to_text = getattr(reply_message, "text", None) or getattr(
                reply_message, "caption", None
            )

        reply_user = getattr(reply_message, "from_user", None)
        if reply_user:
            reply_to_participant = str(reply_user.id)
            if self._bot_id is not None:
                reply_to_bot = reply_user.id == self._bot_id
            else:
                reply_to_bot = bool(reply_user.is_bot)

        return {
            "mentioned_bot": mentioned_bot,
            "reply_to_bot": reply_to_bot,
            "reply_to_message_id": reply_to_message_id,
            "reply_to_participant": reply_to_participant,
            "reply_to_text": reply_to_text,
        }

    def _start_typing(self, chat_id: str) -> None:
        """Start sending 'typing...' indicator for a chat."""
        # Cancel any existing typing task for this chat
        self._stop_typing(chat_id)
        self._typing_tasks[chat_id] = asyncio.create_task(self._typing_loop(chat_id))

    def _stop_typing(self, chat_id: str) -> None:
        """Stop the typing indicator for a chat."""
        task = self._typing_tasks.pop(chat_id, None)
        if task and not task.done():
            task.cancel()

    async def _typing_loop(self, chat_id: str) -> None:
        """Repeatedly send 'typing' action until cancelled."""
        try:
            while self._app:
                target, topic = self._address(chat_id)
                await self._app.bot.send_chat_action(chat_id=target, action="typing", **topic)
                await asyncio.sleep(4)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Typing indicator stopped for {chat_id}: {e}")

    async def _understand_video(self, file_path: "Path", caption: str | None = None) -> list[str]:
        """Description + transcript lines for a received clip, via the shared service."""
        try:
            insight = await self._video_understanding.understand_file(
                file_path, channel=self.name, caption=caption or None
            )
        except Exception as e:  # noqa: BLE001 - an unseen video must not drop the message
            logger.warning("Telegram video understanding failed {}", type(e).__name__)
            insight = None
        lines = insight.enrichment_lines() if insight is not None else []
        return lines or [f"[video: {file_path}]"]

    def _get_extension(self, media_type: str, mime_type: str | None) -> str:
        """Get file extension based on media type."""
        if mime_type:
            ext_map = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/gif": ".gif",
                "audio/ogg": ".ogg",
                "audio/mpeg": ".mp3",
                "audio/mp4": ".m4a",
                "video/mp4": ".mp4",
                "video/quicktime": ".mov",
                "video/webm": ".webm",
            }
            if mime_type in ext_map:
                return ext_map[mime_type]

        type_map = {"image": ".jpg", "voice": ".ogg", "audio": ".mp3", "video": ".mp4", "file": ""}
        return type_map.get(media_type, "")

    def _on_polling_error(self, error: TelegramError) -> None:
        """Handle polling loop errors without noisy stack traces."""
        if isinstance(error, Conflict):
            self._schedule_conflict_shutdown(error)
            return
        if isinstance(error, (InvalidToken, Forbidden)):
            self._hold_needs_human(error)
            return
        if isinstance(error, RetryAfter):
            logger.warning(f"Telegram rate limited; retrying after {error.retry_after}s")
            return
        if isinstance(error, (TimedOut, NetworkError)):
            self._count_network_error()
            logger.warning(
                "Telegram polling transient network error {}: {}",
                error.__class__.__name__,
                error,
            )
            return
        logger.error("Telegram polling error {}: {}", error.__class__.__name__, error)

    def _connect_budget(self) -> ConnectBudget:
        if self._budget is None:
            self._budget = ConnectBudget(get_operational_store_path("telegram_connect_budget"))
        return self._budget

    def _count_network_error(self) -> None:
        """Each failed getUpdates retry spends budget; out of budget stops polling."""
        self._last_poll_error_at = time.time()
        budget = self._connect_budget()
        budget.record_attempt()
        if budget.decide().action == "wait":
            self._budget_stop = True

    def _hold_needs_human(self, error: TelegramError) -> None:
        """A revoked or invalid token cannot be fixed by retrying: pause until the owner acts."""
        self._token_rejected = True  # stops the polling session on its next one-second tick
        if DesiredStateStore().is_held(TELEGRAM_SERVICE):
            return
        reason = f"needs_human: telegram {error.__class__.__name__}"
        DesiredStateStore().set(TELEGRAM_SERVICE, "paused", reason=reason, set_by="gateway")
        logger.error(
            "Telegram rejected the bot token ({}); polling paused. Fix the token, then run "
            "`yeoman overseer resume telegram`.",
            error,
        )

    def _schedule_conflict_shutdown(self, error: TelegramError) -> None:
        """Stop polling once when Telegram reports a duplicate getUpdates consumer."""
        if self._stopping_due_to_conflict:
            return

        self._stopping_due_to_conflict = True
        self._running = False
        logger.error(
            "Telegram polling conflict detected (another bot instance is already running getUpdates): {}. "
            "Stopping this Telegram channel instance.",
            error,
        )

        # Trigger async shutdown from sync callback context.
        try:
            asyncio.create_task(self.stop())
        except RuntimeError:
            logger.error(
                "Unable to schedule Telegram shutdown after conflict; no running event loop. "
                "Stop the duplicate bot process and restart yeoman."
            )
