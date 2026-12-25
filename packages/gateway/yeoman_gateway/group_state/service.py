"""Shadow scheduler for per-chat group state.

The hot path only marks a chat dirty. A ticker rebuilds dirty chats no more often
than ``minIntervalSeconds`` and every managed chat every ``rebuildEverySeconds``.
Every rebuild reads history through ``history_turn`` and closes that scope before
the CAS store write, so no history transaction is held across a store write.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from loguru import logger

from yeoman_gateway.history.context import history_turn
from yeoman_gateway.history.ids import classify
from yeoman_gateway.history.live import HistoryPaused
from yeoman_gateway.history.queries import HistoryQueries

from .contract import BuildContext, ContributorRegistry, SourceReaders
from .models import GroupState, Section
from .store import GroupStateStore

#: Message sources checked for a purge per invalidation pass.
PURGE_CHECK_LIMIT = 200
#: Label run rows older than this are pruned once per local day.
LABEL_RUN_RETENTION_MS = 30 * 24 * 60 * 60 * 1000


class GroupStateService:
    """Keep one ``GroupState`` per managed chat up to date (shadow only)."""

    def __init__(
        self,
        *,
        store: GroupStateStore,
        registry: ContributorRegistry,
        settings: Any,
        history_projector: Any,
        sources: SourceReaders,
        clock_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        consciousness: Any | None = None,
        labeler: Any | None = None,
        summarizer: Any | None = None,
    ) -> None:
        self._store = store
        self._registry = registry
        self._settings = settings
        self._history_projector = history_projector
        self._sources = sources
        self._clock = clock_ms
        self._consciousness = consciousness
        self._labels = labeler
        self._summaries = summarizer
        self._managed = {
            (channel, chat_id)
            for channel, _, chat_id in (
                entry.strip().partition(":") for entry in settings.chats if entry.strip()
            )
            if channel and chat_id
        }
        self._dirty: set[tuple[str, str]] = set()
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._last_rebuild: dict[tuple[str, str], int] = {}
        self._last_purge_check: dict[tuple[str, str], int] = {}
        self._current_fingerprints: dict[tuple[str, str], tuple[Any, ...] | None] = {}
        self._last_full = int(clock_ms())
        self._task: asyncio.Task[None] | None = None
        self._label_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        #: Per chat: the conversation snapshot the last write/cache hit covered.
        self._label_written: dict[tuple[str, str], dict[str, Any]] = {}
        #: A scrub removed an item, so a quiet chat must be relabelled.
        self._label_dirty: set[tuple[str, str]] = set()
        #: Do not hammer a chat whose last label attempt did not write.
        self._label_retry_after: dict[tuple[str, str], int] = {}
        self._summary_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._summary_retry_after: dict[tuple[str, str], int] = {}
        self._last_prune_day: str | None = None

    @property
    def store(self) -> GroupStateStore:
        return self._store

    def manages(self, channel: str, chat_id: str) -> bool:
        settings_mode = getattr(self._settings, "mode", "off")
        return settings_mode == "shadow" and (str(channel), str(chat_id)) in self._managed

    def managed_chats(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(self._managed))

    def mark_dirty(self, channel: str, chat_id: str) -> None:
        """O(1) and never raises: the bus must not learn about a state problem."""
        try:
            if self.manages(channel, chat_id):
                self._dirty.add((str(channel), str(chat_id)))
        except Exception as exc:  # noqa: BLE001 - the hot path is best effort
            logger.debug("group_state_mark_dirty_skipped error_type={}", type(exc).__name__)

    async def handle_event(self, event: Any) -> None:
        self.mark_dirty(str(getattr(event, "channel", "")), str(getattr(event, "chat_id", "")))

    async def rebuild(self, channel: str, chat_id: str) -> GroupState | None:
        if not self.manages(channel, chat_id):
            return None
        key = (str(channel), str(chat_id))
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            started = time.perf_counter()
            existing = self._store.get(*key)
            sections: dict[str, Section] = {}
            remove: set[str] = set()
            built_count = carried_count = 0
            now_ms = int(self._clock())
            chat_kind = getattr(classify(chat_id), "kind", "unknown")
            contributors = self._registry.for_chat(key[0], chat_kind)
            mapped_live_keys = self._live_section_keys(key[0], key[1], contributors)
            live_keys = (
                mapped_live_keys
                if mapped_live_keys is not None
                else frozenset(item.key for item in contributors)
            )
            shadow_age_ms = max(
                1, int(getattr(self._settings, "shadow_rebuild_seconds", 3600))
            ) * 1000
            #: Waiting for the history lease yields the loop; section builds do not.
            wait_ms = build_ms = 0
            slowest = ("-", 0)
            build_fingerprint: tuple[Any, ...] | None = None
            complete = True
            try:
                async with history_turn(self._history_projector) as snapshot:
                    wait_ms = int((time.perf_counter() - started) * 1000)
                    try:
                        build_fingerprint = HistoryQueries(snapshot).chat_change_fingerprint(
                            chat_id=key[1], channel=key[0],
                            since_ms=self._fingerprint_window_start(now_ms, live_keys),
                        )
                        if mapped_live_keys is not None:
                            build_fingerprint = (
                                *build_fingerprint,
                                self._fingerprint_window_start(now_ms, live_keys),
                                tuple(sorted(live_keys)),
                            )
                        else:
                            build_fingerprint = None
                    except Exception:  # noqa: BLE001 - unknown fingerprints fail open
                        build_fingerprint = None
                    ctx = BuildContext(
                        channel=key[0],
                        chat_id=key[1],
                        now_ms=now_ms,
                        history=HistoryQueries(snapshot),
                        sources=self._sources,
                        settings=self._settings,
                        consciousness=self._consciousness,
                        store=self._store,
                    )
                    for contributor in contributors:
                        previous = existing.sections.get(contributor.key) if existing else None
                        if (
                            contributor.key not in live_keys
                            and previous is not None
                            and now_ms - previous.produced_at_ms < shadow_age_ms
                        ):
                            sections[contributor.key] = previous
                            carried_count += 1
                            continue
                        section_started = time.perf_counter()
                        try:
                            sections[contributor.key] = await contributor.build(ctx)
                            built_count += 1
                        except HistoryPaused:
                            raise
                        except Exception as exc:  # noqa: BLE001 - one section must not stop the rest
                            complete = False
                            logger.warning(
                                "group_state_section_failed key={} error_type={}",
                                contributor.key,
                                type(exc).__name__,
                            )
                            if previous is not None:
                                sections[contributor.key] = previous
                                carried_count += 1
                            else:
                                remove.add(contributor.key)
                        section_ms = int((time.perf_counter() - section_started) * 1000)
                        build_ms += section_ms
                        if section_ms > slowest[1]:
                            slowest = (contributor.key, section_ms)
            except HistoryPaused as exc:
                self._dirty.add(key)
                logger.warning(
                    "group_state_rebuild_skipped_paused chat={}:{} reason={}",
                    key[0],
                    key[1],
                    str(exc) or "paused",
                )
                return None
            except Exception as exc:  # noqa: BLE001 - the ticker keeps the chat dirty
                self._dirty.add(key)
                logger.warning(
                    "group_state_rebuild_failed chat={}:{} error_type={}",
                    key[0],
                    key[1],
                    type(exc).__name__,
                )
                return None

            store_started = time.perf_counter()
            state = self._store.merge_sections(
                key[0],
                key[1],
                sections,
                remove=remove,
                updated_ms=now_ms,
            )
            if state is None:
                logger.warning("group_state_conflict_give_up chat={}:{}", key[0], key[1])
                self._dirty.add(key)
                return None
            store_ms = int((time.perf_counter() - store_started) * 1000)
            self._dirty.discard(key)
            self._last_rebuild[key] = now_ms
            try:
                if complete and build_fingerprint is not None:
                    self._store.record_rebuild_fingerprint(
                        key[0], key[1], build_fingerprint, now_ms, state.revision
                    )
                else:
                    self._store.clear_rebuild_fingerprint(*key)
            except Exception as exc:  # noqa: BLE001 - cache failure means future rebuilds
                logger.warning(
                    "group_state_fingerprint_write_failed chat={}:{} error_type={}",
                    key[0], key[1], type(exc).__name__
                )
            logger.info(
                "group_state_updated chat={}:{} revision={} sections={} elapsed_ms={} "
                "built={} carried={} wait_ms={} build_ms={} store_ms={} slowest={}:{}",
                key[0],
                key[1],
                state.revision,
                len(state.sections),
                int((time.perf_counter() - started) * 1000),
                built_count,
                carried_count,
                wait_ms,
                build_ms,
                store_ms,
                slowest[0],
                slowest[1],
            )
            return state

    def _fingerprint_window_start(self, baseline_ms: int, live_keys: frozenset[str]) -> int:
        """Bound the fingerprint by the widest section currently read by consumers."""
        hours = max(1, int(getattr(self._settings, "window_hours", 24)))
        window_ms = hours * 3_600_000
        if "people_activity" in live_keys:
            days = max(1, int(getattr(self._settings, "people_window_days", 7)))
            window_ms = max(window_ms, days * 86_400_000)
        return baseline_ms - window_ms

    def _live_section_keys(
        self, channel: str, chat_id: str, contributors: tuple[Any, ...]
    ) -> frozenset[str] | None:
        """Section keys read by enabled runtime consumers for this chat.

        Consumer mappings live beside their read paths. If a mapping cannot be
        evaluated, fail open to rebuilding every registered section.
        """
        try:
            from .view_reader import consumed_section_keys as view_section_keys

            live: set[str] = set()
            missing = object()
            views = getattr(self._settings, "views", missing)
            if views is missing or views is None:
                raise ValueError("missing group-state views consumer settings")
            for name in ("reply", "writer"):
                config = getattr(views, name, missing)
                if config is missing or config is None:
                    raise ValueError("missing group-state view consumer settings")
                if f"{channel}:{chat_id}" not in {
                    str(entry).strip() for entry in getattr(config, "chats", ()) or ()
                }:
                    continue
                keys = view_section_keys(config)
                if keys is None:
                    return frozenset(item.key for item in contributors)
                live.update(keys)

            labels = getattr(self._settings, "labels", missing)
            if labels is missing or labels is None:
                raise ValueError("missing group-state labels consumer settings")
            label_mode = getattr(labels, "mode", missing)
            if label_mode not in {"off", "on"}:
                raise ValueError("unknown group-state labels mode")
            if label_mode == "on":
                from .labels import runner as label_runner

                wanted = {str(entry).strip() for entry in getattr(labels, "chats", ()) or ()}
                if f"{channel}:{chat_id}" in wanted:
                    live.update(label_runner.CONSUMED_SECTION_KEYS)

            summaries = getattr(self._settings, "summaries", missing)
            if summaries is missing or summaries is None:
                raise ValueError("missing group-state summaries consumer settings")
            summary_mode = getattr(summaries, "mode", missing)
            if summary_mode not in {"off", "build"}:
                raise ValueError("unknown group-state summaries mode")
            if summary_mode != "off":
                from .summaries import runner as summary_runner

                wanted = {str(entry).strip() for entry in getattr(summaries, "chats", ()) or ()}
                if not wanted or f"{channel}:{chat_id}" in wanted:
                    live.update(summary_runner.CONSUMED_SECTION_KEYS)
            return frozenset(live)
        except Exception:  # noqa: BLE001 - unknown consumers fail open
            return None

    async def tick_once(self) -> None:
        """One scheduler pass; exposed for tests and deterministic callers."""
        now_ms = int(self._clock())
        full = now_ms - self._last_full >= max(1, int(self._settings.rebuild_every_seconds)) * 1000
        # Invalidate before rebuilding: a rebuild must not re-add a deleted source's item.
        for channel, chat_id in self.managed_chats():
            await self._invalidate_chat(channel, chat_id, now_ms, fingerprint_check=full)
        min_interval_ms = max(1, int(self._settings.min_interval_seconds)) * 1000
        targets = self.managed_chats() if full else tuple(sorted(self._dirty))
        for channel, chat_id in targets:
            key = (channel, chat_id)
            if not full and key not in self._dirty:
                continue
            last = self._last_rebuild.get(key)
            if last is not None and now_ms - last < min_interval_ms:
                continue
            current = self._current_fingerprints.get(key)
            idle_ms = max(1, int(getattr(self._settings, "idle_rebuild_seconds", 3600))) * 1000
            try:
                baseline = self._store.rebuild_fingerprint(channel, chat_id)
                state = self._store.get(channel, chat_id)
                if (
                    key not in self._dirty
                    and current is not None
                    and baseline is not None
                    and state is not None
                    and baseline[3] == state.revision
                    and json.dumps(current, separators=(",", ":"), ensure_ascii=False) == baseline[0]
                    and now_ms - baseline[1] < idle_ms
                ):
                    chat_kind = getattr(classify(chat_id), "kind", "unknown")
                    contributors = self._registry.for_chat(channel, chat_kind)
                    mapped_live_keys = self._live_section_keys(channel, chat_id, contributors)
                    live_keys = (
                        mapped_live_keys
                        if mapped_live_keys is not None
                        else frozenset(item.key for item in contributors)
                    )
                    shadow_age_ms = max(
                        1, int(getattr(self._settings, "shadow_rebuild_seconds", 3600))
                    ) * 1000
                    shadow_due = any(
                        (section := state.sections.get(contributor.key)) is None
                        or now_ms - section.produced_at_ms >= shadow_age_ms
                        for contributor in contributors
                        if contributor.key not in live_keys
                    )
                    if not shadow_due and self._store.verify_rebuild_fingerprint(
                        channel, chat_id, now_ms, state.revision
                    ):
                        self._dirty.discard(key)
                        continue
            except Exception:  # noqa: BLE001 - cache read/write failure fails open
                pass
            await self.rebuild(channel, chat_id)
        if full:
            self._last_full = now_ms
        self._maybe_prune(now_ms)
        self._schedule_labels(now_ms)
        self._schedule_summaries(now_ms)

    async def _invalidate_chat(
        self, channel: str, chat_id: str, now_ms: int, *, fingerprint_check: bool = False
    ) -> None:
        """Drop derived items whose source message was deleted, edited or purged."""
        key = (str(channel), str(chat_id))
        cursor_ms, cursor_event = self._store.invalidation_cursor(*key)
        purge_interval_ms = max(1, int(self._settings.rebuild_every_seconds)) * 1000
        last_check = self._last_purge_check.get(key)
        check_purge = last_check is None or now_ms - last_check >= purge_interval_ms
        sources: tuple[str, ...] = ()
        chat_kind = getattr(classify(key[1]), "kind", "unknown")
        contributors = self._registry.for_chat(key[0], chat_kind)
        mapped_live_keys = self._live_section_keys(key[0], key[1], contributors)
        fingerprint_live_keys = (
            mapped_live_keys
            if mapped_live_keys is not None
            else frozenset(item.key for item in contributors)
        )
        try:
            baseline = self._store.rebuild_fingerprint(*key)
        except Exception:  # noqa: BLE001 - fingerprint metadata failure fails open
            baseline = None
        # Store the bound in the fingerprint too, so a changed live window cannot
        # silently reuse a baseline built for another section configuration.
        baseline_since_ms = None
        if baseline is not None:
            try:
                stored_fingerprint = json.loads(baseline[0])
                if len(stored_fingerprint) >= 5 and type(stored_fingerprint[3]) is int:
                    baseline_since_ms = stored_fingerprint[3]
            except (TypeError, ValueError, json.JSONDecodeError):
                baseline_since_ms = None
        desired_since_ms = self._fingerprint_window_start(
            baseline[1] if baseline is not None else now_ms, fingerprint_live_keys
        )
        since_ms = (
            baseline_since_ms
            if baseline_since_ms is not None and baseline_since_ms == desired_since_ms
            else desired_since_ms
        )
        baseline_bound_matches = baseline_since_ms is not None and baseline_since_ms == desired_since_ms
        if check_purge:
            # Snapshots too: an item that left the document can still sit in a snapshot.
            sources = tuple(sorted(self._store.item_sources(*key))[:PURGE_CHECK_LIMIT])
        try:
            # Past reads stored summaries, not another unbounded message window.
            # This event cursor and source/purge check scrub older summary sources
            # before rebuild/verification decisions; a scrub changes the revision,
            # preventing an old fingerprint baseline from authorizing a skip. Thus
            # older past sources need not extend the live fingerprint's lower bound.
            async with history_turn(self._history_projector) as snapshot:
                queries = HistoryQueries(snapshot)
                if fingerprint_check:
                    try:
                        fingerprint = queries.chat_change_fingerprint(
                            chat_id=key[1], channel=key[0], since_ms=since_ms
                        )
                        self._current_fingerprints[key] = (
                            (*fingerprint, since_ms, tuple(sorted(mapped_live_keys)))
                            if mapped_live_keys is not None and baseline_bound_matches
                            else None
                        )
                    except Exception:  # noqa: BLE001 - unknown fingerprint fails open
                        self._current_fingerprints[key] = None
                else:
                    self._current_fingerprints.pop(key, None)
                events = queries.content_events_after(
                    chat_id=key[1],
                    after_ms=cursor_ms,
                    after_event_id=cursor_event,
                )
                targets = {
                    str(row["target_message_id"]) for row in events if row["target_message_id"]
                }
                targets.update(
                    source for source in sources if queries.content_fingerprint(source) is None
                )
        except HistoryPaused as exc:
            self._current_fingerprints[key] = None
            # Expected while history starts; the next tick retries from the same cursor.
            logger.debug(
                "group_state_invalidation_skipped_paused chat={}:{} reason={}",
                key[0],
                key[1],
                str(exc) or "paused",
            )
            return
        except Exception as exc:  # noqa: BLE001 - a tick failure must not stop the loop
            self._current_fingerprints[key] = None
            logger.warning(
                "group_state_invalidation_failed chat={}:{} error_type={}",
                key[0],
                key[1],
                type(exc).__name__,
            )
            return
        if check_purge:
            self._last_purge_check[key] = now_ms
        removed = self._store.scrub_items(key[0], key[1], targets) if targets else 0
        if removed:
            # The scrub already ran, so the cache hash may still match the old write.
            self._label_dirty.add(key)
            self._label_written.pop(key, None)
        if events:
            last = events[-1]
            self._store.set_invalidation_cursor(
                key[0], key[1], int(last["occurred_ms"]), str(last["event_id"])
            )
        if events or removed:
            logger.info(
                "group_state_invalidated chat={}:{} events={} items_removed={}",
                key[0],
                key[1],
                len(events),
                removed,
            )

    def _maybe_prune(self, now_ms: int) -> None:
        labels = getattr(self._settings, "labels", None)
        summaries = getattr(self._settings, "summaries", None)
        labels_on = labels is not None and getattr(labels, "mode", "off") == "on"
        summaries_on = summaries is not None and getattr(summaries, "mode", "off") != "off"
        if not labels_on and not summaries_on:
            return
        day = self._local_day(now_ms)
        if day == self._last_prune_day:
            return
        removed = self._store.prune_runs(int(now_ms) - LABEL_RUN_RETENTION_MS)
        self._last_prune_day = day
        if removed:
            logger.info("group_state_runs_pruned removed={} day={}", removed, day)

    def _local_day(self, now_ms: int) -> str:
        tz = getattr(self._labels, "tz", None)
        moment = datetime.fromtimestamp(int(now_ms) / 1000, tz)
        if tz is None:
            moment = moment.astimezone()
        return moment.date().isoformat()

    def _schedule_labels(self, now_ms: int) -> None:
        """Start one tracked label task per eligible chat; the model call is not locked."""
        labels = getattr(self._settings, "labels", None)
        if labels is None or getattr(labels, "mode", "off") != "on" or self._labels is None:
            return
        lull_ms = max(1, int(getattr(self._consciousness, "lull_silence_minutes", 25))) * 60_000
        for channel, chat_id in self._label_chats(labels):
            if not self.manages(channel, chat_id):
                continue
            key = (channel, chat_id)
            if key in self._label_tasks:
                continue
            retry_after = self._label_retry_after.get(key)
            if retry_after is not None and now_ms < retry_after:
                continue
            state = self._store.get(channel, chat_id)
            if state is None:
                continue
            section = state.sections.get("conversations")
            if section is None:
                continue
            raw = section.data.get("conversations")
            conversations = [item for item in raw or () if isinstance(item, Mapping)]
            if not conversations:
                continue
            conversation = max(conversations, key=lambda item: int(item.get("last_ms") or 0))
            written = self._label_written.get(key)
            quiet = now_ms - int(conversation.get("last_ms") or 0) >= lull_ms
            last_id = str(conversation.get("last_message_id") or "")
            changed = (
                written is None
                or str(written.get("last_message_id") or "") != last_id
                or key in self._label_dirty
            )
            grew = written is not None and (
                int(conversation.get("messages") or 0) - int(written.get("messages") or 0)
                >= int(getattr(labels, "refresh_after_messages", 30))
            )
            if not ((quiet and changed) or grew):
                continue
            lock = self._locks.setdefault(key, asyncio.Lock())
            task = asyncio.create_task(
                self._run_label(key, conversation, lock),
                name=f"group-state-labels:{channel}:{chat_id}",
            )
            self._label_tasks[key] = task
            task.add_done_callback(_forget_task(self._label_tasks, key))

    async def _run_label(
        self,
        key: tuple[str, str],
        conversation: Mapping[str, Any],
        lock: asyncio.Lock,
    ) -> None:
        label = self._labels.label
        try:
            if _accepts_lock(label):
                outcome = await label(key[0], key[1], conversation, lock=lock)
            else:
                outcome = await label(key[0], key[1], conversation)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a label failure must not stop the ticker
            logger.warning(
                "group_state_labels_failed chat={}:{} error_type={}",
                key[0],
                key[1],
                type(exc).__name__,
            )
            return
        if outcome.outcome == "skipped_budget":
            # The day's budget is spent; look again after a full rebuild interval.
            interval_ms = max(1, int(getattr(self._settings, "rebuild_every_seconds", 600))) * 1000
            self._label_retry_after[key] = int(self._clock()) + interval_ms
            return
        # ``no_input`` covers this snapshot too: a short conversation is not re-read each tick.
        if outcome.outcome in {"written", "cached", "no_input"}:
            self._label_written[key] = {
                "conversation_id": str(conversation.get("conversation_id") or ""),
                "last_message_id": str(conversation.get("last_message_id") or ""),
                "messages": int(conversation.get("messages") or 0),
            }
            self._label_dirty.discard(key)
            self._label_retry_after.pop(key, None)
        else:
            interval_ms = max(1, int(getattr(self._settings, "min_interval_seconds", 30))) * 1000
            self._label_retry_after[key] = int(self._clock()) + interval_ms

    def _schedule_summaries(self, now_ms: int) -> None:
        """Start at most one tracked summary scan per chat, on a short cooldown."""
        summaries = getattr(self._settings, "summaries", None)
        if (
            summaries is None
            or getattr(summaries, "mode", "off") == "off"
            or self._summaries is None
        ):
            return
        wanted = {str(entry).strip() for entry in getattr(summaries, "chats", ()) or ()}
        wanted.discard("")
        for channel, chat_id in self.managed_chats():
            key = (channel, chat_id)
            if wanted and f"{channel}:{chat_id}" not in wanted:
                continue
            if key in self._summary_tasks:
                continue
            retry_after = self._summary_retry_after.get(key)
            if retry_after is not None and now_ms < retry_after:
                continue
            state = self._store.get(channel, chat_id)
            if state is None:
                continue
            lock = self._locks.setdefault(key, asyncio.Lock())
            task = asyncio.create_task(
                self._run_summary(key, lock),
                name=f"group-state-summaries:{channel}:{chat_id}",
            )
            self._summary_tasks[key] = task
            task.add_done_callback(_forget_task(self._summary_tasks, key))

    async def _run_summary(self, key: tuple[str, str], lock: asyncio.Lock) -> None:
        summarizer = self._summaries
        try:
            outcome = await summarizer.run(key[0], key[1], lock=lock)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a summary failure must not stop the ticker
            logger.warning(
                "group_state_summaries_failed chat={}:{} error_type={}",
                key[0],
                key[1],
                type(exc).__name__,
            )
            self._summary_retry_after[key] = int(self._clock()) + _interval_ms(
                self._settings, "min_interval_seconds", 30
            )
            return
        now_ms = int(self._clock())
        if outcome.outcome == "skipped_budget":
            retry_ms = now_ms + _interval_ms(self._settings, "rebuild_every_seconds", 600)
        else:
            # Keep checking for history changes, while honoring earlier time-driven work.
            retry_ms = now_ms + _interval_ms(self._settings, "min_interval_seconds", 30)
        due_ms = getattr(outcome, "next_due_ms", None)
        if type(due_ms) is int:
            retry_ms = max(now_ms, min(retry_ms, due_ms))
        self._summary_retry_after[key] = retry_ms

    def invalidate_source(self, channel: str, chat_id: str, message_id: str) -> int:
        """Synchronously drop items that depend on a deleted or edited message."""
        key = (str(channel), str(chat_id))
        try:
            if not self.manages(*key):
                return 0
            wanted = {str(message_id)} if str(message_id) else set()
            if message_id and ":" not in str(message_id):
                wanted.add(f"{key[0]}:{key[1]}:{message_id}")
            removed = self._store.scrub_items(key[0], key[1], wanted)
        except Exception as exc:  # noqa: BLE001 - a signal must never break the sink
            logger.warning(
                "group_state_invalidate_source_failed chat={}:{} error_type={}",
                key[0],
                key[1],
                type(exc).__name__,
            )
            return 0
        if removed:
            self._label_dirty.add(key)
            self._label_written.pop(key, None)
            self._summary_retry_after.pop(key, None)
        return removed

    @staticmethod
    def _label_chats(labels: Any) -> tuple[tuple[str, str], ...]:
        chats: list[tuple[str, str]] = []
        for entry in getattr(labels, "chats", ()) or ():
            channel, _, chat_id = str(entry).strip().partition(":")
            if channel and chat_id:
                chats.append((channel, chat_id))
        return tuple(dict.fromkeys(chats))

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="group-state")

    async def stop(self) -> None:
        summary_tasks = list(self._summary_tasks.values())
        for task in summary_tasks:
            task.cancel()
        if summary_tasks:
            await asyncio.gather(*summary_tasks, return_exceptions=True)
        self._summary_tasks.clear()
        label_tasks = list(self._label_tasks.values())
        for task in label_tasks:
            task.cancel()
        if label_tasks:
            await asyncio.gather(*label_tasks, return_exceptions=True)
        self._label_tasks.clear()
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def close(self) -> None:
        self._store.close()

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await self.tick_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a tick failure must not stop the loop
                logger.warning("group_state_tick_failed error_type={}", type(exc).__name__)


def _accepts_lock(label: Any) -> bool:
    try:
        return "lock" in inspect.signature(label).parameters
    except TypeError, ValueError:
        return False


def _forget_task(
    tasks: dict[tuple[str, str], asyncio.Task[None]], key: tuple[str, str]
) -> Callable[[asyncio.Task[None]], None]:
    def _done(task: asyncio.Task[None]) -> None:
        if tasks.get(key) is task:
            tasks.pop(key, None)
        if not task.cancelled():
            task.exception()

    return _done


def _interval_ms(settings: Any, name: str, default: int) -> int:
    return max(1, int(getattr(settings, name, default))) * 1000
