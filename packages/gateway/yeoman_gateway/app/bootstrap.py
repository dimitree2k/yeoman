"""Application bootstrap and runtime wiring for the vNext orchestrator."""

from __future__ import annotations

import asyncio
import inspect
import os
import random
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, assert_never, cast
from uuid import uuid4 as _uuid4

from loguru import logger
from yeoman_shared.telemetry import InMemoryTelemetry, tracing

from yeoman_gateway.a2a.registry import A2AWorkerRegistry
from yeoman_gateway.adapters.policy_engine import EnginePolicyAdapter
from yeoman_gateway.adapters.responder_llm import LLMResponder
from yeoman_gateway.adapters.typing_channel_manager import ChannelManagerTypingAdapter
from yeoman_gateway.agent.tools.file_access import build_file_access_resolver
from yeoman_gateway.bus.events import InboundMessage, OutboundMessage, ReactionMessage
from yeoman_gateway.bus.queue import MessageBus
from yeoman_gateway.channels.manager import ChannelManager
from yeoman_gateway.core.control_ack import OwnerControlAcknowledgements
from yeoman_gateway.core.intents import (
    OrchestratorIntent,
    PersistSessionIntent,
    RecordMetricIntent,
    SendOutboundIntent,
    SendReactionIntent,
    SetTypingIntent,
)
from yeoman_gateway.core.models import InboundEvent, OutboundEvent
from yeoman_gateway.core.orchestrator import Orchestrator
from yeoman_gateway.cron.service import CronJobDeferredError, CronJobSkippedError, CronService
from yeoman_gateway.cron.types import CronJob
from yeoman_gateway.cron.voice import evaluate_voice_quiet_gate
from yeoman_gateway.heartbeat.service import HeartbeatService
from yeoman_gateway.knowledge._capture import ObservedSourceRegistrar
from yeoman_gateway.knowledge._source_catchup import ObservedSourceCatchup
from yeoman_gateway.media.asr import ASRTranscriber
from yeoman_gateway.media.document_cache import DocumentCache
from yeoman_gateway.media.document_processing import DocumentProcessor
from yeoman_gateway.media.lazy_resolver import LazyMediaResolver
from yeoman_gateway.media.router import ModelRouter
from yeoman_gateway.media.storage import MediaStorage
from yeoman_gateway.media.tts import TTSSynthesizer
from yeoman_gateway.media.vision import VisionDescriber
from yeoman_gateway.people.resolver import PeopleResolver
from yeoman_gateway.people.schema import people_db_path
from yeoman_gateway.people.service import PeopleSyncService
from yeoman_gateway.pipeline.responder import requested_report_length
from yeoman_gateway.policy.capabilities import policy_known_tools
from yeoman_gateway.policy.persona import load_persona_text
from yeoman_gateway.processing.dispatch import (
    SERVICE_PRINCIPALS,
    ForwardDispatchError,
    ServiceEffectProducer,
    disable_non_migrated_tools,
)
from yeoman_gateway.processing.invalidation import SignalInvalidator
from yeoman_gateway.processing.models import MediaPayload, canonical_hash
from yeoman_gateway.processing.signals import SignalJournalSink
from yeoman_gateway.providers.factory import ProviderFactory
from yeoman_gateway.providers.openai_compatible import resolve_openai_compatible_credentials
from yeoman_gateway.security import NoopSecurity, SecurityEngine
from yeoman_gateway.security.rules import redact_secrets
from yeoman_gateway.session.manager import SessionManager
from yeoman_gateway.storage.private_handoff import PrivateHandoffStore

if TYPE_CHECKING:
    from pathlib import Path

    from yeoman_shared.config.schema import Config, ExecToolConfig

    from yeoman_gateway.history.live import HistoryProjector
    from yeoman_gateway.ipc.gateway_socket import GatewaySocket
    from yeoman_gateway.media.memes.service import MemeService
    from yeoman_gateway.media.video_understanding import VideoUnderstanding
    from yeoman_gateway.policy.engine import PolicyEngine
    from yeoman_gateway.processing.dispatch import IntentEffectRouter
    from yeoman_gateway.processing.store import ProcessingStore
    from yeoman_gateway.providers.base import LLMProvider
    from yeoman_gateway.short_reply.reactor import ShortReplyReactor


#: Character boundary for the cheap continuation-candidate heuristic (spec section 7.1).
#: It is an internal cost heuristic deciding which *quota* an opportunity may use - it
#: never decides whether a reply is allowed.
CONTINUATION_CANDIDATE_MAX_CHARS = 120
#: How long a stop waits for running replies. The rest of the shutdown takes about
#: 25 s on the Pi, and ``yeoman gateway stop`` kills after 60 s (systemd after 90 s).
STOP_DRAIN_SECONDS = 30.0


def _normalize_timestamp(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC)


def policy_validation_tools(responder_tools: set[str]) -> set[str]:
    """Include service-only policy capabilities in startup validation."""
    return policy_known_tools(responder_tools)


def _resolve_security_tool_settings(config: "Config") -> tuple[bool, "ExecToolConfig"]:
    """Apply strict-profile hardening overrides for tool runtime settings."""
    restrict_to_workspace = bool(config.tools.restrict_to_workspace)
    exec_config = config.tools.exec.model_copy(deep=True)
    if config.security.strict_profile:
        restrict_to_workspace = True
        exec_config.isolation.enabled = True
        exec_config.isolation.fail_closed = True
        exec_config.allow_host_execution = False
    return restrict_to_workspace, exec_config


def build_a2a_voice_artifact_store(
    *,
    root: Path | None,
    managed_outgoing_root: Path,
    tts: TTSSynthesizer,
    model_router: ModelRouter,
    max_bytes: int,
    ttl_seconds: int,
) -> Any | None:
    """Build the optional voice store only for a usable configured TTS route."""
    if (
        root is None
        or not root.is_absolute()
        or not managed_outgoing_root.expanduser().is_absolute()
        or max_bytes <= 0
        or ttl_seconds <= 0
    ):
        return None
    try:
        from yeoman_gateway.a2a.artifacts import VoiceArtifactStore

        managed = managed_outgoing_root.expanduser().resolve(strict=True)
        candidate = root.expanduser().resolve(strict=False)
        if candidate == managed or not candidate.is_relative_to(managed):
            return None
        profile = model_router.resolve("tts.speak", channel="whatsapp")
        store = VoiceArtifactStore(
            root,
            tts=tts,
            profile=profile,
            max_bytes=max_bytes,
            ttl_seconds=ttl_seconds,
            managed_outgoing_root=managed_outgoing_root,
        )
    except (KeyError, OSError, ValueError):
        return None
    return store if store.available else None


def resolve_a2a_artifact_root(
    root: Path | None, managed_outgoing_root: Path
) -> Path | None:
    """Return a configured A2A subdirectory only when it stays under managed media."""
    if root is None or not root.is_absolute() or not managed_outgoing_root.is_absolute():
        return None
    try:
        managed = managed_outgoing_root.expanduser().resolve(strict=True)
        candidate = root.expanduser().resolve(strict=False)
    except OSError:
        return None
    return candidate if candidate != managed and candidate.is_relative_to(managed) else None


def _inbound_message_to_event(msg: InboundMessage) -> InboundEvent:
    meta = msg.metadata
    # Thread assignment from the fast gate travels with the event so the pipeline can
    # keep the own thread out of the ambient block.
    return InboundEvent(
        channel=msg.channel,
        chat_id=msg.chat_id,
        sender_id=msg.sender_id,
        content=msg.content,
        message_id=str(meta.get("message_id") or "").strip() or None,
        timestamp=_normalize_timestamp(msg.timestamp),
        participant=str(meta.get("participant") or "").strip() or None,
        is_group=bool(meta.get("is_group", False)),
        mentioned_bot=bool(meta.get("mentioned_bot", False)),
        reply_to_bot=bool(meta.get("reply_to_bot", False)),
        reply_to_message_id=str(meta.get("reply_to_message_id") or "").strip() or None,
        reply_to_participant=str(meta.get("reply_to_participant") or "").strip() or None,
        reply_to_text=str(meta.get("reply_to_text") or "").strip() or None,
        media=tuple(msg.media),
        raw_metadata=dict(meta),
    )


class OrchestratorService:
    """Consumes inbound messages and executes typed orchestrator intents."""

    def __init__(
        self,
        *,
        bus: MessageBus,
        orchestrator: Orchestrator,
        typing_adapter: ChannelManagerTypingAdapter,
        telemetry: InMemoryTelemetry,
        effect_router: "IntentEffectRouter | None" = None,
        processing_store: object | None = None,
        control_acknowledgements: "OwnerControlAcknowledgements | None" = None,
        release_participation_chat: Callable[[str, str], None] | None = None,
        max_concurrent_messages: int = 4,
        history_projector: Any = None,
        history_knowledge: Any = None,
    ) -> None:
        self._history_projector = history_projector
        self._history_knowledge = history_knowledge
        self._bus = bus
        self._orchestrator = orchestrator
        self._typing_adapter = typing_adapter
        self._telemetry = telemetry
        self._effect_router = effect_router
        self._processing_store = processing_store
        self._control_acknowledgements = control_acknowledgements
        self._release_participation_chat = release_participation_chat
        self._running = False
        # Review F03: ingest must not wait for a running generation. Generations stay
        # bounded by the actor registry (one by default), so a second message can be
        # admitted and parked in the postbox while the first answer is still in flight.
        self._ingest_slots = asyncio.Semaphore(max(1, int(max_concurrent_messages)))
        self._tasks: set[asyncio.Task[None]] = set()

    async def run(self) -> None:
        self._running = True
        while self._running:
            try:
                msg = await asyncio.wait_for(self._bus.consume_inbound(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

            event = _inbound_message_to_event(msg)
            task = asyncio.create_task(self._process_message(event))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        # A stop is graceful: in-flight messages finish (bounded) instead of being cut in
        # half, so run() returning means the work it accepted is done.
        await self._drain()

    @property
    def in_flight(self) -> int:
        return len(self._tasks)

    async def wait_idle(self, *, timeout: float) -> int:
        """Wait until no accepted message is still running; return how many still are.

        Nothing is cancelled here: this runs before the channels stop, so a reply that
        is still being written can be sent. ``_drain`` is the cancelling fallback.
        """
        deadline = asyncio.get_running_loop().time() + max(0.0, timeout)
        while self._tasks:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.wait(set(self._tasks), timeout=remaining)
        return len(self._tasks)

    async def _drain(self, *, timeout: float = 20.0) -> None:
        while self._tasks:
            pending = set(self._tasks)
            _done, still_running = await asyncio.wait(pending, timeout=timeout)
            if not still_running:
                return
            for task in still_running:
                task.cancel()
            await asyncio.gather(*still_running, return_exceptions=True)
            return

    async def _process_message(self, event: Any) -> None:
        """Run one message through pipeline and dispatch without blocking the loop."""
        async with self._ingest_slots:
            try:
                if event.channel == "whatsapp" or (event.channel == "system" and event.chat_id.startswith("whatsapp:")):
                    from yeoman_gateway.history.context import history_knowledge_scope, history_turn
                    async with history_turn(self._history_projector) as snapshot:
                        with history_knowledge_scope(snapshot, self._history_knowledge):
                            intents = await self._orchestrator.handle(event)
                            await self._dispatch_intents(intents, principal=event.sender_id)
                else:
                    intents = await self._orchestrator.handle(event)
                    await self._dispatch_intents(intents, principal=event.sender_id)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(
                    "vnext orchestrator failure stage=handle_dispatch channel={} chat={} "
                    "message_id={} error_type={} state={} detail={}",
                    event.channel,
                    event.chat_id,
                    event.message_id,
                    type(e).__name__,
                    getattr(e, "state", "-"),
                    getattr(e, "detail", None) or str(e)[:200],
                )
            finally:
                self._finish_direct_event(event)

    def _finish_direct_event(self, event: object) -> None:
        """Finish a direct binding after terminal intent dispatch, including admin commands."""
        store = self._processing_store
        lookup = getattr(store, "direct_admission_for_event", None)
        finish = getattr(store, "finish_direct_admission", None)
        active = getattr(store, "direct_work_active", None)
        if not callable(lookup) or not callable(finish) or not callable(active):
            return
        channel = str(getattr(event, "channel", "") or "")
        chat_id = str(getattr(event, "chat_id", "") or "")
        event_id = str(getattr(event, "message_id", "") or "")
        try:
            binding = lookup(event_id, channel=channel, chat_id=chat_id)
            if not binding or len(binding) < 5 or str(binding[4]) != "active":
                return
            finish(str(binding[2]))
            if not active(channel, chat_id) and self._release_participation_chat is not None:
                self._release_participation_chat(channel, chat_id)
        except Exception as exc:  # noqa: BLE001 - terminal cleanup cannot fail dispatch
            logger.warning(
                "direct_terminal_cleanup_failed chat={} error_type={}",
                chat_id,
                type(exc).__name__,
            )

    def stop(self) -> None:
        self._running = False

    def _is_control_ack(self, intent: SendOutboundIntent) -> bool:
        """Deliver an authenticated owner-control acknowledgement outside the effect path.

        The acknowledgement is not a model turn, so it is not converted into a planned
        participation effect (which the response fence would refuse and which would drop
        the token that proves it). It keeps its single-use token and goes to the bus;
        the transport claims the token while the fence is up.
        """
        acks = self._control_acknowledgements
        event = intent.event
        return acks is not None and acks.matches_metadata(
            event.metadata,
            channel=event.channel,
            chat_id=event.chat_id,
            content=str(event.content or ""),
        )

    async def _dispatch_intents(
        self, intents: list[OrchestratorIntent], *, principal: str = ""
    ) -> None:
        for intent in intents:
            try:
                await self._dispatch_intent(intent, principal=principal)
            except Exception as exc:
                logger.error("orchestrator_intent_failed intent={} error_type={}",
                             type(intent).__name__, type(exc).__name__)

    async def _dispatch_intent(self, intent: OrchestratorIntent, *, principal: str) -> None:
        from yeoman_gateway.history.context import history_effect_metadata
        proof = history_effect_metadata()
        if isinstance(intent, SendOutboundIntent) and proof:
            intent = replace(intent, event=replace(intent.event,
                metadata={**dict(intent.event.metadata or {}), **proof}))
        if isinstance(intent, SendOutboundIntent) and intent.event.channel == 'whatsapp':
            from yeoman_gateway.channels.whatsapp import resolve_history_mentions
            from yeoman_gateway.history.context import current_history_snapshot
            text, mentions = resolve_history_mentions(intent.event.content, intent.event.metadata,
                chat_id=intent.event.chat_id, snapshot=current_history_snapshot())
            intent = replace(intent, event=replace(intent.event, content=text,
                metadata={**dict(intent.event.metadata or {}), **mentions}))
        match intent:
            case SetTypingIntent():
                await self._typing_adapter(intent.channel, intent.chat_id, intent.enabled)
            case SendOutboundIntent():
                if self._is_control_ack(intent):
                    await self._bus.publish_outbound(
                        OutboundMessage(
                            channel=intent.event.channel,
                            chat_id=intent.event.chat_id,
                            content=intent.event.content,
                            reply_to=intent.event.reply_to,
                            media=list(intent.event.media),
                            metadata=dict(intent.event.metadata or {}),
                        )
                    )
                    return
                if self._effect_router is not None:
                    try:
                        if await self._effect_router.submit_outbound(
                            intent, principal=principal
                        ):
                            return
                    except ForwardDispatchError as exc:
                        error_intent = SendOutboundIntent(
                            event=OutboundEvent(
                                channel="whatsapp",
                                chat_id=exc.source_chat_id,
                                content=exc.user_message,
                                reply_to=exc.source_message_id,
                                metadata={"message_id": exc.source_message_id},
                            )
                        )
                        managed = await self._effect_router.submit_outbound(
                            error_intent, principal=principal
                        )
                        if not managed:
                            logger.warning(
                                "forward_error_not_managed chat={} source_message_id={}",
                                exc.source_chat_id,
                                exc.source_message_id,
                            )
                        return
                await self._bus.publish_outbound(
                    OutboundMessage(
                        channel=intent.event.channel,
                        chat_id=intent.event.chat_id,
                        content=intent.event.content,
                        reply_to=intent.event.reply_to,
                        media=list(intent.event.media),
                        metadata=dict(intent.event.metadata or {}),
                    )
                )
            case SendReactionIntent():
                if self._effect_router is not None and await self._effect_router.submit_reaction(
                    intent, principal=principal
                ):
                    return
                await self._bus.publish_reaction(
                    ReactionMessage(
                        channel=intent.channel,
                        chat_id=intent.chat_id,
                        message_id=intent.message_id,
                        emoji=intent.emoji,
                        participant_jid=intent.participant_jid,
                        metadata=proof,
                    )
                )
            case PersistSessionIntent():
                # Sessions are persisted by the responder implementation.
                return
            case RecordMetricIntent():
                self._telemetry.incr(intent.name, intent.value, intent.labels)
            case _:
                assert_never(intent)


def build_history_projector(config: Config, channels: ChannelManager) -> HistoryProjector:
    """Build the required live history projector before any history reader starts."""
    from yeoman_shared.raw_archive.writer import RawArchive

    from yeoman_gateway.history.live import HistoryProjector, history_db_path

    if not config.raw.enabled or not isinstance(channels.raw_archive, RawArchive):
        raise ValueError("enabled history requires enabled raw capture")
    return HistoryProjector(channels.raw_archive.root, history_db_path(), channels.raw_archive)


@dataclass(slots=True)
class GatewayRuntime:
    """Lifecycle holder for the composed gateway runtime."""

    orchestrator: OrchestratorService
    channels: ChannelManager
    cron: CronService
    heartbeat: HeartbeatService
    responder: LLMResponder
    history_projector: HistoryProjector
    bus: MessageBus | None = None
    gateway_socket: "GatewaySocket | None" = None
    speakup_log: object | None = None
    lull_observer: object | None = None
    opportunity_scheduler: object | None = None
    #: The decision runtime behind the scheduler; held for composition checks only.
    participation_decision: object | None = None
    participation_maintenance: object | None = None
    processing: "ProcessingStore | None" = None
    reconciliation: object | None = None
    retention: object | None = None
    thread_lifecycle: Any | None = None
    statement_capture: object | None = None
    knowledge_embeddings: Any | None = None
    source_catchup: ObservedSourceCatchup | None = None
    people_sync: PeopleSyncService | None = None
    people: PeopleResolver | None = None
    decision_sweeper: Any | None = None
    #: Shadow group-state scheduler; ``None`` unless ``processing.groupState.mode`` is on.
    group_state: Any | None = None
    #: Person-notes scheduler; ``None`` unless ``processing.personNotes.mode`` is build.
    person_notes: Any | None = None

    async def _start_processing_services(self) -> None:
        """Plan 04 start order: recover and reconcile before any channel consumes input.

        The reconciler's first tick runs synchronously, so a claim left ``executing`` by
        a previous process is turned into ``unknown`` and probed before
        ``channels.start_all()``. Disabled mode has neither service and stays inert.
        """
        if self.reconciliation is not None:
            # Recovery is a startup fence: if its first deterministic pass fails,
            # no socket, channel or producer may begin new work on stale state.
            recover_once = getattr(self.reconciliation, "recover_once", None)
            if callable(recover_once):
                await recover_once()
            else:
                await self.reconciliation.tick_once()
            await self.reconciliation.start()
        if self.retention is not None:
            await self.retention.start()
        if self.thread_lifecycle is not None:
            await self.thread_lifecycle.start()

    def _resume_a2a_research(self) -> None:
        """Resume durable Hermes polling after the runtime event loop exists."""

        a2a_tool = self.responder.tools.get("a2a_delegate")
        resume = getattr(a2a_tool, "resume_pending_research", None)
        if callable(resume):
            resume()

    async def prepare_stop(self, *, timeout: float = STOP_DRAIN_SECONDS) -> None:
        """Let replies that are already running finish before the shutdown starts.

        A restart used to close the WhatsApp link and the stores at once, so an answer
        finishing a few seconds later was dropped (live 2026-11-22: a reply to the
        owner was lost 6 s into an Overseer restart). New inbound messages are refused
        first, so the Bridge keeps them for replay instead of losing them here.
        """
        orchestrator = self.orchestrator
        wait_idle = getattr(orchestrator, "wait_idle", None)
        if not callable(wait_idle):
            return
        started = getattr(orchestrator, "in_flight", 0)
        pause = getattr(self.channels, "pause_intake", None)
        if callable(pause):
            pause()
        if not started:
            return
        loop = asyncio.get_running_loop()
        begun = loop.time()
        left = await wait_idle(timeout=timeout)
        logger.info(
            "gateway_stop_drain in_flight={} unfinished={} waited_ms={}",
            started,
            left,
            int((loop.time() - begun) * 1000),
        )

    async def run(self) -> None:
        tracing.init()
        try:
            await self._start_processing_services()
            await self.history_projector.start()
            if self.group_state is not None:
                await self.group_state.start()
            if self.person_notes is not None:
                await self.person_notes.start()
            if self.source_catchup is not None:
                await self.source_catchup.start()
            if self.people_sync is not None:
                await self.people_sync.start()
            if self.decision_sweeper is not None:
                await self.decision_sweeper.start()
            self._resume_a2a_research()
            await self.cron.start()
            await self.heartbeat.start()
            if self.lull_observer is not None and hasattr(self.lull_observer, "start"):
                await self.lull_observer.start()
            if self.opportunity_scheduler is not None:
                await self.opportunity_scheduler.start()
            if self.participation_maintenance is not None:
                maintenance_start = getattr(self.participation_maintenance, "start", None)
                if maintenance_start is not None:
                    await maintenance_start()
            if self.gateway_socket:
                await self.gateway_socket.start()
            if self.statement_capture is not None and hasattr(self.statement_capture, "start"):
                result = self.statement_capture.start()
                if inspect.isawaitable(result):
                    await result
            if self.knowledge_embeddings is not None:
                self.knowledge_embeddings.start()
            tasks = [
                self.orchestrator.run(),
                self.channels.start_all(),
            ]
            if self.bus:
                tasks.append(self.bus.dispatch_events())
            await asyncio.gather(*tasks)
        finally:
            cleanup_errors: list[BaseException] = []
            retention_error: BaseException | None = None

            async def attempt_async(action: Callable[[], Awaitable[Any]]) -> None:
                try:
                    await action()
                except BaseException as exc:  # cleanup must continue after one failure
                    cleanup_errors.append(exc)

            def attempt_sync(action: Callable[[], Any]) -> None:
                try:
                    action()
                except BaseException as exc:  # cleanup must continue after one failure
                    cleanup_errors.append(exc)

            if self.gateway_socket:
                await attempt_async(self.gateway_socket.stop)
            attempt_sync(self.heartbeat.stop)
            if self.opportunity_scheduler is not None:
                await attempt_async(self.opportunity_scheduler.stop)
            if self.participation_maintenance is not None:
                maintenance_stop = getattr(self.participation_maintenance, "stop", None)
                if maintenance_stop is not None:
                    await attempt_async(maintenance_stop)
            if self.lull_observer is not None and hasattr(self.lull_observer, "stop"):
                attempt_sync(self.lull_observer.stop)
            attempt_sync(self.cron.stop)
            attempt_sync(self.orchestrator.stop)
            await attempt_async(self.channels.stop_all)
            if self.thread_lifecycle is not None:
                await attempt_async(self.thread_lifecycle.stop)
            if self.reconciliation is not None:
                await attempt_async(self.reconciliation.stop)
            if self.retention is not None:
                try:
                    await self.retention.stop()
                except BaseException as exc:
                    # This failure is the primary shutdown result, but all remaining
                    # cleanup (including the store fence) still runs below.
                    retention_error = exc
            await attempt_async(self.responder.aclose)
            if self.speakup_log is not None and hasattr(self.speakup_log, "close"):
                attempt_sync(self.speakup_log.close)
            if self.statement_capture is not None and hasattr(self.statement_capture, "stop"):
                if inspect.iscoroutinefunction(self.statement_capture.stop):
                    await attempt_async(self.statement_capture.stop)
                else:
                    attempt_sync(self.statement_capture.stop)
            if self.knowledge_embeddings is not None:
                await attempt_async(self.knowledge_embeddings.stop)
            if self.source_catchup is not None:
                await attempt_async(self.source_catchup.stop)
            if self.people_sync is not None:
                await attempt_async(self.people_sync.stop)
            if self.decision_sweeper is not None:
                await attempt_async(self.decision_sweeper.stop)
            if self.group_state is not None:
                await attempt_async(self.group_state.stop)
                attempt_sync(self.group_state.close)
            if self.person_notes is not None:
                await attempt_async(self.person_notes.stop)
            if self.processing is not None:
                attempt_sync(self.processing.close)
            if self.people is not None:
                attempt_sync(self.people.close)
            await attempt_async(self.history_projector.stop)
            await attempt_async(tracing.shutdown)

            if retention_error is not None:
                for error in cleanup_errors:
                    logger.error("Gateway cleanup also failed error_type={}", type(error).__name__)
                raise retention_error
            if cleanup_errors:
                raise cleanup_errors[0]


class ProcessingStoreUnavailableError(RuntimeError):
    """The new mode is enabled but its durable store cannot be opened (review F01)."""


def _processing_store_path(config: "Config") -> Path:
    from yeoman_shared.config.defaults import DEFAULT_PROCESSING_DB_PATH
    from yeoman_shared.utils.helpers import get_data_path, get_operational_store_path

    if config.processing.db_path in {
        DEFAULT_PROCESSING_DB_PATH,
        "data/processing/processing.db",
    }:
        return get_operational_store_path("processing")
    path = Path(config.processing.db_path).expanduser()
    return path if path.is_absolute() else get_data_path() / path


def _group_state_store_path(settings: Any) -> Path:
    from yeoman_shared.utils.helpers import get_data_path

    path = Path(str(settings.db_path)).expanduser()
    return path if path.is_absolute() else get_data_path() / path


def _has_pending_participation_recovery(
    *, speakup_path: Path, processing_path: Path
) -> bool:
    """Inspect existing ledgers, allowing SQLite to recover a hot journal."""
    import sqlite3

    def _contains(path: Path, table: str, columns: set[str], query: str) -> bool:
        if not path.is_file():
            return False
        connection = sqlite3.connect(f"file:{path}?mode=rw", uri=True)
        try:
            present = {
                str(row[1])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if not columns.issubset(present):
                return False
            return connection.execute(query).fetchone() is not None
        finally:
            connection.close()

    return _contains(
        speakup_path,
        "delivery_reservations",
        {"origin", "lane", "delivery_state"},
        "SELECT 1 FROM delivery_reservations "
        "WHERE origin = 'participation' AND lane = 'production' AND delivery_state IN "
        "('reserved','submitted','transport_accepted','delivery_unknown') LIMIT 1",
    ) or _contains(
        processing_path,
        "effects",
        {"origin", "state"},
        "SELECT 1 FROM effects WHERE origin = 'participation' AND state IN "
        "('queued','executing','sent','blocked','expired','failed','cancelled','unknown') "
        "LIMIT 1",
    )


def build_processing_store(
    config: "Config", *, recover_pending: bool = False
) -> "ProcessingStore | None":
    """Open the durable canonical journal independently of processing responders.

    ``processing.enabled`` still gates the responder, policy and effect builders. The
    journal must remain available in disabled mode so provider capture and replay
    acknowledgement never depend on whether downstream processing is enabled.
    """

    from yeoman_gateway.processing.models import DAY_MS, RetentionSettings
    from yeoman_gateway.processing.store import ProcessingStore

    retention_cfg = config.processing.retention
    retention = RetentionSettings(
        journal_payload_ms=retention_cfg.journal_payload_days * DAY_MS,
        metadata_ms=retention_cfg.lineage_metadata_days * DAY_MS,
        unresolved_ms=retention_cfg.unresolved_days * DAY_MS,
    )
    path = _processing_store_path(config)
    try:
        return ProcessingStore(path, retention=retention)
    except Exception as exc:
        # Review F01: returning None here did not keep the mode "offline". Every later
        # builder then returned None as well, so no fast gate, no effect router and no
        # managed-outbound guard were installed - and the legacy path published for chats
        # that are configured as managed. A store we cannot open is a startup failure.
        logger.critical("processing store unavailable path={} error={}", path, exc)
        raise ProcessingStoreUnavailableError(
            f"processing.enabled is set but the store at {path} cannot be opened: {exc}"
        ) from exc


def build_statement_capture(
    config: "Config",
    *,
    knowledge: object | None,
    processing: "ProcessingStore | None",
    projector: HistoryProjector | None = None,
) -> "object | None":
    """The forward statement-promotion worker, or ``None`` when promotion is off.

    The ``capture_enabled`` flag is read *here*, once, and turned into an explicit
    constructor argument - no other module reads the config field.  When it is false this
    returns ``None``: no worker, no job, and no boundary.  Observation is untouched: the
    canonical journal keeps recording every event either way.
    """
    if knowledge is None:
        return None
    from yeoman_gateway.knowledge.api import KnowledgeService
    history_knowledge = cast(KnowledgeService, knowledge)
    history_knowledge.consolidation_mode = config.knowledge.consolidation.mode
    if not bool(getattr(config.knowledge, "capture_enabled", False)) and config.knowledge.consolidation.mode == "off":
        return None

    from yeoman_gateway.knowledge._capture_worker import StatementExtractor

    knowledge_cfg = config.knowledge
    settings = dict(
        idle_ms=int(getattr(knowledge_cfg, "capture_idle_seconds", 60)) * 1000,
        max_delay_ms=int(getattr(knowledge_cfg, "capture_max_delay_seconds", 300)) * 1000,
        batch_max=int(getattr(knowledge_cfg, "capture_batch_max", 8)),
        max_waiting=int(getattr(knowledge_cfg, "capture_max_waiting", 64)),
    )
    try:
        extractor = StatementExtractor(config=config) if config.knowledge.capture_enabled else (lambda items: [])
    except Exception:
        logger.exception("statement capture extractor unavailable; promotion stays off")
        return None
    from yeoman_gateway.history.live import HistoryPaused
    from yeoman_gateway.knowledge._history_capture import (
        HistoryCaptureProducer,
        HistoryCaptureWorker,
    )
    if projector is None:
        raise HistoryPaused("capture_projector_required")
    history_producer = HistoryCaptureProducer(history_knowledge, **settings)
    history_knowledge.consolidation_mode = config.knowledge.consolidation.mode
    worker = HistoryCaptureWorker(
        projector=projector,
        knowledge=history_knowledge,
        producer=history_producer,
        extractor=extractor,
        poll_seconds=float(getattr(knowledge_cfg, "capture_poll_seconds", 5.0)),
        legacy_capture=bool(knowledge_cfg.capture_enabled),
    )
    if knowledge_cfg.consolidation.mode != "off":
        from yeoman_gateway.knowledge._consolidation_extract import ConsolidationExtractor
        worker.consolidation_settings = knowledge_cfg.consolidation
        worker.consolidation_extractor = ConsolidationExtractor(config)
    return worker


def _build_reaction_action(
    config: "Config", effect_router: "IntentEffectRouter | None", store: object | None
):
    """The `react` reply action: one cheap emoji choice per message, no answer turn.

    Built only when the mode is on and at least one chat actually asks for reactions - an
    unused provider client is not worth the start-up cost. A misconfigured route disables
    the action loudly instead of answering text where a reaction was configured.
    """
    if effect_router is None or store is None or not config.processing.enabled:
        return None
    wanted = {
        str(value).strip().lower()
        for value in (config.processing.reply_actions or {}).values()
    }
    if "react" not in wanted:
        return None
    from yeoman_gateway.processing.reaction_action import ReactionAction, ReactionChooser

    route = str(getattr(config.processing, "reaction_route", "") or "") or (
        str(getattr(getattr(config.memory, "capture", None), "extract_route", "") or "")
        or "memory.capture.extract"
    )
    try:
        chooser = ReactionChooser(config=config, route_key=route)
    except Exception as exc:
        logger.error(
            "reaction action disabled: route={} error_type={} detail={}",
            route,
            type(exc).__name__,
            str(exc)[:160],
        )
        return None
    logger.info("reaction_action enabled route={} emojis={}", route, len(config.processing.reaction_emojis))
    return ReactionAction(
        chooser=chooser,
        router=effect_router,
        allowed_emojis=tuple(config.processing.reaction_emojis),
    )


def _build_ambient_judge(config: "Config"):
    """The verdict that decides whether an unaddressed message may be answered.

    Built only when the mode is on, the owner released at least one chat for ambient
    answers, and a route is available. A missing route disables ambient answering loudly:
    silence is the safe failure, an unguarded answer is not.
    """
    if not config.processing.enabled or not config.processing.ambient_chats:
        return None
    from yeoman_gateway.processing.ambient_judge import AmbientJudge
    from yeoman_gateway.processing.model_route import (
        RouteClient,
        RouteUnavailableError,
        resolve_route_key,
    )

    settings = config.processing.ambient
    route = resolve_route_key(
        config,
        getattr(settings, "judge_route", ""),
        getattr(config.processing, "reaction_route", ""),
        str(getattr(getattr(config.memory, "capture", None), "extract_route", "") or ""),
        "memory.capture.extract",
    )
    try:
        client = RouteClient(config=config, route_key=route)
    except RouteUnavailableError as exc:
        logger.error("ambient judge disabled: route={} detail={}", route, str(exc)[:160])
        return None
    logger.info(
        "ambient_judge enabled route={} emojis={} min_confidence={} min_seconds={} "
        "min_messages={}",
        route,
        len(config.processing.reaction_emojis),
        settings.judge_min_confidence,
        settings.min_seconds_between_answers,
        settings.min_messages_since_answer,
    )
    return AmbientJudge(
        client=client,
        allowed_emojis=tuple(config.processing.reaction_emojis),
        min_confidence=settings.judge_min_confidence,
        timeout_seconds=settings.judge_timeout_seconds,
    )


VISION_ALERT_COOLDOWN_SECONDS = 300.0


def _build_vision_failure_alert(
    owner_recipients: Callable[[str], list[str]],
    notify: Callable[[str, str, str], Awaitable[None]],
    *,
    cooldown_seconds: float = VISION_ALERT_COOLDOWN_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> Callable[[str, object, str], None]:
    """Tell the Telegram owners when an image, video or OCR call fails, at most once per cooldown."""
    last_sent: dict[tuple[str, str], float] = {}
    pending: set[asyncio.Task[None]] = set()

    def _listener(task: str, profile: object, reason: str) -> None:
        model = str(getattr(profile, "model", "") or "-")
        key = (task, model)
        now = clock()
        if now - last_sent.get(key, float("-inf")) < cooldown_seconds:
            return
        targets = [target.strip() for target in owner_recipients("telegram") if target.strip()]
        if not targets:
            return
        last_sent[key] = now
        text = f"⚠️ Arvid diagnostic\n{task} failed: {reason}\nmodel={model}"
        loop = asyncio.get_running_loop()
        for target in sorted(set(targets)):
            job = loop.create_task(notify("telegram", target, text))
            pending.add(job)
            job.add_done_callback(pending.discard)

    return _listener


def _build_short_reply_reactor(
    config: "Config", store: object | None, *, stance_reader: Any | None = None
) -> "ShortReplyReactor | None":
    """Build the optional short-reply decision without widening managed chat access."""
    settings = config.processing.short_reply
    if not config.processing.enabled or store is None or settings.mode == "off":
        return None

    managed = {entry.strip() for entry in config.processing.chats if entry.strip()}
    requested = {entry.strip() for entry in settings.chats if entry.strip()}
    effective = managed if not requested else managed & requested
    if not effective:
        logger.error("short_reply disabled: no processing-managed chats")
        return None
    settings = settings.model_copy(update={"chats": sorted(effective)})

    from yeoman_gateway.processing import model_route
    from yeoman_gateway.short_reply.decider import ShortReplyDecider
    from yeoman_gateway.short_reply.reactor import ShortReplyReactor

    route = "reaction.decide"
    profile_name = config.models.routes.get(route)
    profile = config.models.profiles.get(profile_name or "")
    if settings.route not in {"", route} or profile is None:
        logger.error("short_reply disabled: reaction.decide must route to a configured profile")
        return None

    try:
        client = model_route.RouteClient(config=config, route_key=route)
    except model_route.RouteUnavailableError as exc:
        logger.error("short_reply disabled: route={} detail={}", route, str(exc)[:160])
        return None
    if getattr(client, "model", None) != profile.model:
        logger.error("short_reply disabled: resolved model does not match {}", profile_name)
        return None

    decider = ShortReplyDecider(
        client=client,
        allowed_emojis=tuple(config.processing.reaction_emojis),
        max_candidates=settings.max_candidates,
        timeout_seconds=settings.timeout_seconds,
        max_output_tokens=settings.max_output_tokens,
    )
    logger.info(
        "short_reply enabled mode={} route={} model={} chats={} fallback={}",
        settings.mode,
        route,
        getattr(client, "model", "-"),
        len(effective),
        settings.fallback,
    )
    return ShortReplyReactor(
        decider=decider, history=store, settings=settings, stance_reader=stance_reader
    )


def _offer_participation_trigger(
    *,
    channel: str,
    chat_id: str,
    trigger: str,
    runtime: object | None,
    policy_adapter: object,
    material_provider: Callable[
        [str, str, tuple[str, ...] | None], tuple[tuple[str, ...], int]
    ]
    | None,
) -> dict[str, str] | None:
    """Offer to Participation and return ``None`` only when Legacy still owns."""
    current = getattr(policy_adapter, "current_activation", None)
    snapshot = current(channel, chat_id) if callable(current) else None
    live = bool(snapshot is not None and getattr(snapshot, "live", False))
    observing = bool(snapshot is not None and getattr(snapshot, "observing", False))
    if live and runtime is None:
        return {"status": "skipped"}
    if runtime is None or not (live or observing):
        return None

    pause_reason = getattr(policy_adapter, "participation_pause_reason", None)
    if callable(pause_reason) and pause_reason(channel, chat_id):
        return {"status": "skipped"} if live else None

    sources, revision = (
        material_provider(channel, chat_id, None)
        if callable(material_provider)
        else ((), 0)
    )
    offer = getattr(runtime, "offer_source", None)
    offered = bool(
        sources
        and callable(offer)
        and offer(
            channel=channel,
            chat_id=chat_id,
            source_event_ids=tuple(sources),
            observed_revision=int(revision),
            trigger=trigger,
        )
    )
    if live:
        return {"status": "offered" if offered else "skipped"}
    return None


def _build_participation_runtime(
    *,
    config: Config,
    source_owner: object,
    log: object,
    policy_engine: object | None,
    inbound_archive: object | None,
    processing_store: object | None,
    responder: object | None,
    policy_adapter: object | None,
    approval_tools: object | None = None,
    knowledge: object | None = None,
    group_state_views: object | None = None,
) -> tuple[object | None, object | None, object | None]:
    """Build the disabled-by-default participation runtime and scheduler.

    Returns ``(offer_runtime, scheduler, decision_runtime)``. All three are ``None``
    unless autonomy is enabled globally: with the feature off, observers keep their
    legacy behaviour exactly and nothing new is constructed. A missing route or store
    leaves the new path absent rather than falling back to an unguarded one.
    """
    participation = getattr(config.processing, "participation", None)
    if (
        not config.processing.enabled
        or participation is None
        or not bool(getattr(participation, "enabled", False))
    ):
        return None, None, None
    from yeoman_gateway.consciousness.delivery import DeliveryAnchorReader
    from yeoman_gateway.consciousness.opportunities import OpportunityScheduler
    from yeoman_gateway.consciousness.participation_runtime import (
        ParticipationRuntime as OpportunityOfferRuntime,
    )
    from yeoman_gateway.policy.engine import MEME_WINDOW_MS, STICKER_WINDOW_MS
    from yeoman_gateway.processing.model_route import RouteClient, RouteUnavailableError
    from yeoman_gateway.processing.participation import ParticipationJudge
    from yeoman_gateway.processing.participation_context import ParticipationContextBuilder
    from yeoman_gateway.processing.participation_runtime import (
        ParticipationRuntime as ParticipationDecisionRuntime,
    )

    route_key = str(getattr(participation, "judge_route", "") or "").strip()
    if not route_key:
        logger.error("participation disabled: judgeRoute is required when it is enabled")
        return None, None, None
    try:
        client = RouteClient(config=config, route_key=route_key)
    except RouteUnavailableError as exc:
        logger.error(
            "participation disabled: route={} detail={}", route_key, str(exc)[:160]
        )
        return None, None, None
    judge = ParticipationJudge(
        client=client,
        allowed_emojis=tuple(config.processing.reaction_emojis),
        timeout_seconds=float(getattr(participation, "judge_timeout_seconds", 12.0)),
        max_input_tokens=int(getattr(participation, "judge_max_input_tokens", 4000)),
        max_output_tokens=int(getattr(participation, "judge_max_output_tokens", 256)),
    )

    anchors = (
        DeliveryAnchorReader(log=log, store=processing_store)  # type: ignore[arg-type]
        if processing_store is not None
        else None
    )


    def _source_authorized(row: Mapping[str, object]) -> bool:
        return participant_is_allowed(
            engine=policy_engine,
            channel=str(row.get("channel") or ""),
            chat_id=str(row.get("chat_id") or ""),
            sender=str(row.get("sender_id") or row.get("participant") or ""),
        )

    group_notes, group_notes_shadow = build_group_notes_read_path(config, knowledge=knowledge)

    def _reception_tuning(channel: str, chat_id: str) -> bool:
        engine = policy_adapter.policy_engine() if policy_adapter is not None else policy_engine
        checker = getattr(engine, "reception_tuning_enabled", None)
        return bool(checker(channel, chat_id)) if callable(checker) else False

    reception_stance = None
    if knowledge is not None:
        from yeoman_gateway.reception.stance import StanceBounds, StanceNotesReader

        reception_stance = StanceNotesReader(
            knowledge=knowledge,
            tuning=_reception_tuning,
            bounds=lambda: StanceBounds.from_config(config),
            moments=build_moments_reader(),
        )
    knowledge_selector, knowledge_context_supplier, revalidate_knowledge = (
        build_participation_knowledge(participation, knowledge=knowledge)
    )
    context_builder = ParticipationContextBuilder(
        policy=policy_engine,
        anchors=anchors,
        source_authorizer=_source_authorized,
        thread_lookup=getattr(processing_store, "thread_for_message", None),
        group_notes=group_notes,
        reception_stance=reception_stance,
        group_state_views=group_state_views,
        knowledge_selector=knowledge_selector,
        knowledge_context_supplier=knowledge_context_supplier,
    )

    def _continuation_candidate(opportunity: object | None) -> bool:
        """Cheap source evidence for the protected continuation quota (spec 7.1).

        Qualification is deliberately evidence-based and cheap: a short unquoted
        message (the internal cost heuristic) is a possible social continuation, so it
        may use the reserved slots. This admits *judgment* only - relatedness, the
        delivered anchor and the social budgets are still decided by the judge and the
        ledger, and a comment claiming continuity without a delivered anchor is still
        refused.
        """
        if opportunity is None:
            return False
        sources = getattr(opportunity, "source_event_ids", ()) or ()
        if not sources:
            return False
        lookup = getattr(inbound_archive, "lookup_message", None)
        if lookup is None:
            return False
        for source_id in sources:
            token = str(source_id)
            if token.startswith("observed:"):
                continue
            try:
                row = lookup(
                    str(getattr(opportunity, "channel", "")),
                    str(getattr(opportunity, "chat_id", "")),
                    token,
                )
            except Exception:
                return False
            if row is None:
                continue
            text = str(row.get("text") or "").strip()
            if text and len(text) <= CONTINUATION_CANDIDATE_MAX_CHARS:
                return True
        return False

    def _snapshot(
        channel: str, chat_id: str, *, epoch: int, opportunity: object | None = None
    ) -> dict[str, object]:
        del epoch
        current_activation = getattr(policy_adapter, "current_activation", None)
        resolved = current_activation(channel, chat_id) if callable(current_activation) else None
        if resolved is None:
            raise RuntimeError("participation activation unavailable")
        reaction_limit = int(resolved.participation.max_reactions_per_window)
        comment_limit = int(resolved.participation.max_unsolicited_comments_per_window)
        window_ms = int(resolved.participation.comment_window_minutes) * 60_000
        meme_limit = int(getattr(resolved.participation, "max_memes_per_week", 0) or 0)
        sticker_limit = int(getattr(resolved.participation, "max_stickers_per_day", 0) or 0)
        try:
            effective = policy_engine.resolve_policy(channel, chat_id)  # type: ignore[union-attr]
        except Exception as exc:
            raise RuntimeError("participation policy unavailable") from exc
        daily_cap = (
            effective.spontaneity_daily_cap
            if effective.spontaneity_daily_cap is not None
            else int(config.consciousness.default_daily_cap)
        )
        allowed_contribution_types = effective.spontaneity_allowed_actions
        if allowed_contribution_types is None:
            from yeoman_gateway.consciousness.tools import (
                DEFAULT_BALANCED_ACTIONS,
                DEFAULT_HELPFUL_ACTIONS,
                DEFAULT_PERMISSIVE_ACTIONS,
            )

            allowed_contribution_types = list(
                DEFAULT_PERMISSIVE_ACTIONS
                if effective.spontaneity_profile == "permissive"
                else DEFAULT_BALANCED_ACTIONS
                if effective.spontaneity_profile == "balanced"
                else DEFAULT_HELPFUL_ACTIONS
            )
        reply_actions = config.processing.reply_actions or {}
        reply_action = str(
            reply_actions.get(f"{channel}:{chat_id}", "answer")
            if isinstance(reply_actions, Mapping)
            else "answer"
        ).strip().lower()
        policy_state = policy_adapter.policy_snapshot()
        current_source_ids = tuple(
            str(item)
            for item in (getattr(opportunity, "source_event_ids", ()) or ())
            if str(item)
        )
        context_revision = int(getattr(opportunity, "observed_revision", 0) or 0)
        material_reader = getattr(log, "material_for_opportunity", None)
        if callable(material_reader):
            try:
                pending_ids, latest_revision = material_reader(
                    channel,
                    chat_id,
                    None,
                    lane=str(resolved.lane),
                )
                current_source_ids = tuple(
                    dict.fromkeys((*current_source_ids, *(str(item) for item in pending_ids)))
                )
                context_revision = max(context_revision, int(latest_revision))
            except Exception as exc:
                raise RuntimeError("participation material unavailable") from exc
        return {
            "enabled": resolved.enabled,
            "opted_in": resolved.opted_in,
            "invalid_reason": resolved.invalid_reason,
            "activation_epoch": resolved.activation_epoch,
            "lane": resolved.lane,
            "policy_version": resolved.policy_version,
            "policy_hash": policy_state.policy_hash,
            "allow_initiation": bool(resolved.participation.allow_initiation),
            "allow_continuation": bool(resolved.participation.allow_continuation),
            "allow_reactions": bool(resolved.participation.allow_reactions),
            "min_messages_between_reactions": int(
                resolved.participation.min_messages_between_reactions
            ),
            "spontaneity_enabled": bool(effective.spontaneity_enabled),
            "spontaneity_daily_cap": max(0, int(daily_cap or 0)),
            "spontaneity_evening_reserve": effective.spontaneity_evening_reserve or 0,
            "spontaneity_evening_starts_at": effective.spontaneity_evening_starts_at or "18:00",
            "spontaneity_allowed_actions": tuple(
                sorted(str(item) for item in allowed_contribution_types)
            ),
            "spontaneity_quiet_hours_start": effective.spontaneity_quiet_hours_start,
            "spontaneity_quiet_hours_end": effective.spontaneity_quiet_hours_end,
            "reply_action": reply_action,
            "direct_addressed": False,
            "approval_required": effective.spontaneity_preview == "owner_dm",
            "approval_revision": 0,
            "arbitration_revision": int(
                processing_store.arbitration_revision(channel, chat_id)
                if processing_store is not None
                and hasattr(processing_store, "arbitration_revision")
                else 0
            ),
            "context_window_minutes": int(resolved.context_window_minutes),
            "context_max_messages": int(resolved.context_max_messages),
            "context_mode": str(resolved.context_mode),
            "conversation_min_messages": int(resolved.conversation_min_messages),
            # Conversations reuse the live lull/burst definitions (Spec A, decision A2).
            "conversation_lull_minutes": int(config.consciousness.lull_silence_minutes),
            "conversation_burst_messages": int(config.consciousness.burst_threshold_messages),
            "conversation_burst_minutes": int(config.consciousness.burst_window_minutes),
            "context_revision": context_revision,
            "current_source_ids": current_source_ids,
            "comment_settle_seconds": float(resolved.comment_settle_seconds),
            "max_reevaluations": int(resolved.max_reevaluations),
            "opportunity_ttl_seconds": int(resolved.opportunity_ttl_seconds),
            "judge_calls_per_hour": int(
                resolved.participation.max_unaddressed_judge_calls_per_hour
            ),
            "min_gap_seconds": int(resolved.participation.min_unaddressed_judge_gap_seconds),
            "continuation_reserve": int(resolved.participation.continuation_judge_reserve),
            "continuation_candidate": _continuation_candidate(opportunity),
            "reaction_limits": (("reaction", reaction_limit, window_ms),)
            if reaction_limit > 0
            else (),
            "comment_limits": (("comment", comment_limit, window_ms),)
            if comment_limit > 0
            else (),
            "allow_memes": bool(getattr(resolved.participation, "auto_memes", False)),
            "min_messages_between_memes": int(
                getattr(resolved.participation, "min_messages_between_memes", 0) or 0
            ),
            "meme_limits": (("meme", meme_limit, MEME_WINDOW_MS),) if meme_limit > 0 else (),
            "sticker_limits": (("sticker", sticker_limit, STICKER_WINDOW_MS),)
            if sticker_limit > 0
            else (),
        }

    def _is_paused(channel: str, chat_id: str) -> str | None:
        probe = getattr(policy_adapter, "participation_pause_reason", None)
        if probe is None:
            return None
        return probe(channel, chat_id)

    def _is_source_allowed(channel: str, chat_id: str, sources: object) -> bool:
        del sources
        if policy_engine is None:
            return False
        try:
            resolved = policy_engine.resolve_policy(channel, chat_id)  # type: ignore[attr-defined]
        except Exception:
            return False
        return str(getattr(resolved, "when_to_reply_mode", "")) != "off"

    def _source_principals(
        channel: str, chat_id: str, sources: object
    ) -> tuple[tuple[str, str], ...]:
        from yeoman_gateway.adapters.reply_archive_history import HistoryReplyArchiveAdapter
        from yeoman_gateway.history.context import current_history_snapshot
        from yeoman_gateway.history.queries import HistoryQueries

        snapshot = current_history_snapshot()
        if snapshot is None:
            return ()
        archive = HistoryReplyArchiveAdapter(HistoryQueries(snapshot))
        senders = {}
        for source in sources:  # type: ignore[union-attr]
            source_id = str(source)
            row = archive.row(channel, chat_id, source_id)
            if row is not None and row["sender_id"]:
                senders[source_id] = row["sender_id"]
        return tuple(
            sorted(
                (str(source_id), str(sender))
                for source_id, sender in senders.items()
                if str(source_id) and str(sender)
            )
        )

    def _is_participant_allowed(channel: str, chat_id: str, sender: str) -> bool:
        return participant_is_allowed(
            engine=policy_engine, channel=channel, chat_id=chat_id, sender=sender
        )

    writer_profile = _ready_writer_profile(config, "participation.writer")
    if not writer_profile:
        logger.warning(
            "participation writer unavailable route=participation.writer category=writer_unavailable"
        )
    # Jokes may use their own writer model; without that route they use the main writer.
    humor_writer_profile = (
        _ready_writer_profile(config, HUMOR_WRITER_ROUTE)
        if HUMOR_WRITER_ROUTE in config.models.routes
        else ""
    )
    if HUMOR_WRITER_ROUTE in config.models.routes and not humor_writer_profile:
        logger.warning(
            "participation humor writer unavailable route={} fallback=participation.writer",
            HUMOR_WRITER_ROUTE,
        )
    submission = (
        _ParticipationSubmission(
            responder=responder,
            approval_tools=approval_tools,
            writer_profile=writer_profile,
            humor_writer_profile=humor_writer_profile,
            policy_adapter=policy_adapter,
            consistency=_build_participation_consistency(config),
        )
        if writer_profile
        else None
    )
    bind_submission = getattr(
        approval_tools, "set_participation_submission", None
    )
    if callable(bind_submission) and submission is not None:
        bind_submission(submission)
    # The same live history proof check protects approval and pre-dispatch.
    if knowledge is not None:
        bind_validator = getattr(approval_tools, "set_knowledge_decision_validator", None)
        if callable(bind_validator):
            bind_validator(build_participation_decision_validator(knowledge=knowledge))
    reactor = (
        _ParticipationReactor(responder=responder)
        if callable(getattr(responder, "react_to_participation", None))
        and bool(getattr(responder, "participation_reaction_available", False))
        else None
    )
    memes = getattr(responder, "participation_memes", None)
    media_sender = (
        _ParticipationMediaSender(responder=responder) if memes is not None else None
    )
    decision_runtime = ParticipationDecisionRuntime(
        judge=judge,
        context_builder=context_builder,
        ledger=log,
        snapshot_provider=_snapshot,
        is_paused=_is_paused,
        is_source_allowed=_is_source_allowed,
        source_principals=_source_principals,
        is_participant_allowed=_is_participant_allowed,
        submission=submission,
        reactor=reactor,
        writer_available=submission is not None,
        direct_work_active=(
            processing_store.direct_work_active
            if processing_store is not None
            and hasattr(processing_store, "direct_work_active")
            else None
        ),
        history_projector=getattr(responder, "_history_projector", None),
        history_knowledge=knowledge,
        group_notes_shadow=group_notes_shadow,
        revalidate_knowledge=revalidate_knowledge,
        memes=memes,
        media_sender=media_sender,
    )

    async def _handle(opportunity: object) -> None:
        await decision_runtime.evaluate_participation(opportunity)  # type: ignore[arg-type]

    scheduler = OpportunityScheduler(
        handle=_handle,
        max_pending_chats=int(getattr(participation, "max_pending_chats", 64)),
        max_concurrent_decisions=int(getattr(participation, "max_concurrent_decisions", 2)),
        max_pending_source_refs=int(getattr(participation, "max_pending_source_refs", 64)),
        max_pending_source_bytes=int(getattr(participation, "max_pending_source_bytes", 16_384)),
        ttl_seconds=int(getattr(participation, "opportunity_ttl_seconds", 120)),
    )
    current_activation = getattr(policy_adapter, "current_activation", None)
    offer_runtime = OpportunityOfferRuntime(
        scheduler=scheduler,
        source_owner=source_owner,  # type: ignore[arg-type]
        activation_epoch=int(log.activation_epoch_sync("participation")),  # type: ignore[attr-defined]
        activation_provider=(current_activation if callable(current_activation) else None),
        is_enabled=lambda channel, chat_id: _is_paused(channel, chat_id) is None,
        considered_revision_provider=getattr(
            log, "highest_considered_revision_sync", None
        ),
        direct_work_active=(
            processing_store.direct_work_active
            if processing_store is not None
            and hasattr(processing_store, "direct_work_active")
            else None
        ),
    )
    logger.info(
        "participation runtime built route={} shadow={} pending_chats={} concurrency={}",
        route_key,
        bool(getattr(participation, "shadow", True)),
        int(getattr(participation, "max_pending_chats", 64)),
        int(getattr(participation, "max_concurrent_decisions", 2)),
    )
    return offer_runtime, scheduler, (decision_runtime, None)


#: Optional route for the writer of joke comments (light_humor, cold_joke).
HUMOR_WRITER_ROUTE = "participation.writer_humor"
HUMOR_CONTRIBUTION_TYPES = frozenset({"light_humor", "cold_joke"})


def _ready_writer_profile(config: Any, route: str) -> str:
    """The profile name of a usable writer route, or ``""`` when it cannot write."""
    try:
        resolved = ModelRouter(config.models).resolve_primary(route)
        model = str(resolved.model or "").strip()
        provider = str(resolved.provider or "").strip()
        if not model or not provider:
            raise ValueError("writer model or provider is empty")
        if config.get_provider(model, provider_name=provider) is None:
            raise ValueError("writer provider is unavailable")
        ProviderFactory(config=config).create_chat_provider(model, provider)
    except Exception:  # noqa: BLE001 - an unusable writer removes only its comments
        return ""
    logger.info(
        "participation writer ready route={} profile={} provider={} model={}",
        resolved.route_key, resolved.profile_name, provider, model,
    )
    return str(resolved.profile_name)


def _build_participation_consistency(config: Any) -> Any:
    from yeoman_gateway.processing.model_route import RouteClient, resolve_route_key
    from yeoman_gateway.processing.participation_consistency import ParticipationConsistency

    # Resolve lazily: a broken check route drops comments, never disables participation.
    class Client:
        async def chat(self, *args: Any, **kwargs: Any) -> str:
            route = resolve_route_key(config, "participation.consistency", "participation.judge")
            return await RouteClient(config=config, route_key=route).chat(*args, **kwargs)

    return ParticipationConsistency(client=Client())


class _ParticipationSubmission:
    """Adapter from a selected comment to the draft-only generator and effect path."""

    def __init__(
        self,
        *,
        responder: object | None,
        writer_profile: str,
        approval_tools: object | None = None,
        humor_writer_profile: str = "",
        policy_adapter: object | None = None,
        consistency: Any = None,
    ) -> None:
        self._responder = responder
        self._writer_profile = str(writer_profile)
        self._humor_writer_profile = str(humor_writer_profile or "")
        self._consistency = consistency
        self._approval_tools = approval_tools
        self._policy_adapter = policy_adapter

    async def verify(self, *, opportunity: object, decision: object) -> object:
        from yeoman_gateway.processing.participation_verification import VerificationResult

        verifier = getattr(self._responder, "verify_participation_claim", None)
        if verifier is None:
            logger.info(
                "participation_verification chat={} outcome=no_tools tool_calls=0 latency_ms=0 model=-",
                getattr(opportunity, "chat_id", ""),
            )
            return VerificationResult(reason="no_tools")
        channel = str(getattr(opportunity, "channel", ""))
        chat_id = str(getattr(opportunity, "chat_id", ""))
        reply_profile = None
        engine_provider = getattr(self._policy_adapter, "policy_engine", None)
        if callable(engine_provider):
            engine = engine_provider()
            if engine is not None:
                reply_profile = engine.resolve_policy(channel, chat_id).model_profile
        result: object = await verifier(
            claim=str(getattr(decision, "check_claim", "")), channel=channel,
            chat_id=chat_id, reply_profile=reply_profile,
        )
        from yeoman_gateway.knowledge import world_facts
        if world_facts.worker is not None and getattr(result, "verdict", "") in {"supported", "contradicted"} and getattr(result, "sources", ()):
            evidence = str(getattr(result, "evidence", ""))[:600]
            source_id = str(getattr(decision, "target_message_id", "") or next(iter(getattr(opportunity, "source_event_ids", ())), ""))
            if evidence and source_id:
                world_facts.worker.enqueue({"channel": channel, "chat_id": chat_id,
                    "origin_event_id": world_facts.origin_key(channel, chat_id, source_id), "question": "", "results": [],
                    "verdict_fact": {"text": evidence, "source_url": getattr(result, "sources")[0]}})
        return result

    async def generate_draft(
        self, *, opportunity: object, decision: object, context: object
    ) -> str | None:
        generator = getattr(self._responder, "generate_participation_draft", None)
        if generator is None:
            return None
        event, policy_decision = _participation_event(
            opportunity,
            decision,
            persona_text=_participation_persona_text(
                self._policy_adapter,
                str(getattr(opportunity, "channel", "")),
                str(getattr(opportunity, "chat_id", "")),
            ),
            reply_budget=_participation_reply_budget(
                self._policy_adapter,
                str(getattr(opportunity, "channel", "")),
                str(getattr(opportunity, "chat_id", "")),
            ),
        )
        original_context = context if isinstance(context, dict) else None
        writer_context = dict(context) if isinstance(context, dict) else {}
        writer_context["contribution_type"] = getattr(decision, "contribution_type", "")
        writer_context["target_message_id"] = getattr(
            decision, "target_message_id", None
        )
        draft = await generator(
            event,
            policy_decision,
            purpose=str(getattr(decision, "purpose", "") or ""),
            context=writer_context,
            model_profile=(
                self._humor_writer_profile
                if self._humor_writer_profile
                and getattr(decision, "contribution_type", "") in HUMOR_CONTRIBUTION_TYPES
                else self._writer_profile
            ),
        )
        if (draft and getattr(decision, "intent", "") != "direct"
                and getattr(decision, "contribution_type", "") in {"light_humor", "cold_joke", "observation"}):
            if self._consistency is None:
                logger.warning("participation_consistency outcome=error")
                return ""
            if not await self._consistency.check(context=writer_context, draft=draft):
                return ""
        if original_context is not None:
            for key in (
                "writer_dropped_entry_ids",
                "writer_dropped_entry_count",
                "knowledge_rendered_to_writer",
                "group_notes_rendered_to_writer",
                "group_notes_status",
            ):
                if key in writer_context:
                    original_context[key] = writer_context[key]
        return draft

    async def submit(
        self,
        *,
        admission: object,
        effect_id: str,
        content: str,
        payload_hash: str,
    ) -> object:
        del payload_hash
        submitter = getattr(self._responder, "submit_participation_comment", None)
        if submitter is None:
            return _ParticipationOutcome(status="no_submission_path")
        return await submitter(
            admission=admission, effect_id=effect_id, content=content
        )

    async def queue_approval(
        self,
        *,
        opportunity: object,
        decision: object,
        admission: object,
        effect_id: str,
        content: str,
        snapshot: object,
        knowledge_evidence: Mapping[str, Any] | None = None,
    ) -> object:
        queue = getattr(
            self._approval_tools, "stage_participation_approval", None
        )
        if not callable(queue):
            return _ParticipationOutcome(status="approval_path_unavailable")
        return await queue(
            opportunity=opportunity,
            decision=decision,
            admission=admission,
            effect_id=effect_id,
            content=content,
            snapshot=snapshot,
            knowledge_evidence=knowledge_evidence,
        )


class _ParticipationReactor:
    """Adapter from a selected reaction to the existing reaction effect path."""

    def __init__(self, *, responder: object | None) -> None:
        self._responder = responder

    async def __call__(
        self,
        *,
        target_message_id: str,
        emoji: str,
        channel: str,
        chat_id: str,
        effect_id: str,
        admission: object,
    ) -> object | None:
        reactor = getattr(self._responder, "react_to_participation", None)
        if reactor is None:
            return None
        return await reactor(
            target_message_id=target_message_id,
            emoji=emoji,
            channel=channel,
            chat_id=chat_id,
            effect_id=effect_id,
            admission=admission,
        )


class _ParticipationMediaSender:
    """Adapter from a rendered autonomous meme or sticker to the managed media path."""

    def __init__(self, *, responder: object | None) -> None:
        self._responder = responder

    async def __call__(
        self,
        *,
        media_path: str,
        channel: str,
        chat_id: str,
        effect_id: str,
        admission: object,
    ) -> object | None:
        sender = getattr(self._responder, "send_participation_media", None)
        if sender is None:
            return None
        return await sender(
            media_path=media_path,
            channel=channel,
            chat_id=chat_id,
            effect_id=effect_id,
            admission=admission,
        )


@dataclass(frozen=True, slots=True)
class _ParticipationOutcome:
    status: str


def _participation_persona_text(
    policy_adapter: object | None, channel: str, chat_id: str
) -> str | None:
    """Persona text for one participation draft, resolved exactly as a comment is.

    The engine is read through the adapter at draft time so a policy reload is picked
    up like it is for direct replies. Resolution is fail-safe: a missing adapter,
    engine, persona file or unreadable file leaves the draft persona-less instead of
    costing the chat its comment.
    """
    provider = getattr(policy_adapter, "policy_engine", None)
    if not callable(provider):
        return None
    try:
        engine = provider()
        if engine is None:
            return None
        resolved = engine.resolve_policy(channel, chat_id)
        return engine.persona_text(getattr(resolved, "persona_file", None))
    except Exception as exc:  # noqa: BLE001 - an unreadable persona must not lose a draft
        logger.warning(
            "participation persona resolution failed chat={} error_type={}",
            str(chat_id)[:24],
            type(exc).__name__,
        )
        return None


def _participation_reply_budget(
    policy_adapter: object | None, channel: str, chat_id: str
) -> dict[str, object]:
    """Reply-budget policy for one participation draft, resolved like a reply's.

    An unsolicited comment is held to the same per-chat budget as a direct answer.
    Resolution is fail-safe: a missing adapter, engine or budget leaves the draft
    unconstrained instead of costing the chat its comment.
    """
    provider = getattr(policy_adapter, "policy_engine", None)
    if not callable(provider):
        return {}
    try:
        engine = provider()
        if engine is None:
            return {}
        resolved = engine.resolve_policy(channel, chat_id)
        budget = getattr(resolved, "reply_budget", None)
        return dict(budget) if isinstance(budget, dict) else {}
    except Exception as exc:  # noqa: BLE001 - an unreadable budget must not lose a draft
        logger.warning(
            "participation reply budget resolution failed chat={} error_type={}",
            str(chat_id)[:24],
            type(exc).__name__,
        )
        return {}


def _participation_event(
    opportunity: object,
    decision: object,
    *,
    persona_text: str | None = None,
    reply_budget: dict[str, object] | None = None,
) -> tuple[object, object]:
    """Build the synthetic inbound event and policy decision for one draft.

    The event carries the admitted target only: no task, thread or turn identity, and
    its allowed tool set is empty. Direct requests never come through here. The chat's
    reply budget travels with the decision so the draft path can hold the comment to
    the same length a direct reply would get.
    """
    from datetime import UTC, datetime

    from yeoman_gateway.core.models import InboundEvent, PolicyDecision

    channel = str(getattr(opportunity, "channel", ""))
    chat_id = str(getattr(opportunity, "chat_id", ""))
    event = InboundEvent(
        channel=channel,
        chat_id=chat_id,
        sender_id="",
        content=str(getattr(decision, "purpose", "") or ""),
        timestamp=datetime.now(UTC),
        is_group=str(chat_id).endswith("@g.us"),
        raw_metadata={"participation": True, "opportunity_id": getattr(opportunity, "opportunity_id", "")},
    )
    policy_decision = PolicyDecision(
        accept_message=False,
        should_respond=False,
        allowed_tools=frozenset(),
        reason="participation_draft_only",
        persona_text=persona_text,
        reply_budget=dict(reply_budget or {}),
    )
    return event, policy_decision


def participant_is_allowed(
    *, engine: object | None, channel: str, chat_id: str, sender: str
) -> bool:
    """Whether one originating participant may be answered in this exact chat.

    A failure here is a *denial*: the check exists so that a permitted service
    principal can never stand in for the authorization of the person whose material
    is being answered. It therefore fails closed, but it also has to be correct - a
    call-signature mistake would otherwise masquerade as "the sender is not allowed"
    and silently disable participation for every chat.
    """
    if engine is None or not str(sender or "").strip():
        return False
    from yeoman_gateway.policy.engine import ActorContext

    try:
        decision = engine.evaluate(  # type: ignore[attr-defined]
            ActorContext(
                channel=str(channel),
                chat_id=str(chat_id),
                sender_primary=str(sender),
                sender_aliases=[str(sender)],
                is_group=str(chat_id).endswith("@g.us"),
                mentioned_bot=False,
                reply_to_bot=False,
            ),
            all_tools=set(),
        )
    except Exception as exc:  # noqa: BLE001 - a broken check must not authorise
        logger.warning(
            "participation participant check failed chat={} error_type={}",
            str(chat_id)[:24],
            type(exc).__name__,
        )
        return False
    return bool(getattr(decision, "accept_message", False))


def _archive_feedback_reader(archive: object | None, reconciler: object | None):
    """Exact quoted-reply/reaction lookup for one delivered provider message."""

    def _lookup(*, channel: str, chat_id: str, message_id: str) -> dict[str, object] | None:
        if archive is None or not message_id:
            return None
        try:
            rows = archive.lookup_messages_in_range(  # type: ignore[attr-defined]
                channel, chat_id, _far_past(), None, limit=50, latest=True
            )
        except Exception:
            return None
        for row in rows:
            if not isinstance(row, dict):
                continue
            quoted = str(row.get("reply_to_message_id") or row.get("quoted_message_id") or "")
            if quoted and quoted == str(message_id):
                return {"kind": "reply", "event_id": str(row.get("message_id") or "")}
        return None

    del reconciler
    return _lookup


def _far_past():
    from datetime import UTC, datetime

    return datetime(2000, 1, 1, tzinfo=UTC)


def build_reconciliation_service(
    config: "Config",
    store: "ProcessingStore | None",
    *,
    probe: object | None = None,
    project_participation_receipts: Callable[[], Awaitable[object]] | None = None,
    recover_pending: bool = False,
):
    """Reconciler for enabled processing or already-pending durable recovery.

    Disabled mode stays inert unless startup found work that must be reconciled.
    """
    if not config.processing.enabled and not recover_pending:
        return None
    if store is None and project_participation_receipts is None:
        return None

    from yeoman_gateway.processing.reconcile import LocalEvidenceProbe, ReconciliationService

    reconciliation = config.processing.reconciliation
    evidence = probe
    if evidence is None and store is not None:
        evidence = LocalEvidenceProbe(
            store,
            provider_lookup_enabled=bool(reconciliation.provider_lookup_enabled),
        )
    maintenance = config.processing.participation_maintenance
    return ReconciliationService(
        store,
        probe=evidence,
        config=reconciliation,
        project_participation_receipts=project_participation_receipts,
        projection_interval_seconds=int(maintenance.interval_seconds),
    )


def _build_participation_receipt_projection(
    config: "Config",
    *,
    log: object | None,
    store: "ProcessingStore | None",
    inbound_archive: object,
    recover_pending: bool = False,
) -> tuple[object | None, Callable[[], Awaitable[object]] | None]:
    if (
        log is None
        or store is None
        or (not config.processing.enabled and not recover_pending)
    ):
        return None, None
    from yeoman_gateway.consciousness.delivery import ParticipationReceiptReconciler

    reconciler = ParticipationReceiptReconciler(
        log=log,  # type: ignore[arg-type]
        store=store,
        unsubmitted_ttl_ms=int(
            config.processing.participation.opportunity_ttl_seconds
        )
        * 1000,
    )
    batch_size = int(config.processing.participation_maintenance.batch_size)

    async def _project() -> object:
        return await reconciler.reconcile(limit=batch_size)

    feedback = getattr(log, "set_explicit_feedback_reader", None)
    if callable(feedback):
        feedback(_archive_feedback_reader(inbound_archive, reconciler))
    return reconciler, _project


def build_participation_knowledge(
    participation: object, *, knowledge: object | None
) -> tuple[object | None, Callable[..., Any] | None, Callable[..., Any] | None]:
    """Selector, reader supplier and revalidation for same-chat group Knowledge.

    Built only when ``knowledgeEnabled`` is on and a Knowledge store exists; otherwise
    all three are ``None`` and the judge and writer see no Knowledge. Readers are the
    trigger authors proven on the group's current history roster.
    """
    if knowledge is None or not bool(getattr(participation, "knowledge_enabled", False)):
        return None, None, None
    from yeoman_gateway.processing.participation_knowledge import (
        ParticipationKnowledgeReaders,
        ParticipationKnowledgeSelector,
        history_participation_readers,
    )

    selector = ParticipationKnowledgeSelector(knowledge=knowledge)

    def _readers(opportunity: object, context: Mapping[str, object]) -> Any:
        return history_participation_readers(opportunity, context, knowledge=knowledge)

    def _revalidate(opportunity: object, context: Mapping[str, object], selection: object) -> Any:
        trusted = _readers(opportunity, context)
        if not isinstance(trusted, ParticipationKnowledgeReaders):
            raise RuntimeError("current knowledge authority unavailable")
        return selector.revalidate_for_readers(selection, readers=trusted)  # type: ignore[arg-type]

    return selector, _readers, _revalidate


def build_group_digest_job(
    config: "Config",
    *,
    knowledge: object,
    history: object,
    thread_lookup: Callable[[str], object] | None,
    chats: Callable[[], Iterable[str]],
    directory_terms: Callable[..., Any] | None = None,
):
    """The weekly group reaction digest job ticked by participation maintenance.

    Always built when maintenance runs: a missing ``participation.digest`` route is a
    daily log line and an empty queue, never a silent ``None``.
    """
    from yeoman_gateway.processing.group_digest import (
        DIGEST_ROUTE,
        DigestBounds,
        GroupDigestJob,
        GroupDigestRunner,
    )
    from yeoman_gateway.processing.model_route import RouteClient

    clients: dict[str, object] = {}

    def _client() -> object:
        if "client" not in clients:
            clients["client"] = RouteClient(config=config, route_key=DIGEST_ROUTE)
        return clients["client"]

    runner = GroupDigestRunner(
        knowledge=knowledge,
        history=history,
        bounds=lambda: DigestBounds.from_config(config),
        client_factory=_client,
        thread_lookup=thread_lookup,
        directory_terms=directory_terms,
    )
    return GroupDigestJob(runner=runner, knowledge=knowledge, chats=chats)


def build_person_notes_job(
    config: "Config",
    *,
    knowledge: object | None,
    history: object | None,
    chats: Callable[[], Iterable[str]],
    tz: Any | None = None,
):
    """Person notes scheduler; ``None`` while ``processing.personNotes.mode`` is off.

    Independent of the group-state service: a store and a history projector are the
    only requirements, and nothing is built at import time.
    """
    settings = getattr(config.processing, "person_notes", None)
    if settings is None or getattr(settings, "mode", "off") != "build":
        return None
    if knowledge is None or history is None:
        return None
    from yeoman_gateway.processing.model_route import RouteClient
    from yeoman_gateway.processing.person_notes import (
        PERSON_NOTES_ROUTE,
        PersonNotesJob,
        PersonNotesRunner,
    )

    route_key = str(getattr(settings, "route", "") or PERSON_NOTES_ROUTE)
    clients: dict[str, object] = {}

    def _client() -> object:
        if "client" not in clients:
            clients["client"] = RouteClient(config=config, route_key=route_key)
        return clients["client"]

    runner = PersonNotesRunner(
        knowledge=knowledge,
        history=history,
        client_factory=_client,
        tz=tz,
        max_lines=int(getattr(settings, "max_lines_per_person", 6)),
    )
    return PersonNotesJob(
        runner=runner,
        knowledge=knowledge,
        chats=chats,
        settings=settings,
        max_attempts=3,
        jobs_per_tick=4,
    )


def reception_persona_sha(
    policy_engine: object, workspace: Path, chat_id: str
) -> str:
    """sha256 of the persona active for one chat, ``unknown`` when unreadable.

    Cached by file path, mtime and size so the per-send metadata hook stays O(1):
    hashing a multi-kilobyte persona on every outbound message would not be.
    """
    from yeoman_gateway.policy.persona import resolve_persona_path
    from yeoman_gateway.reception.metrics import persona_sha

    try:
        policy = policy_engine.resolve_policy("whatsapp", chat_id)
        persona_file = getattr(policy, "persona_file", None)
        if not persona_file:
            return persona_sha(None)
        path = resolve_persona_path(persona_file, workspace)
        stat = path.stat()
        return _cached_persona_sha(str(path), stat.st_mtime_ns, stat.st_size)
    except Exception:  # noqa: BLE001 - metadata must not block a send
        return "unknown"


@lru_cache(maxsize=64)
def _cached_persona_sha(path: str, mtime_ns: int, size: int) -> str:
    from yeoman_gateway.reception.metrics import persona_sha

    del mtime_ns, size
    try:
        return persona_sha(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return "unknown"


def reception_chat_policy_context(
    policy_engine: object, workspace: Path, chat_id: str
) -> tuple[str, str, dict[str, object]]:
    """Persona file, sha and the reception-only policy snapshot for one chat."""
    from yeoman_gateway.reception.metrics import reception_policy_snapshot

    policy = policy_engine.resolve_policy("whatsapp", chat_id)
    sha = reception_persona_sha(policy_engine, workspace, chat_id)
    persona_file = str(getattr(policy, "persona_file", "") or "")
    return persona_file, sha, reception_policy_snapshot(policy, persona_sha_value=sha)


def build_reception_jobs(
    config: "Config",
    *,
    policy_engine: object,
    history: object,
    send_owner: Callable[[str], Any],
    workspace: Path,
    store: object | None = None,
    knowledge: object | None = None,
):
    """Build the P1/P2/P3 ticks, the tuning ticks and the outbound recorder.

    Deterministic weekly rows are always built when participation maintenance runs.
    The labeler and the owner digest are skipped when ``processing.reception.enabled``
    is false, but the recorder stays a no-op because no chat opted in anyway.  The
    stance and lessons ticks are additionally gated per chat by ``receptionTuning``.
    """
    from yeoman_gateway.reception.labeler import (
        LABEL_ROUTE,
        ReceptionLabelJob,
        ReceptionLabelRunner,
    )
    from yeoman_gateway.reception.lessons import (
        LESSONS_ROUTE,
        LessonProposer,
        LessonsJob,
    )
    from yeoman_gateway.reception.metrics import (
        ReceptionBounds,
        ReceptionMetricsService,
        ReceptionWeeklyJob,
    )
    from yeoman_gateway.reception.outbound import ReceptionOutboundRecorder
    from yeoman_gateway.reception.owner import OwnerDigestJob, alert_sender
    from yeoman_gateway.reception.stance import (
        ReceptionStanceBuilder,
        ReceptionStanceJob,
        StanceBounds,
    )
    from yeoman_gateway.reception.store import SentimentStore

    reception_config = config.processing.reception
    sentiment_store = store if isinstance(store, SentimentStore) else SentimentStore()
    # A policy reload swaps the engine object, so a callable is resolved on every use;
    # a plain engine (tests) stays fixed.
    engine = policy_engine if not hasattr(policy_engine, "resolve_policy") else (
        lambda: policy_engine
    )

    def chats() -> tuple[str, ...]:
        return tuple(engine().reception_chats("whatsapp"))

    def tuned_chats() -> tuple[str, ...]:
        current = engine()
        getter = getattr(current, "reception_tuning_chats", None)
        return tuple(getter("whatsapp")) if callable(getter) else ()

    def labels() -> dict[str, str]:
        return policy_chat_labels(engine())

    def sha_for(chat_id: str) -> str:
        return reception_persona_sha(engine(), workspace, chat_id)

    def policy_context(chat_id: str) -> tuple[str, str, dict[str, object]]:
        return reception_chat_policy_context(engine(), workspace, chat_id)

    def bounds() -> ReceptionBounds:
        return ReceptionBounds.from_config(config)

    service = ReceptionMetricsService(
        store=sentiment_store, history=history, bounds=bounds,
        policy_context=policy_context,
    )
    weekly = ReceptionWeeklyJob(
        service=service, chats=chats, run_hour=int(reception_config.digest_hour)
    )
    recorder = ReceptionOutboundRecorder(
        store=sentiment_store,
        enabled=lambda chat_id: engine().reception_enabled("whatsapp", chat_id),
        persona_sha=sha_for,
    )
    if not bool(reception_config.enabled):
        return sentiment_store, weekly, None, None, recorder, None, None

    from yeoman_gateway.processing.model_route import RouteClient

    clients: dict[str, object] = {}

    def client() -> object:
        if "client" not in clients:
            clients["client"] = RouteClient(
                config=config, route_key=str(reception_config.label_route or LABEL_ROUTE)
            )
        return clients["client"]

    label_runner = ReceptionLabelRunner(
        store=sentiment_store,
        history=history,
        client_factory=client,
        max_attempts=int(reception_config.max_attempts),
        max_input_tokens=int(reception_config.max_input_tokens),
        max_output_tokens=int(reception_config.max_output_tokens),
        timeout_seconds=float(reception_config.timeout_seconds),
        batch_messages=int(reception_config.batch_messages),
        baseline_every=int(reception_config.baseline_every),
        baseline_max=int(reception_config.baseline_max),
        min_arvid_messages=int(reception_config.min_arvid_messages),
        min_human_messages=int(reception_config.min_human_messages),
        direct_window_ms=int(reception_config.direct_window_minutes) * 60_000,
        indirect_window_ms=int(reception_config.indirect_window_minutes) * 60_000,
        silence_window_ms=int(reception_config.silence_window_minutes) * 60_000,
    )
    label_job = ReceptionLabelJob(
        runner=label_runner, chats=chats, run_hour=int(reception_config.label_hour),
        alert_sender=alert_sender(
            store=sentiment_store, chat_labels=labels, send=send_owner
        ),
        alert_threshold=int(reception_config.alert_threshold),
        alert_window_hours=int(reception_config.alert_window_hours),
    )
    stance_builder = ReceptionStanceBuilder(
        store=sentiment_store,
        history=history,
        knowledge=knowledge,
        bounds=lambda: StanceBounds.from_config(config),
    )
    stance_job = ReceptionStanceJob(
        builder=stance_builder,
        chats=tuned_chats,
        run_hour=int(reception_config.label_hour),
    )
    moments_job = build_moments_job(config, history=history, chats=tuned_chats)
    stance_job = _ChainedTicks(stance_job, moments_job)

    lessons_clients: dict[str, object] = {}

    def lessons_client() -> object:
        if "client" not in lessons_clients:
            lessons_clients["client"] = RouteClient(
                config=config,
                route_key=str(reception_config.lessons_route or LESSONS_ROUTE),
            )
        return lessons_clients["client"]

    runtime_home = Path(workspace).expanduser().parent
    proposer = LessonProposer(
        store=sentiment_store,
        history=history,
        workspace=Path(workspace),
        runtime_home=runtime_home,
        client_factory=lessons_client,
        send_owner=send_owner,
        max_attempts=int(reception_config.max_attempts),
        timeout_seconds=float(reception_config.timeout_seconds),
        trial_days=int(reception_config.lessons_trial_days),
        negative_margin=float(reception_config.lessons_negative_margin),
        output_increase_pct=int(reception_config.lessons_output_increase_pct),
    )
    lessons_job = LessonsJob(
        proposer=proposer,
        chats=tuned_chats,
        run_hour=max(6, int(reception_config.digest_hour) + 1),
        digest_hour=int(reception_config.digest_hour),
    )
    owner_job = OwnerDigestJob(
        store=sentiment_store, chats=chats, chat_labels=labels, send=send_owner,
        quotes=_reception_quotes(config, history=history, store=sentiment_store),
        lessons=lambda: {
            chat_id: lessons_job.digest_line(chat_id) for chat_id in tuned_chats()
        },
        run_hour=int(reception_config.digest_hour),
    )
    return (
        sentiment_store,
        weekly,
        label_job,
        owner_job,
        recorder,
        stance_job,
        lessons_job,
    )


class _ChainedTicks:
    """Run several nightly ticks in order under one maintenance stage."""

    def __init__(self, *jobs: object) -> None:
        self._jobs = tuple(job for job in jobs if job is not None)

    async def tick(self, *, now_ms: int | None = None) -> int:
        total = 0
        for job in self._jobs:
            try:
                total += int(await job.tick(now_ms=now_ms) or 0)  # type: ignore[attr-defined]
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - one stage never stops the next
                logger.warning(
                    "reception_tick_failed stage={} error_type={}",
                    type(job).__name__, type(exc).__name__,
                )
        return total


def build_moments_extractor(
    config: "Config", *, history: object, store: object | None = None
) -> Any:
    """The remembered-moments extractor on ``reception.moments`` (or the label route)."""
    from yeoman_gateway.processing.model_route import RouteClient, resolve_route_key
    from yeoman_gateway.reception.labeler import LABEL_ROUTE
    from yeoman_gateway.reception.moments import (
        MOMENTS_ROUTE,
        MomentsExtractor,
        MomentStore,
    )

    reception_config = config.processing.reception
    route_key = resolve_route_key(
        config,
        str(getattr(reception_config, "moments_route", "") or MOMENTS_ROUTE),
        str(reception_config.label_route or LABEL_ROUTE),
    )
    clients: dict[str, object] = {}

    def client() -> object:
        if "client" not in clients:
            clients["client"] = RouteClient(config=config, route_key=route_key)
        return clients["client"]

    return MomentsExtractor(
        store=store if isinstance(store, MomentStore) else MomentStore(),
        history=history,
        client_factory=client,
        max_attempts=int(reception_config.max_attempts),
        max_input_tokens=int(reception_config.max_input_tokens),
        allow_sensitive=lambda chat_id: str(chat_id) in set(
            getattr(reception_config, "moments_sensitive_chats", ()) or ()
        ),
    )


def build_moments_job(
    config: "Config", *, history: object, chats: Callable[[], Any]
) -> Any:
    from yeoman_gateway.reception.moments import MomentsJob

    return MomentsJob(
        extractor=build_moments_extractor(config, history=history),
        chats=chats,
        run_hour=int(config.processing.reception.label_hour),
    )


def build_moments_reader() -> Any:
    """Read side: moments from ``ops/moments.db``, group mood from ``sentiment.db``."""
    from yeoman_gateway.reception.moments import MomentsReader, MomentStore
    from yeoman_gateway.reception.store import SentimentStore

    stores: dict[str, Any] = {}

    def moments() -> MomentStore:
        if "moments" not in stores:
            stores["moments"] = MomentStore()
        return stores["moments"]

    def labels(chat_id: str) -> Any:
        if "sentiment" not in stores:
            stores["sentiment"] = SentimentStore()
        return stores["sentiment"].labels(chat_id=chat_id)

    return MomentsReader(store=moments, labels=labels)


def policy_chat_labels(policy_engine: object) -> dict[str, str]:
    """Reception-enabled chat ids to their owner-written ``comment`` label."""
    policy = getattr(policy_engine, "policy", None)
    channels = getattr(policy, "channels", None) or {}
    channel = channels.get("whatsapp") if hasattr(channels, "get") else None
    if channel is None:
        return {}
    result: dict[str, str] = {}
    for chat_id, override in getattr(channel, "chats", {}).items():
        if not getattr(override, "reception_metrics", False):
            continue
        result[str(chat_id)] = str(getattr(override, "comment", "") or chat_id)
    return result


def _reception_quotes(
    config: "Config", *, history: object, store: object
) -> Callable[[str, str], Any]:
    """Live quote reader used only at owner-DM send time; nothing is stored."""
    from yeoman_gateway.history.group_signals import iso_week, read_reception_signals

    async def quotes(chat_id: str, week_label: str) -> list[str]:
        from yeoman_gateway.history.context import history_turn
        from yeoman_gateway.history.queries import HistoryQueries

        week = iso_week(week_label)
        async with history_turn(history) as snapshot:
            queries = HistoryQueries(snapshot)
            signals = read_reception_signals(queries, chat_id, week)
            result: list[str] = []
            for window in signals.windows:
                if not (window.direct or window.indirect):
                    continue
                row = queries.message(window.message_id)
                if row is None or row.get("direction") == "out":
                    continue
                text = " ".join(
                    str(row.get("current_text") or row.get("text") or "").split()
                )
                if text:
                    result.append(text[:240])
                if len(result) >= 3:
                    break
            return result

    return quotes



def build_group_notes_read_path(
    config: "Config", *, knowledge: object | None
) -> tuple[object | None, object | None]:
    """The weekly group-notes reader and its paired-shadow recorder (Spec B step B3).

    Both are built whenever Knowledge is: ``processing.participation.groupNotes`` is read
    per decision, so ``off`` renders nothing and ``shadow`` records beside live
    decisions without changing them. Without Knowledge there are no notes to read.
    """
    if knowledge is None:
        return None, None
    from yeoman_shared.utils.helpers import get_var_path

    from yeoman_gateway.evaluation.participation_groupnotes_ab import (
        REPORT_DIR,
        GroupNotesShadowRecorder,
    )
    from yeoman_gateway.processing.participation_group_notes import GroupNotesReader

    reader = GroupNotesReader(
        knowledge=knowledge,
        mode=lambda: str(config.processing.participation.group_notes),
    )
    return reader, GroupNotesShadowRecorder(get_var_path().joinpath(*REPORT_DIR))


def participation_group_chats(
    config: "Config", is_active: Callable[[str, str], bool] | None = None
) -> list[str]:
    """WhatsApp group ids of the configured participation chats (live or shadow)."""
    found: list[str] = []
    for target in dict.fromkeys(
        [*config.processing.chats, *config.processing.shadow_chats]
    ):
        channel, separator, chat_id = str(target).partition(":")
        if not separator or channel != "whatsapp" or not chat_id.endswith("@g.us"):
            continue
        if is_active is not None and not is_active(channel, chat_id):
            continue
        found.append(chat_id)
    return found


def build_a2a_research_store(
    config: "Config", processing_store: "ProcessingStore | None"
):
    """Build the detached research ledger only with processing features enabled."""
    if processing_store is None or not config.processing.enabled:
        return None
    from yeoman_gateway.agent.tools.a2a_research import A2AResearchStore, a2a_store_path

    path = a2a_store_path(processing_store)
    return A2AResearchStore(path) if path else None


def build_retention_service(
    config: "Config",
    store: "ProcessingStore | None",
):
    """Retention schedule for the new mode; ``None`` while processing is off.

    Disabled mode stays inert: no store, no database and no background task.
    """
    if store is None or not config.processing.enabled:
        return None

    from yeoman_gateway.processing.retention import ProcessingRetentionService

    return ProcessingRetentionService(store)


def build_thread_registry(config: "Config", store: "ProcessingStore | None"):
    """Thread registry for the new mode; ``None`` while processing is off."""
    if store is None or not config.processing.enabled:
        return None

    from yeoman_gateway.processing.threads import ThreadRegistry

    return ThreadRegistry(store=store, config=config.processing)


def build_processing_gate(
    config: "Config",
    policy_adapter: "EnginePolicyAdapter | None",
    store: "ProcessingStore | None",
    threads: object | None = None,
    source_registrar: Callable[[str], bool] | None = None,
):
    """Fast gate for canonical ingest -> journal -> policy, before expensive work.

    Returns ``None`` when the new mode is off, so the legacy path is untouched.
    ``source_registrar`` proves the audience of every journaled event; it is called at the
    observation boundary, so an event that earns no response turn is still a proven source
    instead of an unknown audience.
    """
    if store is None or policy_adapter is None or not config.processing.enabled:
        return None

    from yeoman_gateway.processing.policy import AdapterSnapshotProvider, IngestGate

    def _participation_owns(channel: str, chat_id: str) -> bool:
        """Whether the participation lane is this chat's production owner.

        Only a fully valid activation counts: the global switch on, the chat explicitly
        opted in, and a resolvable participant-safe policy. Anything else leaves the
        legacy ambient path in charge, which is the safe direction.
        """
        participation = getattr(config.processing, "participation", None)
        if participation is None or not bool(getattr(participation, "enabled", False)):
            return False
        try:
            resolved = policy_adapter.participation_policy(channel, chat_id)
        except Exception:  # noqa: BLE001 - an unreadable policy keeps legacy ownership
            return False
        return bool(resolved)

    registry = threads if threads is not None else build_thread_registry(config, store)
    continuation = None
    route = config.processing.participation.judge_route or config.processing.ambient.judge_route
    if registry is not None and route:
        from yeoman_gateway.processing.continuation import ContinuationJudge, ContinuationResolver
        from yeoman_gateway.processing.model_route import RouteClient, RouteUnavailableError

        try:
            continuation = ContinuationResolver(
                store=store, threads=registry,
                judge=ContinuationJudge(client=RouteClient(config=config, route_key=route)),
                context_limit=config.channels.whatsapp.ambient_window_limit,
            )
        except RouteUnavailableError as exc:
            logger.warning("semantic continuation unavailable: {}", exc)

    reopen_mode = config.processing.threads.semantic_reopen
    topic_reopen = _build_topic_reopener(config, store) if registry is not None else None

    return IngestGate(
        config=config.processing,
        store=store,
        snapshots=AdapterSnapshotProvider(policy_adapter),
        evaluate=lambda request: policy_adapter.evaluate(request.event),
        threads=registry,
        participation=_participation_owns,
        source_registrar=source_registrar,
        continuation=continuation,
        topic_reopen=topic_reopen,
        topic_reopen_mode=reopen_mode if topic_reopen is not None else "off",
    )


def _build_topic_reopener(config: "Config", store: "ProcessingStore"):
    """Embeddings plus a verifier route; any missing piece leaves the feature off, loudly."""
    settings = config.processing.threads
    if settings.semantic_reopen == "off":
        return None
    from yeoman_gateway.knowledge._embeddings import KnowledgeEmbedder
    from yeoman_gateway.processing.model_route import (
        RouteClient,
        RouteUnavailableError,
        resolve_route_key,
    )
    from yeoman_gateway.processing.topic_reopen import TopicReopener, TopicVerifier

    route = resolve_route_key(
        config,
        settings.semantic_reopen_route,
        config.processing.participation.judge_route,
        config.processing.ambient.judge_route,
        "memory.capture.extract",
    )
    try:
        embedder = KnowledgeEmbedder(config)
        client = RouteClient(config=config, route_key=route)
    except (RouteUnavailableError, ValueError, KeyError) as exc:
        logger.error("semantic reopen disabled: route={} detail={}", route, str(exc)[:160])
        return None
    logger.info("semantic reopen mode={} route={} min_score={}", settings.semantic_reopen,
                route, settings.semantic_reopen_min_score)
    return TopicReopener(
        candidates=lambda channel, chat_id: store.reopen_candidates(
            channel=channel, chat_id=chat_id, limit=settings.semantic_reopen_candidates
        ),
        embed=embedder.embed_batch,
        verifier=TopicVerifier(client=client,
                               timeout_seconds=settings.semantic_reopen_timeout_seconds),
        min_score=settings.semantic_reopen_min_score,
        timeout_seconds=settings.semantic_reopen_timeout_seconds,
        chats=store.dormant_topic_chats,
    )


def _thread_lifecycle(thread_responder: Any, gate: Any) -> Any:
    """The lifecycle tick, which also prepares dormant topic vectors when reopen is on."""
    actors = getattr(thread_responder, "_actors", None)
    reopener = getattr(gate, "topic_reopen", None)
    if actors is not None and reopener is not None:
        actors.after_tick = reopener.warm
    return actors


def build_thread_responder(
    config: "Config",
    store: "ProcessingStore | None",
    threads: object | None,
    responder: object,
    policy_adapter: "EnginePolicyAdapter | None" = None,
    router: object | None = None,
    release_participation_chat: Callable[[str, str], None] | None = None,
):
    """Responder wrapper that drives the thread actor. ``None`` keeps the legacy path."""
    if store is None or threads is None or not config.processing.enabled:
        return None

    from yeoman_gateway.processing.actor import ThreadActorRegistry
    from yeoman_gateway.processing.policy import operator_check
    from yeoman_gateway.processing.responder import ThreadActorResponder
    from yeoman_gateway.processing.threads import TurnAuthority

    actor_registry = ThreadActorRegistry(
        store=store,
        config=config.processing,
        authority=TurnAuthority(
            is_operator=operator_check(
                (lambda: policy_adapter.policy_engine()) if policy_adapter is not None else (lambda: None)
            )
        ),
    )
    return ThreadActorResponder(
        inner=responder,
        actors=actor_registry,
        store=store,
        router=router,
        finish_direct_admission=store.finish_direct_admission,
        direct_work_active=store.direct_work_active,
        release_chat=release_participation_chat,
    )


def _history_decision_validator(admission: object) -> tuple[bool, str]:
    """Validate the native history proof carried by a persisted decision."""
    evidence = getattr(admission, "knowledge_evidence", None)
    if evidence is None:
        return True, "allow"
    if not isinstance(evidence, Mapping):
        return False, "knowledge_evidence_unreadable"
    from yeoman_gateway.history.context import validate_history_evidence
    from yeoman_gateway.history.live import HistoryPaused

    try:
        if not validate_history_evidence(evidence):
            return False, "history_sources_changed"
    except HistoryPaused:
        raise
    except Exception:  # noqa: BLE001 - unavailable authority must fail closed
        return False, "history_validation_unavailable"
    if set(evidence) == {"history"}:
        return True, "allow"
    return False, "knowledge_reader_authority_unavailable"


def build_participation_decision_validator(
    *, knowledge: Any | None,
) -> Callable[[object], tuple[bool, str]]:
    """Revalidate durable History and Knowledge evidence under current authority."""
    from yeoman_gateway.processing.models import canonical_hash
    from yeoman_gateway.processing.participation_knowledge import (
        ParticipationKnowledgeReaders,
        ParticipationKnowledgeSelector,
        history_participation_readers,
        selection_from_mapping,
    )

    def validate(admission: object) -> tuple[bool, str]:
        from yeoman_gateway.adapters.reply_archive_history import HistoryReplyArchiveAdapter
        from yeoman_gateway.history.context import current_history_snapshot
        from yeoman_gateway.history.live import HistoryPaused
        from yeoman_gateway.history.queries import HistoryQueries

        evidence = getattr(admission, "knowledge_evidence", None)
        digest = getattr(admission, "knowledge_evidence_digest", "")
        if digest and (not isinstance(evidence, Mapping) or canonical_hash(evidence) != digest):
            return False, "knowledge_evidence_digest_changed"
        allowed, reason = _history_decision_validator(admission)
        if allowed or reason != "knowledge_reader_authority_unavailable":
            return allowed, reason
        if knowledge is None:
            return False, "revalidation_unavailable"
        try:
            if not digest:
                return False, "knowledge_evidence_digest_missing"
            selection = selection_from_mapping({
                key: value for key, value in evidence.items() if key != "history"
            })
            if not selection.text or not selection.records:
                return False, "knowledge_evidence_unreadable"
            snapshot = current_history_snapshot()
            if snapshot is None:
                return False, "knowledge_reader_authority_unavailable"
            archive = HistoryReplyArchiveAdapter(HistoryQueries(snapshot))
            messages = []
            source_ids = tuple(getattr(admission, "source_event_ids", ()))
            channel = str(getattr(admission, "channel", ""))
            chat_id = str(getattr(admission, "chat_id", ""))
            for source_id in source_ids:
                row = archive.row(channel, chat_id, source_id)
                if row is None:
                    return False, "knowledge_sources_changed"
                messages.append({"event_id": source_id, "sender_id": row["sender_id"]})
            readers = history_participation_readers(
                admission, {"messages": messages}, knowledge=knowledge
            )
            if not isinstance(readers, ParticipationKnowledgeReaders):
                return False, "knowledge_reader_authority_changed"
            ParticipationKnowledgeSelector(knowledge=knowledge).revalidate_durable_for_readers(
                selection, readers=readers
            )
        except HistoryPaused:
            raise
        except Exception:  # noqa: BLE001 - no draft may outlive uncheckable evidence
            return False, "knowledge_changed_or_unavailable"
        return True, "allow"

    return validate


def _global_pause_reason(policy_adapter: object, channel: str, chat_id: str) -> str | None:
    """The owner's global response fence reason from the existing pause read API.

    Fail-closed: when the pause state cannot be read, the caller must treat the
    transport as fenced rather than deliver into an unproven window.
    """
    probe = getattr(policy_adapter, "participation_pause_reason", None)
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
    return reason if reason == "paused_global" else None


def build_effect_router(
    config: "Config",
    policy_adapter: "EnginePolicyAdapter | None",
    store: "ProcessingStore | None",
    bus: MessageBus,
    security: object | None = None,
    threads: object | None = None,
    participation_ledger: object | None = None,
    knowledge_decision_validator: object | None = None,
):
    """Effect gateway plus transport executor for the new mode.

    Returns ``None`` while the new mode is disabled, so every producer keeps its legacy
    path and no second sender exists for the same turn.
    """
    if store is None or policy_adapter is None or not config.processing.enabled:
        return None

    from yeoman_gateway.consciousness.log import DELIVERY_RESERVATION_TTL_MS
    from yeoman_gateway.processing.dispatch import BusEffectExecutor, IntentEffectRouter
    from yeoman_gateway.processing.effects import EffectGateway
    from yeoman_gateway.processing.participation_runtime import (
        ParticipationAuthorizationRequest,
        ParticipationEffectAuthorizer,
    )
    from yeoman_gateway.processing.policy import (
        AdapterSnapshotProvider,
        PolicyCapabilityResolver,
        SnapshotEffectAuthorizer,
    )

    snapshots = AdapterSnapshotProvider(policy_adapter)
    participation_checker = ParticipationEffectAuthorizer()

    def _participation_request(envelope: object, admission: object):
        current = policy_adapter.current_activation(
            str(getattr(getattr(envelope, "target", None), "channel", "")),
            str(getattr(getattr(envelope, "target", None), "chat_id", "")),
        )
        channel = str(getattr(admission, "channel", "") or "")
        chat_id = str(getattr(admission, "chat_id", "") or "")
        effect_id = str(getattr(envelope, "effect_id", "") or "")
        row_reader = getattr(participation_ledger, "_delivery_row_for_effect", None)
        reservation = row_reader(effect_id) if callable(row_reader) else None
        reservation_matches = bool(
            reservation is not None
            and str(reservation.get("proposal_id") or "")
            == str(getattr(admission, "opportunity_id", "") or "")
        )

        source_ids = tuple(str(item) for item in getattr(admission, "source_event_ids", ()))
        pairs = getattr(admission, "source_principals", ())
        expected_senders = {
            str(item[0]): str(item[1])
            for item in pairs
            if isinstance(item, (tuple, list)) and len(item) == 2
        }
        current_senders: dict[str, str] = {}
        from yeoman_gateway.history.context import current_history_snapshot
        history_snapshot = current_history_snapshot()
        if history_snapshot is not None:
                from yeoman_gateway.adapters.reply_archive_history import HistoryReplyArchiveAdapter
                from yeoman_gateway.history.queries import HistoryQueries
                archive = HistoryReplyArchiveAdapter(HistoryQueries(history_snapshot))
                for source_id in source_ids:
                    row = archive.row(channel, chat_id, source_id)
                    if row is not None and row['sender_id']:
                        current_senders[source_id] = str(row['sender_id'])
        exact_sources = bool(
            source_ids
            and len(expected_senders) == len(source_ids)
            and set(expected_senders) == set(source_ids)
            and current_senders == expected_senders
        )

        engine = policy_adapter.policy_engine()
        try:
            effective = engine.resolve_policy(channel, chat_id) if engine is not None else None
        except Exception:
            effective = None
        principals_allowed = bool(
            exact_sources
            and engine is not None
            and all(
                participant_is_allowed(
                    engine=engine,
                    channel=channel,
                    chat_id=chat_id,
                    sender=sender,
                )
                for sender in expected_senders.values()
            )
        )
        current_policy = policy_adapter.policy_snapshot()
        policy_matches = bool(
            current is not None
            and str(getattr(admission, "policy_version", "") or "")
            == str(getattr(current, "policy_version", "") or "")
            and str(getattr(admission, "policy_hash", "") or "")
            == str(getattr(current_policy, "policy_hash", "") or "")
        )
        arbitration_matches = bool(
            hasattr(store, "arbitration_revision")
            and int(store.arbitration_revision(channel, chat_id))
            == int(getattr(admission, "arbitration_revision", -1))
        )

        action = str(getattr(admission, "action", "") or "")
        intent = str(getattr(admission, "intent", "") or "")
        contribution = str(getattr(admission, "contribution_type", "") or "")
        reply_actions = config.processing.reply_actions or {}
        reply_action = str(
            reply_actions.get(f"{channel}:{chat_id}", "answer")
            if isinstance(reply_actions, Mapping)
            else "answer"
        ).strip().lower()
        current_rights = False
        if current is not None and effective is not None:
            participation = current.participation
            current_daily_cap = (
                effective.spontaneity_daily_cap
                if effective.spontaneity_daily_cap is not None
                else int(config.consciousness.default_daily_cap)
            )
            if effective.spontaneity_allowed_actions is not None:
                permitted_contributions = set(effective.spontaneity_allowed_actions)
            else:
                from yeoman_gateway.consciousness.tools import (
                    DEFAULT_BALANCED_ACTIONS,
                    DEFAULT_HELPFUL_ACTIONS,
                    DEFAULT_PERMISSIVE_ACTIONS,
                )

                permitted_contributions = set(
                    DEFAULT_PERMISSIVE_ACTIONS
                    if effective.spontaneity_profile == "permissive"
                    else DEFAULT_BALANCED_ACTIONS
                    if effective.spontaneity_profile == "balanced"
                    else DEFAULT_HELPFUL_ACTIONS
                )
            quiet = False
            quiet_start = effective.spontaneity_quiet_hours_start
            quiet_end = effective.spontaneity_quiet_hours_end
            if quiet_start and quiet_end:
                try:
                    start_hour, start_minute = (int(part) for part in quiet_start.split(":"))
                    end_hour, end_minute = (int(part) for part in quiet_end.split(":"))
                    start = start_hour * 60 + start_minute
                    end = end_hour * 60 + end_minute
                    now = datetime.now(UTC)
                    minute = now.hour * 60 + now.minute
                    quiet = (
                        True
                        if start == end
                        else start <= minute < end
                        if start < end
                        else minute >= start or minute < end
                    )
                except (TypeError, ValueError):
                    quiet = True
            current_rights = bool(
                (
                    action == "react"
                    and reply_action in {"answer", "react"}
                    and participation.allow_reactions
                )
                or (
                    action in {"meme", "sticker"}
                    and reply_action == "answer"
                    and bool(getattr(participation, "auto_memes", False))
                )
                or (
                    action == "comment"
                    and reply_action == "answer"
                    and (
                        (
                            intent == "continue"
                            and participation.allow_continuation
                            and contribution in permitted_contributions
                        )
                        or (
                            intent == "initiate"
                            and participation.allow_initiation
                            and effective.spontaneity_enabled
                            and int(current_daily_cap or 0) > 0
                            and contribution in permitted_contributions
                            and not quiet
                            and (
                                effective.spontaneity_preview != "owner_dm"
                                or int(getattr(admission, "approval_revision", 0) or 0) > 0
                            )
                        )
                    )
                )
            )
        stale = True
        material_reader = getattr(participation_ledger, "material_for_opportunity", None)
        if callable(material_reader) and current is not None:
            try:
                pending, revision = material_reader(
                    channel,
                    chat_id,
                    None,
                    lane=str(getattr(current, "lane", "production")),
                )
                stale = bool(
                    pending
                    and int(revision) > int(getattr(admission, "observed_revision", 0) or 0)
                )
            except Exception:
                stale = True

        return ParticipationAuthorizationRequest(
            admission=admission,
            lane=str(getattr(current, "lane", "shadow") if current is not None else "shadow"),
            is_paused=policy_adapter.participation_pause_reason(channel, chat_id),
            is_shadow=bool(getattr(current, "shadow", True)),
            feature_enabled=bool(
                getattr(current, "enabled", False)
                and getattr(current, "valid", False)
            ),
            opted_in=bool(getattr(current, "opted_in", False)),
            current_epoch=int(getattr(current, "activation_epoch", -1)),
            source_authorized=bool(
                exact_sources
                and policy_matches
                and arbitration_matches
                and reservation_matches
                and current_rights
                and not stale
                and effective is not None
                and str(effective.when_to_reply_mode) != "off"
            ),
            source_principals_authorized=principals_allowed,
            effect_id=effect_id,
            reservation_state=(
                str(reservation.get("attempt_state") or "") if reservation is not None else None
            ),
            payload_hash=str(getattr(envelope, "payload_hash", "") or ""),
            expected_payload_hash=str(getattr(admission, "payload_hash", "") or ""),
        )

    def _reservation_pre_dispatch(envelope: object) -> tuple[bool, str]:
        row_reader = getattr(participation_ledger, "_delivery_row_for_effect", None)
        reservation = (
            row_reader(str(getattr(envelope, "effect_id", "")))
            if callable(row_reader)
            else None
        )
        if reservation is not None and int(time.time() * 1000) >= (
            int(reservation["created_at_ms"]) + DELIVERY_RESERVATION_TTL_MS
        ):
            return False, "reservation_expired"
        return True, "allow"

    def _participation_pre_dispatch(envelope: object) -> tuple[bool, str]:
        admission_id = str(getattr(envelope, "admission_id", "") or "")
        admission = store.get_participation_admission(admission_id) if admission_id else None
        if admission is None:
            return False, "participation_admission_missing"
        # A knowledge-backed approval must still be true at the transport boundary. The
        # check is bound to this exact admission: no selection state is cached between
        # effects. Missing evidence means the draft was never knowledge-backed; evidence
        # with no validator configured is an unverifiable approval and fails closed.
        from yeoman_gateway.history.context import validate_history_evidence
        from yeoman_gateway.history.live import HistoryPaused
        try:
            evidence = getattr(admission, "knowledge_evidence", None)
            if getattr(admission, "knowledge_evidence_digest", "") and knowledge_decision_validator is None:
                return False, "knowledge_approval_revalidation_unavailable"
            if not validate_history_evidence(evidence):
                return False, 'history_sources_changed'
            if evidence is not None or knowledge_decision_validator is not None:
                if knowledge_decision_validator is None and isinstance(evidence, Mapping) and set(evidence) == {'history'}:
                    pass
                elif knowledge_decision_validator is None:
                    return False, "knowledge_approval_revalidation_unavailable"
                if knowledge_decision_validator is not None:
                    allowed, reason = knowledge_decision_validator(admission)
                    if not allowed:
                        return False, f"knowledge_approval_{reason}"
        except HistoryPaused:
            raise
        except Exception:  # noqa: BLE001 - an escaping check must never send
            return False, "knowledge_approval_revalidation_unavailable"
        try:
            return participation_checker.check(_participation_request(envelope, admission))
        except Exception as exc:
            return False, f"participation_check_failed:{type(exc).__name__}"

    authorizer = SnapshotEffectAuthorizer(
        snapshots=snapshots,
        capabilities=PolicyCapabilityResolver(
            engine_provider=policy_adapter.policy_engine,
            known_tools=lambda: set(policy_adapter.known_tools),
        ),
        turn_lookup=getattr(threads, "turn_lookup", None),
        admission_loader=store.get_participation_admission,
        participation_authorizer=participation_checker,
        participation_request_builder=_participation_request,
    )
    def _global_pause_pre_dispatch(envelope: object) -> tuple[bool, str]:
        """The owner's global pause, checked for every effect origin before dispatch."""
        target = getattr(envelope, "target", None)
        reason = _global_pause_reason(
            policy_adapter,
            str(getattr(target, "channel", "") or ""),
            str(getattr(target, "chat_id", "") or ""),
        )
        if reason is None:
            return True, "unpaused"
        return False, reason

    executor = BusEffectExecutor(
        bus=bus,
        mark_provenance=True,
        security=security,
        security_block_message=config.security.block_user_message,
        participation_pre_dispatch=_participation_pre_dispatch,
        reservation_pre_dispatch=_reservation_pre_dispatch,
        pause_pre_dispatch=_global_pause_pre_dispatch,
    )
    gateway = EffectGateway(
        store,
        authorizer=authorizer,
        executor=executor,
    )
    return IntentEffectRouter(
        gateway=gateway,
        config=config,
        turn_provider=getattr(threads, "active_turn", None),
        participation_ledger=participation_ledger,
    )


def _validate_history_readiness(config: "Config") -> None:
    """Validate the prepared replacement set and durable handover before writers exist."""
    import json
    import sqlite3

    from yeoman_gateway.adapters.reply_archive_history import HistoryReplyArchiveAdapter
    from yeoman_gateway.agent.tools.history_read import HistoryReadTool
    from yeoman_gateway.history.export import SecondaryArchive
    from yeoman_gateway.history.live import HistoryPaused
    from yeoman_gateway.history.queries import HistoryQueries
    from yeoman_gateway.knowledge._history_capture import (
        HistoryCaptureProducer,
        HistoryCaptureWorker,
    )
    from yeoman_gateway.knowledge._history_identity import HistoryIdentityEngine

    adapters = (HistoryReplyArchiveAdapter, HistoryQueries, HistoryReadTool, SecondaryArchive,
                HistoryIdentityEngine, HistoryCaptureProducer, HistoryCaptureWorker)
    if not all(callable(a) for a in adapters):
        raise HistoryPaused("writer_retirement_replacements_required")
    if config.knowledge.enabled is not True:
        raise HistoryPaused("writer_retirement_knowledge_required")
    path = config.knowledge.resolved_db_path.resolve()
    connection = None
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        version = connection.execute("SELECT value FROM knowledge_meta WHERE key='schema_version'").fetchone()
        row = connection.execute("SELECT value_json FROM knowledge_history_capture_state WHERE key='handover'").fetchone()
        receipt = json.loads(row[0]) if row else None
        if (version != ('3',) or not isinstance(receipt, dict) or receipt.get('version') != 1
                or type(receipt.get('generation')) is not int or receipt['generation'] < 1
                or not all(isinstance(receipt.get(key), list) for key in ('sources', 'pending', 'processed', 'legacy_boundary'))
                or len(receipt['legacy_boundary']) != 2):
            raise HistoryPaused("writer_retirement_handover_required")
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        raise HistoryPaused("writer_retirement_handover_required") from exc
    finally:
        if connection is not None:
            connection.close()


def _build_video_understanding(
    config: "Config",
    provider_factory: Any,
    model_router: Any,
    transcriber: Any,
) -> "VideoUnderstanding | None":
    """One video service for every channel and the video_understand tool."""
    video_cfg = config.tools.video
    if not video_cfg.enabled:
        return None
    from yeoman_gateway.media.video_understanding import VideoUnderstanding

    return VideoUnderstanding(
        describer=VisionDescriber(provider_factory, model_router),
        router=model_router,
        transcriber=transcriber,
        cookies_file=video_cfg.cookies_file or None,
        max_url_duration_s=video_cfg.max_url_duration_seconds,
        max_download_bytes=video_cfg.max_download_mb * 1024 * 1024,
        max_describe_bytes=config.channels.whatsapp.media.max_video_bytes_mb * 1024 * 1024,
    )


CLI_AGENT_TOOLS = frozenset({
    "read_file", "write_file", "edit_file", "list_dir", "exec", "ops",
    "web_search", "web_fetch", "web_map", "web_crawl", "deep_research",
    "market_quote", "market_intelligence", "youtube_transcript", "video_understand", "browse",
    "spawn_subagent_sync", "fact_check", "recall_conversation",
})


def build_gateway_runtime(
    *,
    config: "Config",
    provider: "LLMProvider",
    policy_engine: "PolicyEngine | None",
    policy_path: "Path | None",
    workspace: "Path",
    bus: MessageBus,
) -> GatewayRuntime:
    """Compose full gateway runtime around vNext orchestrator."""

    _validate_history_readiness(config)

    from yeoman_shared.utils.helpers import get_operational_data_path, get_operational_store_path

    speakup_path = get_operational_store_path("speakups")
    processing_path = _processing_store_path(config)
    pending_participation_recovery = _has_pending_participation_recovery(
        speakup_path=speakup_path, processing_path=processing_path
    )
    processing_store = build_processing_store(
        config,
        recover_pending=(pending_participation_recovery and processing_path.is_file()),
    )
    participation_enabled = bool(
        config.processing.enabled
        and getattr(getattr(config.processing, "participation", None), "enabled", False)
    )
    social_runtime_enabled = policy_engine is not None and participation_enabled
    speakup_log = None
    speakup_approval_store = None
    activation_tracker = None
    if (
        social_runtime_enabled
        or (pending_participation_recovery and speakup_path.is_file())
    ):
        from yeoman_gateway.consciousness.log import SpeakupLog
        from yeoman_gateway.consciousness.participation_runtime import (
            ActivationEpochTracker,
        )

        speakup_log = SpeakupLog(speakup_path)
        if participation_enabled:
            activation_tracker = ActivationEpochTracker(store=speakup_log)
        if participation_enabled:
            from yeoman_gateway.consciousness.approval import SpeakupApprovalStore

            speakup_approval_store = SpeakupApprovalStore(
                get_operational_store_path("pending_approvals")
            )

    session_manager = SessionManager(workspace)
    model_router = ModelRouter(config.models)
    media_storage = MediaStorage(
        incoming_dir=config.channels.whatsapp.media.incoming_path,
        outgoing_dir=config.channels.whatsapp.media.outgoing_path,
    )
    provider_factory = ProviderFactory(config=config)
    document_cache = DocumentCache(get_operational_store_path("document_cache"))
    lazy_vision = (
        VisionDescriber(provider_factory, model_router)
        if config.channels.whatsapp.media.ocr_images
        else None
    )
    document_processor = DocumentProcessor(
        cache=document_cache,
        model_router=model_router,
        vision_describer=lazy_vision,
        max_document_bytes=config.channels.whatsapp.media.max_document_bytes_mb * 1024 * 1024,
        max_image_bytes=config.channels.whatsapp.media.max_image_bytes_mb * 1024 * 1024,
        max_pdf_pages=config.channels.whatsapp.media.max_document_text_pages,
        max_prompt_chars=config.channels.whatsapp.media.max_document_prompt_chars,
    )
    lazy_media_resolver = LazyMediaResolver(
        cache=document_cache,
        processor=document_processor,
        max_prompt_chars=config.channels.whatsapp.media.max_document_prompt_chars,
    )

    meme_service = _build_meme_service(config, model_router, provider_factory)

    assistant_model = config.agents.defaults.model
    try:
        assistant_profile = model_router.resolve("assistant.reply")
        if assistant_profile.model:
            assistant_model = assistant_profile.model
    except KeyError:
        pass

    telemetry = InMemoryTelemetry()
    restrict_to_workspace, exec_config = _resolve_security_tool_settings(config)
    security = SecurityEngine(config.security) if config.security.enabled else NoopSecurity()

    # Optional LLM-based input classifier (second defence layer).
    security_classifier = None
    if config.security.enabled and config.security.stages.input:
        try:
            from yeoman_gateway.security.classifier import InputClassifier

            security_classifier = InputClassifier(config=config)
        except Exception as exc:
            logger.warning("security classifier disabled: {}", exc)


    # The validated schema-3 Knowledge store is required for projected history.
    from yeoman_gateway.knowledge import open_knowledge_store, workspace_id_for
    from yeoman_gateway.knowledge.runtime import (
        RuntimeKnowledgePolicy,
        RuntimeKnowledgeSources,
    )

    knowledge_policy = RuntimeKnowledgePolicy(
        engine=policy_engine.policy if policy_engine else None,
        admin_principals=frozenset(
            getattr(policy_engine.policy, "admin_principals", frozenset())
            if policy_engine
            else frozenset()
        ),
        capture_actors=frozenset(),
    )
    people = PeopleResolver(people_db_path(create=False))
    knowledge_sources = RuntimeKnowledgeSources(processing_store=processing_store)
    try:
        knowledge_service = open_knowledge_store(
            config.knowledge.resolved_db_path,
            workspace_id=workspace_id_for(workspace),
            source_authority=knowledge_sources,
            policy_authority=knowledge_policy,
            people=people,
            legacy_sources=tuple(
                item
                for item in (
                    config.knowledge.resolved_legacy_memory_paths
                    + config.knowledge.resolved_legacy_contacts_paths
                )
            ),
        )
    except Exception as exc:
        # Fail closed: never silently fall back to a second, unprotected store.
        logger.error("person knowledge unavailable: {}", exc)
        raise
    if knowledge_service is not None:
        knowledge_service._retrieval.owner_lookup_all_chats = bool(config.knowledge.owner_lookup_all_chats)

    knowledge_embeddings = None
    if config.memory.embedding.enabled:
        from yeoman_gateway.knowledge._embeddings import KnowledgeEmbedder
        try:
            knowledge_embeddings = knowledge_service.configure_embeddings(KnowledgeEmbedder(config))
        except Exception:
            logger.warning("knowledge embeddings reason=route_unavailable")

    cron_store_path = get_operational_store_path("cron")
    cron = CronService(cron_store_path, sessions_dir=get_operational_data_path() / "inbound")
    private_handoffs = PrivateHandoffStore(get_operational_data_path() / "policy" / "private_handoffs.json")

    # Create policy adapter first so we can use it for owner_alert_resolver
    policy_adapter = EnginePolicyAdapter(
        engine=policy_engine,
        known_tools=set(),  # Will be updated after responder is created
        policy_path=policy_path,
        session_manager=session_manager,
        processing_store=processing_store,
        private_handoff_store=private_handoffs,
        workspace=workspace,
        processing_config=config.processing,
        models_config=config.models,
        activation_tracker=activation_tracker,
    )
    if activation_tracker is not None:
        activation_tracker.refresh_activation_sync()

    # One registry per process: the admin middleware registers the acknowledgement of an
    # applied owner control and every transport claims the same single-use token, so the
    # owner can still see "/stop all" applied while the response fence is up.
    control_acknowledgements = OwnerControlAcknowledgements()

    def _is_globally_paused(channel: str, chat_id: str = "") -> str | None:
        """The owner's global response fence reason, or ``None``.

        Reuses the existing participation-pause read API and keeps only its global
        member: chat-scoped pauses are an admission concern and are deliberately not
        promoted into a transport fence here.
        """
        return _global_pause_reason(policy_adapter, channel, chat_id)

    from yeoman_gateway.processing.quota import CapabilityQuotaGovernance

    quota_governance = CapabilityQuotaGovernance(
        store=processing_store,
        policy_provider=policy_adapter,
    )
    file_access_resolver = build_file_access_resolver(
        workspace=workspace,
        policy=policy_engine.policy if policy_engine is not None else None,
    )
    a2a_registry = A2AWorkerRegistry.from_config(config.tools.a2a)
    if a2a_registry is not None:
        logger.info("A2A worker tools enabled: {}", ", ".join(a2a_registry.names))

    openai_compat = resolve_openai_compatible_credentials(config)
    elevenlabs = config.providers.elevenlabs
    openrouter = config.providers.openrouter
    fish_api_key = os.environ.get("FISH_API_KEY") or ""
    tts = TTSSynthesizer(
        openai_api_key=openai_compat.api_key if openai_compat else None,
        openai_api_base=openai_compat.api_base if openai_compat else None,
        openai_extra_headers=openai_compat.extra_headers if openai_compat else None,
        elevenlabs_api_key=elevenlabs.api_key or None,
        elevenlabs_api_base=elevenlabs.api_base,
        elevenlabs_extra_headers=elevenlabs.extra_headers,
        elevenlabs_default_voice_id=elevenlabs.voice_id,
        elevenlabs_default_model_id=elevenlabs.model_id,
        openrouter_api_key=openrouter.api_key or None,
        openrouter_api_base=openrouter.api_base,
        openrouter_extra_headers=openrouter.extra_headers,
        fish_api_key=fish_api_key or None,
        fish_default_voice_id="71c095ed4c03459fb98500db63b88fbe",
        max_concurrency=config.channels.whatsapp.media.max_tts_concurrency,
    )
    from yeoman_gateway.media.voice_script import build_voice_script_writer

    tts.script_writer = build_voice_script_writer(config, workspace)

    # CalDAV service — enabled when iCloud credentials are in env
    _caldav_service = None
    _caldav_user = os.environ.get("ICLOUD_CALDAV_USERNAME")
    _caldav_pass = os.environ.get("ICLOUD_CALDAV_APP_PASSWORD")
    if _caldav_user and _caldav_pass:
        from yeoman_gateway.caldav.service import CalDAVService

        _caldav_service = CalDAVService(_caldav_user, _caldav_pass)
        logger.info("CalDAV service enabled for {}", _caldav_user)

    thread_registry = build_thread_registry(config, processing_store)
    # Proven audience registration for observations.  It is independent of the promotion
    # switch: observing and proving is one decision, promoting is a later one.
    observed_sources = (
        ObservedSourceRegistrar(
            knowledge=knowledge_service,
            processing=processing_store,
        )
        if processing_store is not None
        else None
    )
    processing_gate = build_processing_gate(
        config,
        policy_adapter,
        processing_store,
        thread_registry,
        source_registrar=observed_sources,
    )
    # The same live history proof check guards owner approval and pre-dispatch.
    knowledge_decision_validator = build_participation_decision_validator(knowledge=knowledge_service)
    effect_router = build_effect_router(
        config,
        policy_adapter,
        processing_store,
        bus,
        security=security,
        threads=thread_registry,
        participation_ledger=speakup_log,
        knowledge_decision_validator=knowledge_decision_validator,
    )
    if effect_router is not None:
        from yeoman_gateway.processing.dispatch import managed_outbound_guard

        bus.set_managed_outbound_guard(
            managed_outbound_guard(
                effect_router, acknowledgements=control_acknowledgements
            )
        )

    # The reaction vocabulary is an owner decision, so the effective list is named once at
    # startup: an emoji missing from it is silently unsendable, and that must be visible.
    logger.info(
        "reaction_emojis count={} allowed={}",
        len(config.processing.reaction_emojis),
        " ".join(config.processing.reaction_emojis) or "-",
    )
    service_effects = (
        ServiceEffectProducer(router=effect_router, bus=bus)
        if effect_router is not None
        else None
    )
    from yeoman_gateway.group_decisions.store import GroupDecisionStore
    from yeoman_gateway.group_decisions.sweeper import DecisionSweeper

    # One store for the decisions tool and its due-nudge sweep; opened on first use.
    group_decisions = GroupDecisionStore()
    decision_sweeper = DecisionSweeper(group_decisions, service_effects=service_effects, bus=bus)
    from yeoman_gateway.history.export import SecondaryArchive
    secondary_inbound_archive = SecondaryArchive()
    consciousness_tools = None
    if social_runtime_enabled and speakup_log is not None:
        from yeoman_gateway.consciousness.tools import ConsciousnessTools

        assert policy_engine is not None
        consciousness_tools = ConsciousnessTools(
            config=config,
            policy_engine=policy_engine,
            bus=bus,
            log=speakup_log,
            inbound_archive=secondary_inbound_archive,
            security=security,
            approval_store=speakup_approval_store,
            service_effects=service_effects,
            activation_provider=getattr(policy_adapter, "current_activation", None),
        )

    participation_receipt_reconciler, project_participation_receipts = (
        _build_participation_receipt_projection(
            config,
            log=speakup_log,
            store=processing_store,
            inbound_archive=secondary_inbound_archive,
            recover_pending=pending_participation_recovery,
        )
    )

    youtube_asr = ASRTranscriber(
        groq_api_key=config.providers.groq.api_key or None,
        openai_api_key=openai_compat.api_key if openai_compat else None,
        openai_api_base=openai_compat.api_base if openai_compat else None,
        openai_extra_headers=openai_compat.extra_headers if openai_compat else None,
        max_concurrency=1,
    )

    async def _youtube_audio_transcriber(audio_path: Path) -> str | None:
        # Same ASR route as voice notes, with room for a long video.
        profile = model_router.resolve("asr.transcribe_audio")
        profile = replace(profile, timeout_ms=max(profile.timeout_ms or 0, 300_000))
        result = await youtube_asr.transcribe(audio_path, profile)
        return result.text if result else None

    video_understanding = _build_video_understanding(
        config, provider_factory, model_router, youtube_asr
    )

    responder = LLMResponder(
        provider=provider,
        workspace=workspace,
        bus=bus,
        model=assistant_model,
        subagent_model=config.agents.defaults.subagent_model,
        max_iterations=config.agents.defaults.max_tool_iterations,
        tavily_api_key=config.tools.web.search.tavily_api_key or None,
        web_config=config.tools.web,
        exec_config=exec_config,
        restrict_to_workspace=restrict_to_workspace,
        session_manager=session_manager,
        effect_router=effect_router,
        a2a_delivery=service_effects,
        processing_store=processing_store,
        knowledge=knowledge_service,
        people=people,
        knowledge_sources=knowledge_sources,
        group_reply_recall=config.knowledge.group_reply_recall == "on",
        chat_knowledge_recall=lambda channel, chat_id: bool(
            policy_adapter.policy_engine().resolve_policy(channel, chat_id).knowledge_recall
        ),
        telemetry=telemetry,
        security=security,
        cron_service=cron,
        group_decisions=group_decisions,
        caldav_service=_caldav_service,
        owner_alert_resolver=policy_adapter.owner_recipients,
        file_access_resolver=file_access_resolver,
        group_resolver=policy_adapter.resolve_whatsapp_group,
        model_router=model_router,
        routed_provider_factory=provider_factory.create_chat_provider,
        service_effects=service_effects,
        tts=tts,
        whatsapp_tts_outgoing_dir=config.channels.whatsapp.media.outgoing_path,
        private_handoff_store=private_handoffs,
        a2a_registry=a2a_registry,
        quota_governance=quota_governance,
        lazy_media_resolver=lazy_media_resolver,
        meme_service=meme_service,
        youtube_audio_transcriber=_youtube_audio_transcriber,
        video_understanding=video_understanding,
        whatsapp_session_history_limit=config.channels.whatsapp.session_history_limit,
        whatsapp_session_history_limit_group=config.channels.whatsapp.session_history_limit_group,
    )
    from yeoman_gateway.knowledge import world_facts
    world_facts.worker = None
    world_facts.existing_facts = None
    if knowledge_service is not None and knowledge_service._store.query_one(
        "SELECT 1 FROM sqlite_master WHERE name='knowledge_world_facts'"
    ):
        world_facts.existing_facts = world_facts.WorldFacts(knowledge_service._store)
    if config.knowledge.verified_findings == "on" and knowledge_service is not None:
        from yeoman_gateway.knowledge import world_facts
        from yeoman_gateway.knowledge._capture_worker import StatementExtractor
        route = ("knowledge.verified_extract" if config.models.routes.get("knowledge.verified_extract")
                 else "memory.capture.extract")
        extractor = StatementExtractor(config=config, route_key=route)
        world_facts.worker = world_facts.VerifiedWorker(
            world_facts.WorldFacts(knowledge_service._store),
            extractor._provider, extractor._model,
            threshold=config.knowledge.verified_findings_min_confidence,
            queue_size=config.knowledge.verified_findings_queue_size,
            deadline=config.knowledge.verified_findings_deadline_seconds,
        )
    from yeoman_gateway.reception.stance import StanceBounds, StanceNotesReader

    def _live_reception_tuning(channel: str, chat_id: str) -> bool:
        current = policy_adapter.policy_engine()
        checker = getattr(current, "reception_tuning_enabled", None)
        return bool(checker(channel, chat_id)) if callable(checker) else False

    direct_stance_reader = (
        StanceNotesReader(
            knowledge=knowledge_service,
            tuning=_live_reception_tuning,
            bounds=lambda: StanceBounds.from_config(config),
            moments=build_moments_reader(),
        )
        if knowledge_service is not None
        else None
    )
    responder.set_reception_tuning(
        tuning=_live_reception_tuning, stance_reader=direct_stance_reader,
    )
    if policy_engine is not None:
        policy_engine.validate(policy_validation_tools(set(responder.tool_names)))

    if effect_router is not None:
        # The new mode must not keep uncontained write capabilities as a bypass.
        disable_non_migrated_tools(responder.tools)

    # Wire /voice command callback: reuses the send_voice tool.
    async def _voice_send_callback(
        content: str,
        chat_id: str,
        source_chat_id: str,
        principal: str,
    ) -> str:
        return await responder.execute_delivery(
            tool_name="send_voice",
            channel="whatsapp",
            chat_id=chat_id,
            text=content,
            session_key=f"whatsapp:{source_chat_id}",
            # /voice is an owner admin command with no conversation turn behind it: the
            # effect goes out as the admin service, like other admin sends.
            principal=SERVICE_PRINCIPALS["admin"],
            is_owner=True,
            voice="71c095ed4c03459fb98500db63b88fbe",
        )

    policy_adapter.set_voice_send_callback(_voice_send_callback)

    # Wire admin notify callback: sends text to a given channel+chat.
    async def _admin_notify(channel: str, chat_id: str, text: str) -> None:
        if service_effects is not None:
            await service_effects.send(
                source="admin",
                operation_ref=f"admin:{channel}:{chat_id}:{canonical_hash(text)[:12]}",
                channel=channel,
                chat_id=chat_id,
                content=text,
                capability="send_text",
            )
            return
        await bus.publish_outbound(OutboundMessage(channel=channel, chat_id=chat_id, content=text))

    policy_adapter.set_admin_notify_callback(_admin_notify)

    # Update policy adapter with actual tool names
    policy_adapter._known_tools = policy_validation_tools(set(responder.tool_names))
    admin_command_handler = getattr(policy_adapter, "route_admin_command", None)
    if admin_command_handler is None:
        admin_command_handler = getattr(policy_adapter, "maybe_handle_admin_command", None)

    signal_invalidator: SignalInvalidator | None = None
    if processing_store is not None and config.processing.enabled:
        signal_invalidator = SignalInvalidator(
            store=processing_store,
            actors=thread_registry,
            statements=knowledge_service,
        )
    channels = ChannelManager(
        config,
        bus,
        session_manager=session_manager,
        model_router=model_router,
        media_storage=media_storage,
        provider_factory=provider_factory,
        document_cache=document_cache,
        processing_gate=processing_gate,
        processing_signals=(
            SignalJournalSink(
                processing_store,
                sources=observed_sources,
                statements=knowledge_service,
                invalidator=signal_invalidator,
            )
            if processing_store is not None
            else None
        ),
        reaction_action=_build_reaction_action(config, effect_router, processing_store),
        ambient_judge=_build_ambient_judge(config),
        video_understanding=video_understanding,
    )
    document_processor.raw_archive = channels.raw_archive
    vision_alert = _build_vision_failure_alert(policy_adapter.owner_recipients, _admin_notify)
    whatsapp_channel = channels.get_channel("whatsapp")
    for describer in (
        lazy_vision,
        getattr(whatsapp_channel, "_vision_describer", None),
        video_understanding.describer if video_understanding is not None else None,
    ):
        if describer is not None:
            describer.failure_listener = vision_alert

    typing_adapter = ChannelManagerTypingAdapter(channels)
    # The poll tool posts through the channel manager, so the owner's global pause applies.
    responder.set_poll_sender(channels.send_poll_now)
    responder.set_poll_results(channels.lookup_poll_results_now)

    if effect_router is not None:
        # Approved effects go straight to the channel transport, so a successful send is
        # a real receipt instead of a queue guess (spec R07).
        effect_router.set_direct_transport(channels.send_now, channels.send_reaction_now)

    # The owner's global pause is authoritative at the transport boundary itself, so the
    # queued dispatcher and the direct effect transport cannot diverge.
    channels.set_global_pause_probe(_is_globally_paused)
    channels.set_control_acknowledgements(control_acknowledgements)

    # Wire recording indicator: responder switches presence to mic icon during TTS
    async def _recording_notifier(channel: str, chat_id: str) -> None:
        await channels.set_recording(channel, chat_id)

    responder._recording_notifier = _recording_notifier

    from yeoman_gateway.cron.workflow_chain import build_chained_prompt, is_chain_failure
    from yeoman_gateway.cron.workflow_state import PendingApproval, WorkflowState

    workflow_state = WorkflowState(
        store_path=Path(workspace) / "data" / "cron" / "pending_approvals.json"
    )

    async def _on_approval_expired(approval: PendingApproval) -> None:
        content = (
            f"Workflow approval expired: {approval.approval_id}. "
            "Use /cron workflow_list to review."
        )
        if service_effects is not None:
            await service_effects.send(
                source="cron",
                operation_ref=f"approval-expired:{approval.approval_id}",
                channel=approval.channel,
                chat_id=approval.chat_id,
                content=content,
            )
            return
        await bus.publish_outbound(OutboundMessage(
            channel=approval.channel,
            chat_id=approval.chat_id,
            content=content,
        ))

    cron._workflow_state = workflow_state
    cron._on_approval_expired = _on_approval_expired

    async def _handle_approved_job(approval: PendingApproval) -> None:
        from uuid import uuid4
        next_job = cron.get_job(approval.next_job_id)
        if not next_job:
            logger.warning("Approved job {} not found", approval.next_job_id)
            return
        run_id = uuid4().hex[:8]
        prompt = build_chained_prompt(
            approval.previous_output, next_job.payload.message,
            input_from_previous=next_job.payload.input_from_previous,
        )
        next_job.payload.max_chain_depth = approval.remaining_depth
        response = await responder.process_direct(
            prompt, session_key=f"cron:{next_job.id}:{run_id}",
            channel=next_job.payload.channel or "cli",
            chat_id=next_job.payload.to or "direct",
            model_profile=next_job.payload.model_profile,
            is_owner=(not next_job.payload.deliver and not next_job.payload.to
                      and next_job.payload.channel in {None, "cli"}),
        )
        if next_job.payload.deliver and next_job.payload.to:
            delivery_channel = next_job.payload.channel or "cli"
            if service_effects is not None:
                await service_effects.send(
                    source="cron",
                    operation_ref=f"cron:{next_job.id}:{run_id}",
                    channel=delivery_channel,
                    chat_id=next_job.payload.to,
                    content=response or "",
                )
            else:
                await bus.publish_outbound(OutboundMessage(
                    channel=delivery_channel,
                    chat_id=next_job.payload.to, content=response or "",
                ))
        if next_job.payload.next_job_id and response and not is_chain_failure(response):
            await _handle_chain(next_job, response, run_id)

    opportunity_scheduler: object | None = None

    def _release_participation_chat(channel: str, chat_id: str) -> None:
        release = getattr(opportunity_scheduler, "release_chat", None)
        if callable(release):
            release(channel, chat_id)

    thread_responder = build_thread_responder(
        config,
        processing_store,
        thread_registry,
        responder,
        policy_adapter,
        effect_router,
        _release_participation_chat,
    )

    research_reports = build_a2a_research_store(config, processing_store)

    def _lookup_quoted_report(event: InboundEvent) -> str | None:
        if research_reports is None:
            return None
        requested_length = requested_report_length(event.content)
        if requested_length and event.reply_to_bot and event.reply_to_message_id:
            return research_reports.report_for_quote(
                processing_store,
                channel=event.channel,
                chat_id=event.chat_id,
                provider_message_id=event.reply_to_message_id,
                quoted_text=event.reply_to_text or "",
                length=requested_length,
            )
        from yeoman_gateway.agent.tools.a2a import _ticker
        from yeoman_gateway.policy.identity import canonical_user_id

        symbol = _ticker(event.content)
        user_id = canonical_user_id(event.channel, event.sender_id, event.raw_metadata)
        card = research_reports.cached_card(user_id, symbol)
        if card:
            return f"Gespeicherte TradingGuru-Analyse für {symbol} (maximal 24 Stunden alt; keine neue Marktabfrage):\n\n{card}"
        if research_reports.has_recent_report(user_id, symbol):
            return f"Eine Analyse zu {symbol} liegt bereits vor, aber kein eindeutiges Buy/Hold/Sell-Signal. Bitte frage im ursprünglichen Chat nach der Langfassung; ich starte hier keinen zweiten Auftrag."
        return None

    history_projector = build_history_projector(config, channels)
    if world_facts.worker is not None:
        verified_worker = world_facts.worker
        async def _publish_world_fact(fact: dict[str, Any], supersede: tuple[str, ...]) -> None:
            from yeoman_gateway.history.context import history_refreshed_turn
            from yeoman_gateway.history.queries import HistoryQueries
            async with history_refreshed_turn(history_projector) as snapshot:
                if fact['channel'] == 'whatsapp' and not world_facts.source_visible(
                    HistoryQueries(snapshot), fact['chat_id'], fact['origin_event_id']
                ):
                    verified_worker.facts.invalidate([fact['origin_event_id']])
                    logger.info('world_fact_write origin={} outcome=dropped:source_missing chat={}', fact['origin'], fact['chat_id'])
                    return
                verified_worker.facts.write(**fact, supersede=supersede)
        verified_worker.publisher = _publish_world_fact

    if channels.processing_signals is not None:
        channels.processing_signals._history_projector = history_projector
        channels.processing_signals._history_knowledge = knowledge_service
    if effect_router is not None:
        effect_router._gateway.set_history_scope(history_projector, knowledge_service)
    if consciousness_tools is not None:
        consciousness_tools._history_projector = history_projector
        consciousness_tools._history_knowledge = knowledge_service
        consciousness_tools.knowledge = knowledge_service
    from yeoman_gateway.agent.tools.history_read import HistoryReadTool
    responder.tools.register(HistoryReadTool(knowledge_service))
    responder._history_projector = history_projector
    responder._history_knowledge = knowledge_service
    from yeoman_gateway.channels.whatsapp import WhatsAppChannel
    whatsapp_channel = channels.get_channel("whatsapp")
    if isinstance(whatsapp_channel, WhatsAppChannel):
        whatsapp_channel._history_projector = history_projector
        whatsapp_channel._history_knowledge = knowledge_service

    orchestrator = Orchestrator(
        policy=policy_adapter,
        responder=thread_responder or responder,
        knowledge=knowledge_service,
        reply_context_window_limit=config.channels.whatsapp.reply_context_window_limit,
        reply_context_line_max_chars=config.channels.whatsapp.reply_context_line_max_chars,
        ambient_window_limit=config.channels.whatsapp.ambient_window_limit,
        typing_notifier=typing_adapter,
        reply_admission=(
            getattr(processing_gate, "admit_reply", None)
            if processing_gate is not None
            else None
        ),
        report_lookup=_lookup_quoted_report,
        security=security,
        security_classifier=security_classifier,
        security_block_message=config.security.block_user_message,
        policy_admin_handler=admin_command_handler,
        global_pause_probe=_is_globally_paused,
        control_acknowledgements=control_acknowledgements,
        model_router=model_router,
        tts=tts,
        whatsapp_tts_outgoing_dir=config.channels.whatsapp.media.outgoing_path,
        owner_alert_resolver=policy_adapter.owner_recipients,
        allowed_reaction_emojis=config.processing.reaction_emojis,
        workflow_state=workflow_state,
        approval_trigger=_handle_approved_job,
        bus=bus,
        speakup_approval_store=speakup_approval_store,
        speakup_log=speakup_log,
        speakup_tools=consciousness_tools,
        session_manager=session_manager,
        service_effects=service_effects,
        forward_target_resolver=policy_adapter.resolve_whatsapp_group,
        forward_source_lookup=channels.lookup_message,
        short_reply_reactor=_build_short_reply_reactor(
            config, processing_store, stance_reader=direct_stance_reader
        ),
    )

    def _choose_voice_phrase(job: CronJob, phrases: list[str]) -> str:
        recent = [str(v).strip() for v in job.payload.voice_recent_messages if str(v).strip()]
        available = [phrase for phrase in phrases if phrase not in set(recent)]
        pool = available or phrases
        return random.choice(pool) if job.payload.voice_random else pool[0]

    def _remember_voice_phrase(job: CronJob, content: str) -> None:
        text = str(content or "").strip()
        if not text:
            return
        recent = [str(v).strip() for v in job.payload.voice_recent_messages if str(v).strip()]
        recent = [value for value in recent if value != text]
        recent.append(text)
        job.payload.voice_recent_messages = recent[-8:]

    def _clean_generated_voice(text: str) -> str:
        cleaned = " ".join(line.strip() for line in str(text or "").splitlines() if line.strip())
        cleaned = cleaned.strip().strip('"').strip("'").strip()
        for prefix in ("Text:", "Voice:", "Nachricht:", "Sprachnachricht:"):
            if cleaned.lower().startswith(prefix.lower()):
                cleaned = cleaned[len(prefix):].strip()
        if len(cleaned) > 360:
            return ""
        return cleaned

    async def _generate_voice_phrase(
        job: CronJob,
        *,
        channel: str,
        chat_id: str,
        fallback_phrases: list[str],
    ) -> str:
        fallback = _choose_voice_phrase(job, fallback_phrases)
        if not job.payload.voice_generate:
            return fallback

        recent = [str(v).strip() for v in job.payload.voice_recent_messages if str(v).strip()]
        recent_block = "\n".join(f"- {value}" for value in recent[-8:]) or "- none"
        default_prompt = (
            "Write one fresh German WhatsApp voice-note line for Arvid in Finanzgruppe. "
            "It is a quiet weekly morning ritual, not a reply to the current chat. "
            "Make it lightly funny, concise, and natural. Max two short sentences. "
            "Do not ask a question. Do not use a visible label. Return only the line."
        )
        prompt = (
            f"{job.payload.voice_prompt or default_prompt}\n\n"
            "Avoid repeating or closely paraphrasing these previous weekly voice lines:\n"
            f"{recent_block}"
        )
        persona_text = None
        model_profile = job.payload.model_profile
        if policy_engine is not None:
            resolved = policy_engine.resolve_policy(channel, chat_id)
            persona_text = load_persona_text(resolved.persona_file, Path(workspace))
            model_profile = model_profile or resolved.model_profile

        try:
            generated = await responder.process_direct(
                prompt,
                session_key=f"cron:{job.id}:voice-generate:{int(time.time())}",
                channel=channel,
                chat_id=chat_id,
                allowed_tools=set(),
                persona_text=persona_text,
                is_owner=True,
                model_profile=model_profile,
            )
        except Exception as exc:
            logger.warning("Cron voice generation failed for {}: {}", job.id, exc)
            return fallback

        cleaned = _clean_generated_voice(generated)
        if not cleaned or cleaned in set(recent):
            return fallback
        return cleaned

    async def on_cron_job(job: CronJob) -> str | None:
        if job.payload.kind == "plain_text":
            # Fail closed: group-created text must never become an agent turn.
            raise RuntimeError("plain_text job reached the agent path")
        if job.payload.kind == "voice_broadcast":
            phrases = [str(v).strip() for v in list(job.payload.voice_messages) if str(v).strip()]
            if not phrases and str(job.payload.message or "").strip():
                phrases = [str(job.payload.message).strip()]
            if not phrases:
                raise ValueError("voice_broadcast job has no message candidates")

            voice_channel = str(job.payload.voice_channel or "").strip() or "whatsapp"
            if str(job.payload.voice_group or "").strip():
                if voice_channel != "whatsapp":
                    raise ValueError("voice_broadcast group targets require WhatsApp")
                chat_target, err = policy_adapter.resolve_whatsapp_group(
                    str(job.payload.voice_group).strip()
                )
                if err is not None or not chat_target:
                    raise ValueError(err or "failed to resolve voice_broadcast group")
            else:
                chat_target = (
                    str(job.payload.voice_chat_id or "").strip()
                    or str(job.payload.to or "").strip()
                )
                if not chat_target:
                    raise ValueError("voice_broadcast job has no target chat")

            from yeoman_gateway.history.context import history_knowledge_scope, history_turn
            async with history_turn(history_projector) as snapshot:
                with history_knowledge_scope(snapshot, knowledge_service):
                    quiet = evaluate_voice_quiet_gate(
                        payload=job.payload,
                        inbound_archive=secondary_inbound_archive,
                        channel=voice_channel,
                        chat_id=chat_target,
                        now=datetime.now(UTC).astimezone(),
                    )
            if quiet.status == "defer":
                retry_at_ms = quiet.retry_at_ms or int((time.time() + 1800) * 1000)
                raise CronJobDeferredError(quiet.reason, retry_at_ms=retry_at_ms)
            if quiet.status == "skip":
                raise CronJobSkippedError(quiet.reason)

            content = await _generate_voice_phrase(
                job,
                channel=voice_channel,
                chat_id=chat_target,
                fallback_phrases=phrases,
            )
            args: dict[str, object] = {"content": content}
            if job.payload.voice_verbatim:
                args["verbatim"] = True
            if job.payload.voice_name:
                args["voice"] = job.payload.voice_name
            if job.payload.voice_tts_route:
                args["tts_route"] = job.payload.voice_tts_route
            if job.payload.voice_max_sentences is not None:
                args["max_sentences"] = int(job.payload.voice_max_sentences)
            if job.payload.voice_max_chars is not None:
                args["max_chars"] = int(job.payload.voice_max_chars)

            args["channel"] = voice_channel
            if str(job.payload.voice_group or "").strip():
                args["group"] = str(job.payload.voice_group).strip()
            else:
                args["chat_id"] = chat_target

            from yeoman_gateway.processing.dispatch import CURRENT_PRINCIPAL

            # A scheduled voice note has no conversation turn: it is sent as the cron
            # service, the same principal as scheduled text deliveries.
            principal_token = CURRENT_PRINCIPAL.set(SERVICE_PRINCIPALS["cron"])
            try:
                result = await responder.tools.execute("send_voice", args)
            finally:
                CURRENT_PRINCIPAL.reset(principal_token)
            if str(result).startswith("Error:"):
                raise RuntimeError(str(result))
            _remember_voice_phrase(job, content)
            return str(result)

        response = await responder.process_direct(
            job.payload.message,
            session_key=f"cron:{job.id}",
            channel=job.payload.channel or "cli",
            chat_id=job.payload.to or "direct",
            model_profile=job.payload.model_profile,
            is_owner=(not job.payload.deliver and not job.payload.to
                      and job.payload.channel in {None, "cli"}),
            # A dropped provider-error turn must count as a failed run, not "ok".
            raise_provider_errors=True,
        )
        if job.payload.deliver and job.payload.to:
            delivery_channel = job.payload.channel or "cli"
            if service_effects is not None:
                await service_effects.send(
                    source="cron",
                    operation_ref=(
                        f"cron:{job.id}:"
                        f"{job.state.last_run_at_ms or job.state.next_run_at_ms or ''}"
                    ),
                    channel=delivery_channel,
                    chat_id=job.payload.to,
                    content=response or "",
                )
            else:
                await bus.publish_outbound(
                    OutboundMessage(
                        channel=delivery_channel,
                        chat_id=job.payload.to,
                        content=response or "",
                    )
                )

        # Workflow chaining
        if job.payload.next_job_id and response is not None:
            if is_chain_failure(response):
                fail_channel = job.payload.approval_channel or job.payload.channel or "cli"
                fail_chat = job.payload.to or "direct"
                wf_name = job.payload.workflow_id or job.id
                fail_content = (
                    f"Workflow '{wf_name}' failed at step {job.payload.workflow_step}: "
                    f"{response[:200]}. Use /cron workflow_list to review."
                )
                if service_effects is not None:
                    await service_effects.send(
                        source="cron",
                        operation_ref=f"workflow:{wf_name}:step{job.payload.workflow_step}:failed",
                        channel=fail_channel,
                        chat_id=fail_chat,
                        content=fail_content,
                    )
                else:
                    await bus.publish_outbound(OutboundMessage(
                        channel=fail_channel, chat_id=fail_chat,
                        content=fail_content,
                    ))
            else:
                from uuid import uuid4
                run_id = uuid4().hex[:8]
                await _handle_chain(job, response, run_id)

        return response

    async def _handle_chain(job: CronJob, output: str, run_id: str = "") -> None:
        next_job = cron.get_job(job.payload.next_job_id) if job.payload.next_job_id else None
        if not next_job:
            logger.warning("Chained job {} not found", job.payload.next_job_id)
            return

        remaining = job.payload.max_chain_depth - 1
        if remaining <= 0:
            wf_name = job.payload.workflow_id or job.id
            stop_channel = job.payload.approval_channel or job.payload.channel or "cli"
            stop_chat = job.payload.to or "direct"
            stop_content = f"Workflow '{wf_name}' stopped: max chain depth reached."
            if service_effects is not None:
                await service_effects.send(
                    source="cron",
                    operation_ref=f"workflow:{wf_name}:max-depth",
                    channel=stop_channel,
                    chat_id=stop_chat,
                    content=stop_content,
                )
            else:
                await bus.publish_outbound(OutboundMessage(
                    channel=stop_channel,
                    chat_id=stop_chat,
                    content=stop_content,
                ))
            return

        if job.payload.requires_approval:
            from uuid import uuid4
            approval_id = f"wf-approve-{job.id}-{uuid4().hex[:8]}"
            approval_channel = job.payload.approval_channel or job.payload.channel or "cli"
            approval_chat = job.payload.to or "direct"

            await workflow_state.add(PendingApproval(
                approval_id=approval_id,
                next_job_id=next_job.id,
                previous_output=output,
                channel=approval_channel,
                chat_id=approval_chat,
                created_at=time.time(),
                expires_at=time.time() + 86400,
                workflow_id=job.payload.workflow_id,
                remaining_depth=remaining,
            ))

            approval_content = (
                f"{output}\n\n---\n"
                f"Workflow step {job.payload.workflow_step} complete.\n"
                f"Next: {next_job.name}\n"
                f"Reply with this code to approve: {approval_id}"
            )
            if service_effects is not None:
                await service_effects.send(
                    source="cron",
                    operation_ref=f"workflow-approval:{approval_id}",
                    channel=approval_channel,
                    chat_id=approval_chat,
                    content=approval_content,
                )
            else:
                await bus.publish_outbound(OutboundMessage(
                    channel=approval_channel, chat_id=approval_chat,
                    content=approval_content,
                ))
        else:
            prompt = build_chained_prompt(output, next_job.payload.message, input_from_previous=next_job.payload.input_from_previous)
            next_job.payload.max_chain_depth = remaining
            chain_response = await responder.process_direct(
                prompt,
                session_key=f"cron:{next_job.id}:{run_id}",
                channel=next_job.payload.channel or "cli",
                chat_id=next_job.payload.to or "direct",
                model_profile=next_job.payload.model_profile,
                is_owner=(not next_job.payload.deliver and not next_job.payload.to
                          and next_job.payload.channel in {None, "cli"}),
            )
            if next_job.payload.deliver and next_job.payload.to:
                chain_channel = next_job.payload.channel or "cli"
                if service_effects is not None:
                    await service_effects.send(
                        source="cron",
                        operation_ref=f"cron:{next_job.id}:{run_id}",
                        channel=chain_channel,
                        chat_id=next_job.payload.to,
                        content=chain_response or "",
                    )
                else:
                    await bus.publish_outbound(OutboundMessage(
                        channel=chain_channel,
                        chat_id=next_job.payload.to,
                        content=chain_response or "",
                    ))
            if next_job.payload.next_job_id and chain_response is not None and not is_chain_failure(chain_response):
                await _handle_chain(next_job, chain_response, run_id)

    async def scoped_cron_job(job: CronJob) -> str | None:
        if job.payload.channel and job.payload.channel not in {"whatsapp", "cli", "system"}:
            return await on_cron_job(job)
        from yeoman_gateway.history.context import history_knowledge_scope, history_turn
        async with history_turn(history_projector) as snapshot:
            with history_knowledge_scope(snapshot, knowledge_service):
                return await on_cron_job(job)

    from yeoman_gateway.cron.plain_text import plain_text_deliverer, plain_text_first

    # Plain-text jobs (group reminders) are sent before any history scope or agent turn.
    cron.on_job = plain_text_first(
        scoped_cron_job, plain_text_deliverer(service_effects=service_effects, bus=bus)
    )

    def _cron_owner_dm() -> tuple[str, str] | None:
        from yeoman_gateway.consciousness.tools import ConsciousnessTools

        owners = policy_engine.policy.owners if policy_engine is not None else {}
        for channel in ("whatsapp", "telegram"):
            for owner in owners.get(channel, []):
                chat_id = ConsciousnessTools._owner_dm_chat_id(channel, owner)
                if chat_id and not ConsciousnessTools._is_group_chat(channel, chat_id):
                    return channel, chat_id
        return None

    async def on_cron_failure_alert(job: CronJob, recovered: bool) -> None:
        target = _cron_owner_dm()
        if target is None:
            logger.warning("Cron: no owner DM configured for failure alert job={}", job.id)
            return
        channel, chat_id = target
        from yeoman_gateway.cron.plain_text import failure_alert_error, failure_alert_label

        # Group reminders are named by id only: their text belongs to the group.
        label = failure_alert_label(job)
        if recovered:
            content = (
                f"{label} works again after "
                f"{job.state.consecutive_failures} failed run(s)."
            )
        else:
            raw_error = failure_alert_error(job)
            last_error = (
                f"Last error: {redact_secrets(' '.join(raw_error.split()))[:300]}\n"
                if raw_error is not None
                else ""
            )
            content = (
                f"{label} failed ({job.state.consecutive_failures} in a row). "
                f"{last_error}"
                "I remind you at most once a day while it keeps failing."
            )
        kind = "recovered" if recovered else "failing"
        if service_effects is not None:
            await service_effects.send(
                source="cron",
                # One alert per failure streak and day: the alert time is set before the call.
                operation_ref=f"cron-alert:{job.id}:{job.state.failure_alerted_at_ms}:{kind}",
                channel=channel,
                chat_id=chat_id,
                content=content,
            )
        else:
            await bus.publish_outbound(
                OutboundMessage(channel=channel, chat_id=chat_id, content=content)
            )

    cron.on_failure_alert = on_cron_failure_alert

    async def on_heartbeat(prompt: str) -> str:
        return await responder.process_direct(
            prompt,
            session_key="heartbeat",
            channel="heartbeat",
            chat_id="direct",
        )

    heartbeat = HeartbeatService(
        workspace=workspace,
        on_heartbeat=on_heartbeat,
        interval_s=30 * 60,
        enabled=True,
    )

    orchestrator_service = OrchestratorService(
        bus=bus,
        orchestrator=orchestrator,
        typing_adapter=typing_adapter,
        telemetry=telemetry,
        effect_router=effect_router,
        processing_store=processing_store,
        control_acknowledgements=control_acknowledgements,
        release_participation_chat=_release_participation_chat,
        history_projector=history_projector,
        history_knowledge=knowledge_service,
    )

    # IPC socket for overseer commands
    from yeoman_gateway.ipc.gateway_socket import GatewaySocket

    ipc_config = config.ipc
    socket_path = ipc_config.resolved_gateway_socket_path

    async def ipc_send_message(channel: str, chat_id: str, content: str) -> dict:
        if service_effects is not None:
            await service_effects.send(
                source="ipc",
                operation_ref=f"ipc:{_uuid4().hex}",
                channel=channel,
                chat_id=chat_id,
                content=content,
            )
            return {"queued": True}
        await bus.publish_outbound(
            OutboundMessage(channel=channel, chat_id=chat_id, content=content)
        )
        return {"delivered": True}

    async def ipc_trigger_agent_turn(
        prompt: str,
        session_key: str,
        channel: str,
        chat_id: str,
        model_profile: str | None = None,
    ) -> dict:
        allowed_tools = None
        if channel == "cli" and chat_id == "direct":
            allowed_tools = set(responder.tool_names) & CLI_AGENT_TOOLS
        response = await responder.process_direct(
            prompt,
            session_key=session_key,
            channel=channel,
            chat_id=chat_id,
            model_profile=model_profile,
            allowed_tools=allowed_tools,
        )
        return {"response": response}

    async def ipc_owner_turn(
        prompt: str,
        session_key: str | None,
        chat_id: str,
        post_to_whatsapp: bool,
        actor_principal: str | None = None,
        peer: str | None = None,
    ) -> dict:
        from yeoman_gateway.ipc.owner_turn import process_owner_turn

        async def _owner_outbound(message: OutboundMessage) -> None:
            from yeoman_gateway.processing.dispatch import CURRENT_PRINCIPAL

            CURRENT_PRINCIPAL.set(str(chat_id))
            try:
                await responder.send_outbound(message)
            finally:
                CURRENT_PRINCIPAL.set("")

        return await process_owner_turn(
            prompt=prompt,
            chat_id=chat_id,
            session_key=session_key,
            post_to_whatsapp=post_to_whatsapp,
            policy_adapter=policy_adapter,
            responder=responder,
            bus=bus,
            outbound_dispatch=_owner_outbound,
            actor_principal=actor_principal,
            peer=peer,
        )

    async def ipc_a2a_send(
        target: str,
        kind: str,
        text: str,
        idempotency_key: str,
        peer: str,
    ) -> dict:
        from yeoman_gateway.ipc.owner_turn import process_a2a_delivery

        return await process_a2a_delivery(
            target=target,
            kind=kind,
            text=text,
            idempotency_key=idempotency_key,
            peer=peer,
            policy_adapter=policy_adapter,
            responder=responder,
        )

    configured_a2a_peer = os.environ.get("YEOMAN_A2A_PEER_ID", "").strip()
    a2a_content_types = {
        item.strip()
        for item in os.environ.get("YEOMAN_A2A_CONTENT_TYPES", "text").split(",")
        if item.strip()
    }
    a2a_whatsapp_enabled = os.environ.get(
        "YEOMAN_A2A_WHATSAPP_ENABLED", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    artifact_root_value = os.environ.get("YEOMAN_A2A_ARTIFACT_ROOT", "").strip()
    try:
        artifact_max_bytes = int(
            os.environ.get("YEOMAN_A2A_MAX_ARTIFACT_BYTES", str(5 * 1024 * 1024))
        )
        artifact_ttl_seconds = int(os.environ.get("YEOMAN_A2A_ARTIFACT_TTL_SECONDS", "300"))
    except ValueError:
        artifact_max_bytes = artifact_ttl_seconds = 0
    a2a_voice_store = build_a2a_voice_artifact_store(
        root=Path(artifact_root_value).expanduser() if artifact_root_value else None,
        managed_outgoing_root=config.channels.whatsapp.media.outgoing_path,
        tts=tts,
        model_router=model_router,
        max_bytes=artifact_max_bytes,
        ttl_seconds=artifact_ttl_seconds,
    )
    a2a_artifact_root = resolve_a2a_artifact_root(
        Path(artifact_root_value).expanduser() if artifact_root_value else None,
        config.channels.whatsapp.media.outgoing_path,
    )
    whatsapp_a2a_available = bool(
        configured_a2a_peer
        and a2a_whatsapp_enabled
        and a2a_content_types & {"text", "voice", "image", "file"}
        and config.channels.whatsapp.enabled
        and service_effects is not None
    )
    voice_a2a_available = bool(
        whatsapp_a2a_available
        and "voice" in a2a_content_types
        and a2a_voice_store is not None
    )
    advertised_a2a_skills = frozenset(
        ({"whatsapp.send"} if whatsapp_a2a_available else set())
        | ({"media.voice.generate"} if voice_a2a_available else set())
    )

    async def a2a_media_sender(
        *, operation_ref: str, chat_id: str, path: str, effect_id: str, caption: str = ""
    ) -> object:
        if effect_router is None or not effect_router.manages("whatsapp", chat_id):
            raise RuntimeError("managed effect path unavailable")
        payload = MediaPayload(media=(path,), caption=caption)
        return await effect_router.submit_message(
            OutboundMessage(
                channel="whatsapp",
                chat_id=chat_id,
                content=caption,
                media=[path],
                metadata={"message_id": operation_ref, "service_source": "a2a"},
            ),
            principal=SERVICE_PRINCIPALS["a2a"],
            capability="send_media",
            payload=payload,
            effect_id=effect_id,
        )

    async def ipc_a2a_invoke(
        peer: str,
        skill: str,
        input: dict[str, Any],
        task_id: str,
        context_id: str,
        effect_id: str,
        resolved_artifacts: list[dict[str, Any]],
    ) -> dict[str, object]:
        from functools import partial

        from yeoman_gateway.ipc.a2a_invoke import (
            process_a2a_invocation,
            resolve_whatsapp_recipient,
        )

        return await process_a2a_invocation(
            history_projector=history_projector,
            history_knowledge=knowledge_service,
            peer=peer,
            skill=skill,
            input=input,
            task_id=task_id,
            context_id=context_id,
            effect_id=effect_id,
            configured_peer=configured_a2a_peer,
            advertised_skills=advertised_a2a_skills,
            policy_adapter=policy_adapter,
            recipient_resolver=partial(
                resolve_whatsapp_recipient,
                policy_adapter=policy_adapter,
                knowledge=knowledge_service,
            ),
            effects=service_effects,
            effect_store=processing_store,
            sender_account="default",
            enabled_content_types=a2a_content_types,
            voice_generator=a2a_voice_store,
            resolved_artifacts=resolved_artifacts,
            artifact_root=a2a_artifact_root,
            media_sender=(
                a2a_media_sender
                if whatsapp_a2a_available
                and a2a_artifact_root is not None
                and (bool(a2a_content_types & {"image", "file"}) or voice_a2a_available)
                else None
            ),
        )

    async def ipc_a2a_capabilities() -> dict[str, object]:
        skills = sorted(advertised_a2a_skills)
        content_types = []
        if "whatsapp.send" in skills:
            content_types.extend(sorted(a2a_content_types & {"text", "image", "file"}))
        if "media.voice.generate" in skills:
            content_types.append("voice")
        return {
            "skills": skills,
            "content_types": content_types,
        }

    async def ipc_publish_event(kind: str, detail: dict) -> dict:
        from yeoman_gateway.bus.events import SystemEvent

        await bus.publish_event(SystemEvent(kind=kind, detail=detail, timestamp=time.time()))
        return {"published": True}

    secondary_knowledge: Any = knowledge_service

    async def ipc_knowledge_statements(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.history.context import (
            history_knowledge_scope,
            history_turn,
            require_history_effect,
        )
        if secondary_knowledge is None:
            return {'status': 'disabled'}
        async with history_turn(history_projector) as snapshot:
            with history_knowledge_scope(snapshot, secondary_knowledge):
                context = secondary_knowledge.admin_context_for(reason='owner CLI statement curation')
                if args['action'] == 'list':
                    page = secondary_knowledge.list_statements(cursor=None, limit=args['limit'], context=context)
                    return {'status': 'ready', 'statements': [dict(statement_id=row.statement_id, status=row.status) for row in page.items]}
                row = secondary_knowledge.inspect_statement(args['statement_id'], context=context)
                if args['action'] == 'show':
                    result = dict(statement_id=row.statement_id, status=row.status, source_count=len(row.sources))
                    if args['content']:
                        result['content'] = row.content
                    return {'status': 'ready', 'statement': result}
                if not row.sources:
                    return {'status': 'rejected', 'code': 'SOURCE_REQUIRED'}
                require_history_effect(history_projector, snapshot)
                receipt = secondary_knowledge.erase_statement(row.statement_id, expected_source=row.sources[0], context=context)
                return {'status': 'ready', 'changed': len(receipt.changed_ids)}

    async def ipc_knowledge_accounting() -> dict[str, Any]:
        from dataclasses import asdict

        from yeoman_gateway.history.context import history_knowledge_scope, history_turn
        if secondary_knowledge is None:
            return {'status': 'disabled'}
        async with history_turn(history_projector) as snapshot:
            with history_knowledge_scope(snapshot, secondary_knowledge):
                context = secondary_knowledge.admin_context_for(reason='owner source accounting')
                rows = secondary_knowledge._store.query('SELECT revoked, count(*) AS total FROM knowledge_history_sources GROUP BY revoked')
                return {'status': 'ready', 'counts': {('revoked' if row['revoked'] else 'issued'): row['total'] for row in rows},
                        'knowledge': asdict(secondary_knowledge.stats(context=context))}

    async def ipc_history_chats() -> dict[str, Any]:
        from yeoman_gateway.history.context import history_knowledge_scope, history_turn
        from yeoman_gateway.history.queries import HistoryQueries
        if secondary_knowledge is None:
            return {'status': 'paused'}
        secondary_knowledge.owner_read_context()
        async with history_turn(history_projector) as snapshot:
            with history_knowledge_scope(snapshot, secondary_knowledge):
                return {'status': 'ready', 'generation': snapshot.generation, 'chats': HistoryQueries(snapshot).chats()}

    async def ipc_knowledge_read(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.history.context import history_knowledge_scope, history_turn
        from yeoman_gateway.knowledge.models import RecallQuery
        if secondary_knowledge is None:
            return {'status': 'paused'}
        async with history_turn(history_projector) as snapshot:
            with history_knowledge_scope(snapshot, secondary_knowledge):
                context = secondary_knowledge.owner_read_context(channel='whatsapp', chat_id=args['chat_id'])
                result = secondary_knowledge.recall(RecallQuery(args['query'], limit=min(50, args['limit'])), context=context)
                return {'status': 'ready', 'generation': snapshot.generation, 'statements': list(result.entry_texts)}

    async def ipc_history_read(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.history.export import read_history_export
        if secondary_knowledge is None:
            return {'status': 'paused'}
        context = secondary_knowledge.owner_read_context(channel='whatsapp', chat_id=args['chat_ids'][0])
        setattr(history_projector, "history_knowledge", secondary_knowledge)
        return await read_history_export(history_projector, context=context,
            chat_ids=tuple(args['chat_ids']), after_ms=args['after_ms'], limit=args['limit'],
            aggregate=args.get('aggregate', True))

    async def ipc_send_poll(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.agent.tools.poll import PollGuard, send_owner_poll

        # Same guard file as the poll tool, and send_poll_now applies the owner's pause.
        return await send_owner_poll(
            channels.send_poll_now,
            PollGuard(),
            chat_id=args["chat_id"],
            question=args["question"],
            options=args["options"],
            multi_select=args["multi_select"],
            request_id=args["request_id"],
            now_ms=int(time.time() * 1000),
        )

    async def ipc_sentiment_run(args: dict[str, Any]) -> dict[str, Any]:
        """Owner backfill: P1 weeks plus P2 daily labels, all inside the gateway."""
        from datetime import date

        from yeoman_gateway.processing.model_route import RouteClient
        from yeoman_gateway.reception.labeler import (
            LABEL_ROUTE,
            ReceptionLabelRunner,
            day_window,
        )
        from yeoman_gateway.reception.metrics import (
            ReceptionBounds,
            ReceptionMetricsService,
        )
        from yeoman_gateway.reception.store import SentimentStore

        try:
            since = date.fromisoformat(str(args["since"]))
        except ValueError:
            return {"status": "error", "code": "INVALID_DATE"}
        now = int(time.time() * 1000)
        since_ms = int(datetime(since.year, since.month, since.day).timestamp() * 1000)
        chat_arg = str(args.get("chat") or "").strip()
        live_engine = policy_adapter.policy_engine()
        if live_engine is None:
            return {"status": "error", "code": "POLICY_UNAVAILABLE"}
        chats = [chat_arg] if chat_arg else list(live_engine.reception_chats("whatsapp"))
        if not chats:
            return {"status": "ok", "weeks": 0, "labels": 0}
        store = SentimentStore()
        try:
            service = ReceptionMetricsService(
                store=store,
                history=history_projector,
                bounds=lambda: ReceptionBounds.from_config(config),
                policy_context=lambda chat_id: reception_chat_policy_context(
                    live_engine, Path(workspace), chat_id
                ),
            )
            reception_config = config.processing.reception
            clients: dict[str, object] = {}

            def client() -> object:
                if "client" not in clients:
                    clients["client"] = RouteClient(
                        config=config,
                        route_key=str(reception_config.label_route or LABEL_ROUTE),
                    )
                return clients["client"]

            runner = ReceptionLabelRunner(
                store=store, history=history_projector, client_factory=client,
                max_attempts=int(reception_config.max_attempts),
                max_input_tokens=int(reception_config.max_input_tokens),
                max_output_tokens=int(reception_config.max_output_tokens),
                timeout_seconds=float(reception_config.timeout_seconds),
                batch_messages=int(reception_config.batch_messages),
                baseline_every=int(reception_config.baseline_every),
                baseline_max=int(reception_config.baseline_max),
                min_arvid_messages=int(reception_config.min_arvid_messages),
                min_human_messages=int(reception_config.min_human_messages),
                direct_window_ms=int(reception_config.direct_window_minutes) * 60_000,
                indirect_window_ms=(
                    int(reception_config.indirect_window_minutes) * 60_000
                ),
                silence_window_ms=int(reception_config.silence_window_minutes) * 60_000,
            )
            weeks = 0
            labels = 0
            failed_days = 0
            stance_built = 0
            for chat_id in chats:
                outcomes = await service.backfill(
                    chat_id=chat_id, since_ms=since_ms, until_ms=now
                )
                weeks += len(outcomes)
                day = day_window(since_ms)
                while day.end_ms <= now:
                    outcome = await runner.label_day(chat_id, day)
                    labels += outcome.labels
                    failed_days += int(outcome.state != "done")
                    day = day_window(day.end_ms)
                if live_engine.reception_tuning_enabled("whatsapp", chat_id):
                    from yeoman_gateway.reception.stance import (
                        ReceptionStanceBuilder,
                        StanceBounds,
                    )

                    stance_builder = ReceptionStanceBuilder(
                        store=store,
                        history=history_projector,
                        knowledge=knowledge_service,
                        bounds=lambda: StanceBounds.from_config(config),
                    )
                    stance_built += (
                        await stance_builder.build(chat_id, now_ms=now)
                    ).built
            return {
                "status": "ok", "weeks": weeks, "labels": labels, "chats": len(chats),
                "failed_days": failed_days, "stance_notes": stance_built,
            }
        except Exception as exc:
            # The socket answers only a code; the cause belongs in the gateway log.
            logger.exception("sentiment_run_failed error_type={}", type(exc).__name__)
            raise
        finally:
            store.close()

    async def ipc_sentiment_moments(args: dict[str, Any]) -> dict[str, Any]:
        """Owner backfill of remembered moments for tuned chats (one chat or all)."""
        from datetime import date

        try:
            since = date.fromisoformat(str(args["since"]))
        except ValueError:
            return {"status": "error", "code": "INVALID_DATE"}
        live_engine = policy_adapter.policy_engine()
        if live_engine is None:
            return {"status": "error", "code": "POLICY_UNAVAILABLE"}
        tuned = tuple(live_engine.reception_tuning_chats("whatsapp"))
        chat_id = str(args.get("chat") or "").strip()
        if chat_id and chat_id not in tuned:
            return {"status": "error", "code": "CHAT_NOT_TUNED"}
        chats = [chat_id] if chat_id else list(tuned)
        now = int(time.time() * 1000)
        since_ms = int(datetime(since.year, since.month, since.day).timestamp() * 1000)
        extractor = build_moments_extractor(config, history=history_projector)
        days = added = failed = 0
        try:
            for item in chats:
                counted = await extractor.backfill(item, since_ms=since_ms, until_ms=now)
                days += counted[0]
                added += counted[1]
                failed += counted[2]
        except Exception as exc:
            logger.exception("sentiment_moments_failed error_type={}", type(exc).__name__)
            raise
        finally:
            extractor.store.close()
        return {
            "status": "ok", "chats": len(chats), "days": days, "moments": added,
            "failed_days": failed,
        }

    async def ipc_sentiment_lessons_propose(args: dict[str, Any]) -> dict[str, Any]:
        """Owner trigger for the weekly lessons proposer (one chat or all tuned)."""
        from yeoman_gateway.processing.model_route import RouteClient
        from yeoman_gateway.reception.lessons import (
            LESSONS_ROUTE,
            LessonProposer,
        )
        from yeoman_gateway.reception.store import SentimentStore

        live_engine = policy_adapter.policy_engine()
        if live_engine is None:
            return {"status": "error", "code": "POLICY_UNAVAILABLE"}
        tuned = tuple(live_engine.reception_tuning_chats("whatsapp"))
        chat_id = str(args.get("chat") or "").strip()
        if chat_id and chat_id not in tuned:
            return {"status": "error", "code": "CHAT_NOT_TUNED"}
        chats = [chat_id] if chat_id else list(tuned)
        if not chats:
            return {"status": "ok", "proposed": 0, "chats": 0}
        reception_config = config.processing.reception
        store = SentimentStore()
        try:
            clients: dict[str, object] = {}

            def client() -> object:
                if "client" not in clients:
                    clients["client"] = RouteClient(
                        config=config,
                        route_key=str(
                            reception_config.lessons_route or LESSONS_ROUTE
                        ),
                    )
                return clients["client"]

            proposer = LessonProposer(
                store=store,
                history=history_projector,
                workspace=Path(workspace),
                runtime_home=Path(workspace).expanduser().parent,
                client_factory=client,
                send_owner=_send_reception_owner,
                max_attempts=int(reception_config.max_attempts),
                timeout_seconds=float(reception_config.timeout_seconds),
                trial_days=int(reception_config.lessons_trial_days),
                negative_margin=float(reception_config.lessons_negative_margin),
                output_increase_pct=int(
                    reception_config.lessons_output_increase_pct
                ),
            )
            proposed = 0
            results: list[dict[str, Any]] = []
            moment = int(time.time() * 1000)
            for chat in chats:
                result = await proposer.propose(chat, now_ms=moment)
                proposed += 1 if result.state == "done" else 0
                rollback = await proposer.propose_trial_rollback(chat, now_ms=moment)
                results.append(
                    {
                        "chat_id": chat,
                        "state": result.state,
                        "reason": result.reason,
                        "proposal_id": result.proposal_id,
                        "rollback_state": rollback.state,
                        "rollback_proposal_id": rollback.proposal_id,
                    }
                )
            return {
                "status": "ok", "proposed": proposed, "chats": len(chats),
                "results": results,
            }
        except Exception as exc:
            logger.exception(
                "sentiment_lessons_propose_failed error_type={}", type(exc).__name__
            )
            raise
        finally:
            store.close()

    async def ipc_sentiment_lessons_accept(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.reception.lessons import LessonService
        from yeoman_gateway.reception.store import SentimentStore

        def run() -> dict[str, Any]:
            # The file write and git step block; keep them and their store in one thread.
            store = SentimentStore()
            try:
                service = LessonService(
                    store=store,
                    workspace=Path(workspace),
                    runtime_home=Path(workspace).expanduser().parent,
                )
                return service.accept(str(args["proposal_id"]))
            finally:
                store.close()

        return await asyncio.to_thread(run)

    async def ipc_sentiment_lessons_reject(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.reception.lessons import LessonService
        from yeoman_gateway.reception.store import SentimentStore

        def run() -> dict[str, Any]:
            # The file write and git step block; keep them and their store in one thread.
            store = SentimentStore()
            try:
                service = LessonService(
                    store=store,
                    workspace=Path(workspace),
                    runtime_home=Path(workspace).expanduser().parent,
                )
                return service.reject(str(args["proposal_id"]))
            finally:
                store.close()

        return await asyncio.to_thread(run)

    async def ipc_sentiment_lessons_rollback(args: dict[str, Any]) -> dict[str, Any]:
        from yeoman_gateway.reception.lessons import LessonService
        from yeoman_gateway.reception.store import SentimentStore

        version = args.get("version")

        def run() -> dict[str, Any]:
            store = SentimentStore()
            try:
                service = LessonService(
                    store=store,
                    workspace=Path(workspace),
                    runtime_home=Path(workspace).expanduser().parent,
                )
                return service.rollback(
                    str(args["chat"]),
                    version=None if version is None else int(version),
                )
            finally:
                store.close()

        return await asyncio.to_thread(run)

    gateway_socket = GatewaySocket(
        path=socket_path,
        send_message_handler=ipc_send_message,
        trigger_agent_turn_handler=ipc_trigger_agent_turn,
        owner_turn_handler=ipc_owner_turn,
        a2a_delivery_handler=ipc_a2a_send,
        a2a_invoke_handler=ipc_a2a_invoke,
        a2a_capabilities_handler=ipc_a2a_capabilities,
        publish_event_handler=ipc_publish_event,
        knowledge_statements_handler=ipc_knowledge_statements,
        knowledge_accounting_handler=ipc_knowledge_accounting,
        history_chats_handler=ipc_history_chats,
        knowledge_read_handler=ipc_knowledge_read,
        history_read_handler=ipc_history_read,
        history_control_handler=history_projector.control,
        send_poll_handler=ipc_send_poll,
        sentiment_run_handler=ipc_sentiment_run,
        sentiment_moments_handler=ipc_sentiment_moments,
        sentiment_lessons_propose_handler=ipc_sentiment_lessons_propose,
        sentiment_lessons_accept_handler=ipc_sentiment_lessons_accept,
        sentiment_lessons_reject_handler=ipc_sentiment_lessons_reject,
        sentiment_lessons_rollback_handler=ipc_sentiment_lessons_rollback,
        rate_limit=ipc_config.command_rate_limit,
    )

    burst_observer = None
    lull_observer = None
    participation_maintenance = None
    _decision_runtime = None
    def _participation_active(channel: str, chat_id: str) -> bool:
        current = getattr(policy_adapter, "current_activation", None)
        snapshot = current(channel, chat_id) if callable(current) else None
        pause_reason = getattr(policy_adapter, "participation_pause_reason", None)
        return bool(
            snapshot is not None
            and (getattr(snapshot, "live", False) or getattr(snapshot, "observing", False))
            and not (callable(pause_reason) and pause_reason(channel, chat_id))
        )

    # The state service and its read-only view reader are built together, before the
    # participation runtime that consumes the writer view. Every view mode stays off
    # live, so the reader is only attached when the owner switches one on.
    group_state_service = _build_group_state_service(
        config,
        history_projector=history_projector,
        speakups=speakup_log,
        processing=processing_store,
        decisions=group_decisions,
        cron=cron,
        bus=bus,
        effect_router=effect_router,
    )
    if signal_invalidator is not None:
        signal_invalidator.set_group_state(group_state_service)
    group_state_views = _build_group_state_view_reader(
        config,
        group_state_service,
        knowledge=knowledge_service,
        history=history_projector,
    )
    if group_state_views is not None:
        responder.set_group_state_views(group_state_views)

    if social_runtime_enabled and speakup_log is not None:
        assert policy_engine is not None
        from yeoman_gateway.consciousness.burst import BurstObserver
        from yeoman_gateway.consciousness.lull import LullObserver
        from yeoman_gateway.consciousness.participation_runtime import SourceOwner
        assert consciousness_tools is not None

        from yeoman_gateway.history.context import history_knowledge_scope, history_turn
        from yeoman_gateway.history.export import secondary_archive
        from yeoman_gateway.history.live import HistoryPaused

        def participation_material(
            channel: str, chat_id: str, source_ids: tuple[str, ...] | None
        ) -> tuple[tuple[str, ...], int]:
            if channel != "whatsapp":
                return (), 0
            activation = policy_adapter.current_activation(channel, chat_id)
            if activation is None:
                return (), 0
            if source_ids is None:
                return speakup_log.material_for_opportunity(
                    channel, chat_id, None, lane=activation.lane
                )
            archive = secondary_archive()
            resolved = tuple(
                source_id
                for source_id in dict.fromkeys(source_ids)
                if not source_id.startswith("observed:")
                and (row := archive.row(channel, chat_id, source_id)) is not None
                and row["direction"] == "in"
                and participant_is_allowed(
                    engine=policy_engine, channel=channel, chat_id=chat_id,
                    sender=row["sender_id"],
                )
            )
            speakup_log.ensure_source_revisions_sync(
                channel=channel, chat_id=chat_id, source_ids=resolved
            )
            return speakup_log.material_for_opportunity(
                channel, chat_id, resolved, lane=activation.lane
            )

        # Baseline only the ledger; historical messages are not new observations.
        targets = config.processing.chats + config.processing.shadow_chats
        for target in dict.fromkeys(targets if participation_enabled else ()):
            channel, separator, chat_id = target.partition(":")
            if separator and channel == "whatsapp" and chat_id:
                speakup_log.initialize_material_baseline_sync(channel=channel, chat_id=chat_id)
        source_owner = SourceOwner(store=speakup_log)
        if participation_enabled:
            participation_runtime, opportunity_scheduler, participation_decision = (
                _build_participation_runtime(
                    config=config,
                    source_owner=source_owner,
                    log=speakup_log,
                    policy_engine=policy_engine,
                    inbound_archive=secondary_inbound_archive,
                    processing_store=processing_store,
                    responder=responder,
                    policy_adapter=policy_adapter,
                    approval_tools=consciousness_tools,
                    knowledge=knowledge_service,
                    group_state_views=group_state_views,
                )
            )
        else:
            participation_runtime, opportunity_scheduler, participation_decision = (
                None,
                None,
                None,
            )
        direct_fence_setter = getattr(processing_gate, "set_direct_fence_callbacks", None)
        cancel_participation = getattr(opportunity_scheduler, "cancel_chat", None)
        if (
            callable(direct_fence_setter)
            and processing_store is not None
            and callable(cancel_participation)
        ):

            def _trusted_direct_assignment(
                request: object, decision: object, assignment: object
            ) -> bool:
                del request
                return bool(
                    getattr(decision, "accept_message", False)
                    and getattr(decision, "should_respond", False)
                    and str(getattr(assignment, "turn_id", "") or "")
                    and str(getattr(assignment, "rule", "") or "") != "ambient"
                )

            direct_fence_setter(
                classifier=_trusted_direct_assignment,
                note=processing_store.note_direct_admission,
                cancel=cancel_participation,
            )
        if isinstance(participation_decision, tuple):
            _decision_runtime, _unused_reconciler = participation_decision
        else:
            _decision_runtime = None
        participation_maintenance = None
        maintenance_config = getattr(config.processing, "participation_maintenance", None)
        if config.processing.enabled and maintenance_config is not None and bool(
            getattr(maintenance_config, "enabled", False)
        ):
            from yeoman_gateway.consciousness.participation_maintenance import (
                ParticipationMaintenance,
            )

            participation_maintenance = ParticipationMaintenance(
                ledger=speakup_log,
                # Receipt projection is owned by ReconciliationService. Maintenance
                # only classifies already-delivered outcomes.
                reconciler=None,
                archive=secondary_inbound_archive,
                classifier=None,
                observation_window_minutes=int(
                    getattr(maintenance_config, "observation_window_minutes", 120)
                ),
                batch_size=int(getattr(maintenance_config, "batch_size", 20)),
                interval_seconds=int(getattr(maintenance_config, "interval_seconds", 900)),
            )

        if participation_runtime is not None:
            from yeoman_gateway.consciousness.participation_runtime import (
                ParticipationIngress,
            )

            def _canonical_direct_source(event: object) -> bool:
                if processing_store is None:
                    return False
                channel = str(getattr(event, "channel", "") or "")
                chat_id = str(getattr(event, "chat_id", "") or "")
                source_ids = tuple(
                    str(item)
                    for item in (getattr(event, "source_event_ids", ()) or ())
                    if str(item)
                )
                if not source_ids:
                    message_id = str(getattr(event, "message_id", "") or "")
                    source_ids = (message_id,) if message_id else ()
                return any(
                    processing_store.direct_admission_for_event(
                        source_id, channel=channel, chat_id=chat_id
                    )
                    is not None
                    for source_id in source_ids
                )

            _ingress = ParticipationIngress(
                runtime=participation_runtime,
                ledger=speakup_log,
                is_active=_participation_active,
                is_direct=_canonical_direct_source,
                material_provider=participation_material,
            )

            history_pause_skipped = 0

            async def _on_observed_inbound(event: object) -> None:
                """Event-bus adapter: the bus awaits every handler, so this one awaits.

                The ingress itself stays synchronous and bounded: it claims the source,
                computes the durable revision and offers to the scheduler without
                awaiting a judge, generator or transport.
                """
                nonlocal history_pause_skipped
                try:
                    channel = getattr(event, "channel", None)
                    chat_id = str(getattr(event, "chat_id", "") or "")
                    if channel != "whatsapp":
                        _ingress.handle_event(event)
                    elif _participation_active(channel, chat_id):
                        # Only active chats pay for a history turn.
                        async with history_turn(history_projector) as snapshot:
                            with history_knowledge_scope(snapshot, knowledge_service):
                                _ingress.handle_event(event)
                        if history_pause_skipped:
                            logger.info(
                                "participation_history_resumed skipped_messages={}",
                                history_pause_skipped,
                            )
                            history_pause_skipped = 0
                except HistoryPaused:
                    history_pause_skipped += 1
                except Exception as exc:  # noqa: BLE001 - one producer must not fail dispatch
                    logger.warning(
                        "participation_ingress_failed error_type={}", type(exc).__name__
                    )

            bus.subscribe_event("InboundObservedEvent", _on_observed_inbound)

        async def _observer_eligible(channel: str, chat_id: str, *, trigger: str) -> bool:
            current = getattr(policy_adapter, "current_activation", None)
            snapshot = current(channel, chat_id) if callable(current) else None
            pause_reason = getattr(policy_adapter, "participation_pause_reason", None)
            if callable(pause_reason) and pause_reason(channel, chat_id):
                return False
            if participation_runtime is not None and snapshot is not None:
                if getattr(snapshot, "live", False) or getattr(snapshot, "observing", False):
                    return True
            return False

        def _trigger(channel: str, chat_id: str, trigger: str) -> object:
            """Route one observer trigger to its already-resolved social owner."""
            result = _offer_participation_trigger(
                channel=channel,
                chat_id=chat_id,
                trigger=trigger,
                runtime=participation_runtime,
                policy_adapter=policy_adapter,
                material_provider=participation_material,
            )
            if result is not None:
                return result
            return {"status": "skipped"}

        async def _send_reception_owner(content: str) -> dict[str, Any] | None:
            target = _cron_owner_dm()
            if target is None:
                logger.warning("reception: no owner DM configured")
                return None
            channel, chat_id = target
            # The receipt carries the sent id, which links a quote-reply to a proposal.
            return await channels.send_now(
                OutboundMessage(channel=channel, chat_id=chat_id, content=content)
            )

        def _answer_lesson_reply(quoted_message_id: str, action: str) -> str:
            from yeoman_gateway.reception.lessons import LessonService, answer_owner_reply
            from yeoman_gateway.reception.store import SentimentStore

            store = SentimentStore()
            try:
                service = LessonService(
                    store=store,
                    workspace=Path(workspace),
                    runtime_home=Path(workspace).expanduser().parent,
                )
                return answer_owner_reply(
                    service, store, quoted_message_id=quoted_message_id, action=action
                )
            finally:
                store.close()

        policy_adapter.set_lesson_reply_handler(_answer_lesson_reply)

        (
            _reception_store,
            reception_weekly,
            reception_label,
            reception_owner,
            reception_recorder,
            reception_stance,
            reception_lessons,
        ) = build_reception_jobs(
            config,
            policy_engine=policy_adapter.policy_engine,
            history=history_projector,
            send_owner=_send_reception_owner,
            workspace=Path(workspace),
            knowledge=knowledge_service,
        )
        if effect_router is not None:
            effect_router.set_reception_recorder(reception_recorder)

        if participation_maintenance is not None:
            participation_maintenance._config = config
            participation_maintenance._history_projector = history_projector
            participation_maintenance._history_knowledge = knowledge_service
            participation_maintenance._archive = secondary_inbound_archive
            participation_maintenance._group_digest = build_group_digest_job(
                config,
                knowledge=knowledge_service,
                history=history_projector,
                thread_lookup=getattr(processing_store, "thread_for_message", None),
                chats=lambda: participation_group_chats(config, _participation_active),
                directory_terms=people.deny_terms,
            )
            participation_maintenance._reception_weekly = reception_weekly
            participation_maintenance._reception_label = reception_label
            participation_maintenance._reception_stance = reception_stance
            participation_maintenance._reception_owner = reception_owner
            participation_maintenance._reception_lessons = reception_lessons
        burst_observer = BurstObserver(
            config=config,
            state_path=get_operational_store_path("burst_state"),
            on_burst=lambda channel, chat_id: _trigger(channel, chat_id, "burst"),
            is_eligible=lambda channel, chat_id: _observer_eligible(
                channel, chat_id, trigger="burst"
            ),
            session_manager=session_manager,
        )
        bus.subscribe_event("InboundObservedEvent", burst_observer.handle)

        if config.consciousness.lull_enabled:
            lull_observer = LullObserver(
                config=config,
                state_path=get_operational_store_path("lull_state"),
                on_lull=lambda channel, chat_id: _trigger(channel, chat_id, "lull"),
                is_eligible=lambda channel, chat_id: _observer_eligible(
                    channel, chat_id, trigger="lull"
                ),
                session_manager=session_manager,
            )
            bus.subscribe_event("InboundObservedEvent", lull_observer.handle)

    knowledge_policy.capture_policy_provider = policy_adapter.current_policy_snapshot

    statement_capture = build_statement_capture(
        config,
        knowledge=knowledge_service,
        processing=processing_store,
        projector=history_projector,
    )
    # One startup line the owner can check: observation and proof are wired whenever the
    # knowledge store is open, promotion only when the switch is on.
    logger.info(
        "statement capture promotion={} observed_source_proof={}",
        "on" if statement_capture is not None else "off",
        "on" if observed_sources is not None else "off",
    )

    person_notes_job = build_person_notes_job(
        config,
        knowledge=knowledge_service,
        history=history_projector,
        chats=lambda: tuple(config.processing.chats),
    )
    for observer in (burst_observer, lull_observer):
        if observer is not None:
            observer._history_projector = history_projector
            observer._history_knowledge = knowledge_service
            observer._session_manager = SessionManager(workspace=responder.sessions.workspace, sessions_dir=responder.sessions.sessions_dir,
                operational_store=responder.sessions.operational_store)
    return GatewayRuntime(
        orchestrator=orchestrator_service,
        channels=channels,
        history_projector=history_projector,
        cron=cron,
        heartbeat=heartbeat,
        responder=responder,
        bus=bus,
        gateway_socket=gateway_socket,
        speakup_log=speakup_log,
        lull_observer=lull_observer,
        opportunity_scheduler=opportunity_scheduler,
        participation_decision=_decision_runtime,
        participation_maintenance=participation_maintenance,
        processing=processing_store,
        reconciliation=build_reconciliation_service(
            config,
            processing_store,
            project_participation_receipts=project_participation_receipts,
            recover_pending=pending_participation_recovery,
        ),
        retention=build_retention_service(config, processing_store),
        thread_lifecycle=_thread_lifecycle(thread_responder, processing_gate),
        statement_capture=statement_capture,
        knowledge_embeddings=knowledge_embeddings,
        source_catchup=(ObservedSourceCatchup(
            processing=processing_store, knowledge=knowledge_service,
            registrar=observed_sources, projector=history_projector,
        ) if observed_sources is not None else None),
        people=people,
        people_sync=(
            PeopleSyncService(projector=history_projector, db_path=people_db_path(), people=people)
            if history_projector is not None else None
        ),
        decision_sweeper=decision_sweeper,
        group_state=group_state_service,
        person_notes=person_notes_job,
    )


def _build_group_state_service(
    config: "Config",
    *,
    history_projector: "HistoryProjector",
    speakups: Any | None,
    processing: "ProcessingStore | None",
    decisions: Any | None,
    cron: CronService,
    bus: MessageBus,
    effect_router: "IntentEffectRouter | None",
) -> Any | None:
    """Build the shadow scheduler only when its mode is on; never at import time."""
    settings = getattr(config.processing, "group_state", None)
    if settings is None or getattr(settings, "mode", "off") == "off":
        return None
    from yeoman_gateway.agent.tools.poll import PollGuard
    from yeoman_gateway.group_state.contract import ContributorRegistry, SourceReaders
    from yeoman_gateway.group_state.sections import default_contributors
    from yeoman_gateway.group_state.service import GroupStateService
    from yeoman_gateway.group_state.store import GroupStateStore

    summaries_settings = settings.summaries
    summaries_on = getattr(summaries_settings, "mode", "off") != "off"
    registry = ContributorRegistry()
    for contributor in default_contributors(include_past=summaries_on):
        registry.register(contributor)
    store = GroupStateStore(
        _group_state_store_path(settings), snapshots_kept=int(settings.snapshots_kept)
    )
    labels_settings = settings.labels
    labeler: Any | None = None
    if getattr(labels_settings, "mode", "off") == "on":
        from yeoman_gateway.group_state.labels.runner import ConversationLabeler
        from yeoman_gateway.processing.model_route import RouteClient

        labeler = ConversationLabeler(
            store=store,
            history_projector=history_projector,
            settings=labels_settings,
            client_factory=lambda: RouteClient(
                config=config, route_key=labels_settings.route
            ),
        )
    summarizer: Any | None = None
    if summaries_on:
        from yeoman_gateway.group_state.summaries.runner import ConversationSummarizer
        from yeoman_gateway.processing.model_route import RouteClient

        summarizer = ConversationSummarizer(
            store=store,
            history_projector=history_projector,
            settings=summaries_settings,
            group_state_settings=settings,
            consciousness=config.consciousness,
            client_factory=lambda: RouteClient(
                config=config, route_key=summaries_settings.route
            ),
        )
    service = GroupStateService(
        store=store,
        registry=registry,
        settings=settings,
        history_projector=history_projector,
        sources=SourceReaders(
            speakups=speakups,
            processing=processing,
            decisions=decisions,
            polls=PollGuard(),
            cron=cron,
        ),
        consciousness=config.consciousness,
        labeler=labeler,
        summarizer=summarizer,
    )

    async def _mark_from_observed(event: Any) -> None:
        service.mark_dirty(str(getattr(event, "channel", "")), str(getattr(event, "chat_id", "")))

    bus.subscribe_event("InboundObservedEvent", _mark_from_observed)
    if effect_router is not None:
        effect_router.add_post_send_listener(service.mark_dirty)
    return service


def _build_group_state_view_reader(
    config: "Config",
    service: Any | None,
    *,
    knowledge: Any | None = None,
    history: Any | None = None,
) -> Any | None:
    """The hot-path reader, or ``None`` when both views are off or no state exists."""
    if service is None:
        return None
    settings = getattr(config.processing, "group_state", None)
    views = getattr(settings, "views", None) if settings is not None else None
    if views is None:
        return None
    if (
        getattr(views.reply, "mode", "off") == "off"
        and getattr(views.writer, "mode", "off") == "off"
    ):
        return None
    from yeoman_gateway.group_state.view_reader import GroupStateViewReader

    def _current_queries() -> Any | None:
        from yeoman_gateway.history.context import current_history_snapshot
        from yeoman_gateway.history.queries import HistoryQueries

        snapshot = current_history_snapshot()
        return HistoryQueries(snapshot) if snapshot is not None else None

    lull_minutes = int(getattr(config.consciousness, "lull_silence_minutes", 25) or 25)
    return GroupStateViewReader(
        store=service.store,
        settings=settings,
        lull_ms=max(1, lull_minutes) * 60_000,
        knowledge=knowledge,
        history_queries=_current_queries if history is not None else None,
    )


def _build_meme_service(
    config: "Config", model_router: ModelRouter, provider_factory: ProviderFactory
) -> "MemeService | None":
    """make_meme backend, or None when the tool is switched off in config."""
    settings = config.tools.memes
    if not settings.enabled:
        return None
    from yeoman_shared.utils.helpers import get_operational_store_path

    from yeoman_gateway.media.memes.background import BackgroundGenerator
    from yeoman_gateway.media.memes.service import BACKGROUND_ROUTE, DailyCap, MemeService

    background: BackgroundGenerator | None = None
    cap: DailyCap | None = None
    if settings.background_daily_cap > 0:
        try:
            profile = model_router.resolve_primary(BACKGROUND_ROUTE, channel="whatsapp")
        except KeyError:
            profile = None
        if profile is not None and profile.model:
            background = BackgroundGenerator(
                provider_factory.credentials(profile.model, profile.provider)
            )
            cap = DailyCap(get_operational_store_path("meme_quota"), settings.background_daily_cap)
    return MemeService(
        outgoing_dir=config.channels.whatsapp.media.outgoing_path,
        router=model_router if background is not None else None,
        background=background,
        background_cap=cap,
    )
