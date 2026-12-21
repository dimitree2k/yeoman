"""Policy evaluation engine."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yeoman_shared.utils.topic_chat import split_topic_chat_id

from yeoman_gateway.policy.identity import normalize_identity_token, normalize_sender_list
from yeoman_gateway.policy.persona import load_persona_text, resolve_persona_path
from yeoman_gateway.policy.schema import (
    DEFAULT_OWNER_TOOLS,
    ChatPolicy,
    ChatPolicyOverride,
    ParticipationPolicy,
    ParticipationPolicyOverride,
    PolicyConfig,
)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Merge override into base. Lists are replaced, not appended."""
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def _normalize_tool_names(values: list[str]) -> frozenset[str]:
    normalized = {value.strip() for value in values if value.strip()}
    return frozenset(normalized)


def _normalize_wake_text(value: str) -> str:
    lowered = str(value or "").lower()
    if not lowered:
        return ""
    normalized = "".join(ch if ch.isalnum() else " " for ch in lowered)
    return " ".join(normalized.split())


def _normalize_wake_phrases(values: list[str]) -> frozenset[str]:
    normalized: set[str] = set()
    for phrase in values:
        norm = _normalize_wake_text(phrase)
        if norm:
            normalized.add(norm)
    return frozenset(normalized)


def _wake_phrase_match(content: str, wake_phrases: frozenset[str]) -> bool:
    if not wake_phrases:
        return False
    normalized = _normalize_wake_text(content)
    if not normalized:
        return False
    haystack = f" {normalized} "
    for phrase in wake_phrases:
        needle = f" {phrase} "
        if needle in haystack:
            return True
    return False


_FORWARD_COMMAND = re.compile(r"^/?forward(?:\s+.+)?$", re.IGNORECASE)
#: Tool name gated by the per-chat `memes` switch.
MEME_TOOL = "make_meme"
#: Tool name gated by the per-chat `polls` switch.
POLL_TOOL = "poll"
#: Tool name gated by the per-chat `groupReminders` switch.
GROUP_REMINDER_TOOL = "group_reminder"
#: Tool name gated by the per-chat `decisions` switch.
DECISIONS_TOOL = "decisions"
#: Rolling windows of the autonomous meme and sticker budgets.
MEME_WINDOW_MS = 7 * 24 * 60 * 60 * 1000
STICKER_WINDOW_MS = 24 * 60 * 60 * 1000


@dataclass(slots=True)
class ActorContext:
    """Normalized actor/channel context for policy decisions."""

    channel: str
    chat_id: str
    sender_primary: str
    sender_aliases: list[str]
    is_group: bool
    mentioned_bot: bool
    reply_to_bot: bool
    content: str = ""
    is_voice: bool = False


@dataclass(slots=True)
class EffectivePolicy:
    """Policy resolved for one actor context."""

    who_can_talk_mode: str
    who_can_talk_senders: list[str]
    when_to_reply_mode: str
    when_to_reply_senders: list[str]
    blocked_senders: list[str]
    allowed_tools_mode: str
    allowed_tools_tools: list[str]
    allowed_tools_deny: list[str]
    tool_access: dict[str, dict[str, Any]]
    persona_file: str | None
    model_profile: str | None
    voice_input_wake_phrases: list[str]
    voice_output_mode: str
    voice_output_tts_route: str
    voice_output_voice: str
    voice_output_format: str
    voice_output_max_sentences: int
    voice_output_max_chars: int
    talkative_cooldown_enabled: bool
    talkative_cooldown_streak_threshold: int
    talkative_cooldown_topic_overlap_threshold: float
    talkative_cooldown_cooldown_seconds: int
    talkative_cooldown_delay_seconds: float
    talkative_cooldown_use_llm_message: bool
    talkative_cooldown_notice: bool
    reply_budget: dict[str, Any]
    spontaneity_enabled: bool
    spontaneity_profile: str
    spontaneity_evening_reserve: int | None
    spontaneity_evening_starts_at: str | None
    spontaneity_daily_cap: int | None
    spontaneity_allowed_actions: list[str] | None
    spontaneity_preview: str | None
    spontaneity_quiet_hours_start: str | None
    spontaneity_quiet_hours_end: str | None
    contacts_disclosure: bool
    session_history_limit: int | None
    participation: ParticipationPolicy = field(default_factory=ParticipationPolicy)
    memes: bool = False
    polls: bool = False
    group_reminders: bool = False
    decisions: bool = False
    knowledge_recall: bool = False
    reception_metrics: bool = False
    reception_tuning: bool = False


#: Per-chat participation settings and the layer each value came from.
_PARTICIPATION_FIELDS: tuple[str, ...] = (
    "enabled",
    "guidance",
    "allow_initiation",
    "allow_continuation",
    "allow_reactions",
    "max_unaddressed_judge_calls_per_hour",
    "continuation_judge_reserve",
    "min_unaddressed_judge_gap_seconds",
    "max_unsolicited_comments_per_window",
    "comment_window_minutes",
    "max_reactions_per_window",
    "min_messages_between_reactions",
    "auto_memes",
    "max_memes_per_week",
    "max_stickers_per_day",
    "min_messages_between_memes",
)


@dataclass(frozen=True, slots=True)
class ParticipationSnapshot:
    """One resolved participation configuration for one target (spec section 6.1).

    This is the single consumer-facing snapshot for admission, bootstrap and
    inspection: policy values, global resource limits, the activation epoch and the
    origin layer of every policy value. ``live`` is the runtime permission derived
    from the feature switch, the workspace shadow switch and the per-chat opt-in;
    it is never inferred from a model output.
    """

    channel: str
    chat_id: str
    enabled: bool
    shadow: bool
    judge_route: str
    judge_timeout_seconds: float
    judge_max_input_tokens: int
    judge_max_output_tokens: int
    context_window_minutes: int
    context_max_messages: int
    max_pending_chats: int
    max_pending_source_refs: int
    max_pending_source_bytes: int
    max_concurrent_decisions: int
    max_reevaluations: int
    opportunity_ttl_seconds: int
    participation: ParticipationPolicy
    policy_version: str
    activation_epoch: int
    sources: dict[str, str]
    invalid_reason: str = ""
    context_mode: str = "window"
    conversation_min_messages: int = 20
    comment_settle_seconds: float = 20

    @property
    def opted_in(self) -> bool:
        """Whether this chat explicitly opted in, independently of the global switch."""
        return bool(self.participation.enabled)

    @property
    def valid(self) -> bool:
        """Whether this activation candidate passed every dependency check."""
        return not self.invalid_reason

    @property
    def live(self) -> bool:
        """Whether production participation may act. Requires opt-in and no shadow."""
        return self.valid and self.enabled and self.opted_in and not self.shadow

    @property
    def observing(self) -> bool:
        """Whether the shadow lane may evaluate (and record) without any effect."""
        return self.valid and self.enabled and self.opted_in and self.shadow

    @property
    def lane(self) -> str:
        """The producer lane selected by this validated activation snapshot."""
        return "shadow" if self.observing else "production"

    def limits_for(self, category: str) -> tuple[int, int, str]:
        """``(limit, window_ms, window_kind)`` for one reservation category."""
        if category == "initiation":
            return (
                int(self.participation.max_unsolicited_comments_per_window),
                int(self.participation.comment_window_minutes) * 60_000,
                "rolling",
            )
        if category == "comment":
            return (
                int(self.participation.max_unsolicited_comments_per_window),
                int(self.participation.comment_window_minutes) * 60_000,
                "rolling",
            )
        if category == "reaction":
            return (
                int(self.participation.max_reactions_per_window),
                int(self.participation.comment_window_minutes) * 60_000,
                "rolling",
            )
        if category == "meme":
            return (int(self.participation.max_memes_per_week), MEME_WINDOW_MS, "rolling")
        if category == "sticker":
            return (int(self.participation.max_stickers_per_day), STICKER_WINDOW_MS, "rolling")
        raise ValueError(f"unknown participation category: {category}")


@dataclass(slots=True)
class PolicyDecision:
    """Final policy decision for message handling."""

    accept_message: bool
    should_respond: bool
    allowed_tools: set[str]
    persona_file: str | None
    reason: str


@dataclass(frozen=True, slots=True)
class _CompiledToolAccessRule:
    mode: str
    senders: frozenset[str]


@dataclass(frozen=True, slots=True)
class _CompiledPolicy:
    who_can_talk_mode: str
    who_can_talk_senders: frozenset[str]
    when_to_reply_mode: str
    when_to_reply_senders: frozenset[str]
    blocked_senders: frozenset[str]
    allowed_tools_mode: str
    allowed_tools_tools: frozenset[str]
    allowed_tools_deny: frozenset[str]
    tool_access_rules: dict[str, _CompiledToolAccessRule]
    persona_file: str | None
    model_profile: str | None
    voice_input_wake_phrases: frozenset[str]
    voice_output_mode: str
    voice_output_tts_route: str
    voice_output_voice: str
    voice_output_format: str
    voice_output_max_sentences: int
    voice_output_max_chars: int
    talkative_cooldown_enabled: bool
    talkative_cooldown_streak_threshold: int
    talkative_cooldown_topic_overlap_threshold: float
    talkative_cooldown_cooldown_seconds: int
    talkative_cooldown_delay_seconds: float
    talkative_cooldown_use_llm_message: bool
    talkative_cooldown_notice: bool
    reply_budget: dict[str, Any]
    spontaneity_enabled: bool
    spontaneity_profile: str
    spontaneity_evening_reserve: int | None
    spontaneity_evening_starts_at: str | None
    spontaneity_daily_cap: int | None
    spontaneity_allowed_actions: tuple[str, ...] | None
    spontaneity_preview: str | None
    spontaneity_quiet_hours_start: str | None
    spontaneity_quiet_hours_end: str | None
    contacts_disclosure: bool
    session_history_limit: int | None
    participation: ParticipationPolicy = field(default_factory=ParticipationPolicy)
    memes: bool = False
    polls: bool = False
    group_reminders: bool = False
    decisions: bool = False
    knowledge_recall: bool = False
    reception_metrics: bool = False
    reception_tuning: bool = False


class PolicyEngine:
    """Evaluates per-channel/per-chat policy rules."""

    def __init__(
        self,
        policy: PolicyConfig,
        workspace: Path,
        apply_channels: set[str] | None = None,
    ):
        self.policy = policy
        self.workspace = workspace.expanduser().resolve()
        self.apply_channels = {"telegram", "whatsapp"} if apply_channels is None else set(apply_channels)
        self._owner_index: dict[str, frozenset[str]] = {}
        self._channel_defaults: dict[str, _CompiledPolicy] = {}
        self._chat_rules: dict[tuple[str, str], _CompiledPolicy] = {}
        self._resolved_cache: dict[tuple[str, str], _CompiledPolicy] = {}
        self._compile()

    def _compile(self) -> None:
        self._owner_index = {
            channel: normalize_sender_list(channel, owners)
            for channel, owners in self.policy.owners.items()
        }

        def dump_override(override: ChatPolicyOverride) -> dict[str, Any]:
            # Human-only fields must not affect evaluation.
            return override.model_dump(
                exclude_none=True,
                exclude={"comment", "group_tags"},
            )

        channels_to_compile = set(self.apply_channels) | set(self.policy.channels.keys())
        for channel in channels_to_compile:
            owners = self._owner_index.get(channel, frozenset())
            merged = self.policy.defaults.model_dump()
            channel_policy = self.policy.channels.get(channel)
            if channel_policy:
                merged = _deep_merge(merged, dump_override(channel_policy.default))
            resolved = ChatPolicy.model_validate(merged)
            compiled_default = self._compile_chat_policy(channel, resolved, owners)
            self._channel_defaults[channel] = compiled_default

            if channel_policy:
                for chat_id, override in channel_policy.chats.items():
                    chat_merged = _deep_merge(merged, dump_override(override))
                    chat_resolved = ChatPolicy.model_validate(chat_merged)
                    self._chat_rules[(channel, chat_id)] = self._compile_chat_policy(channel, chat_resolved, owners)

        self._resolved_cache.clear()


    @staticmethod
    def _compile_chat_policy(
        channel: str,
        resolved: ChatPolicy,
        channel_owners: frozenset[str] | None = None,
    ) -> _CompiledPolicy:
        return _CompiledPolicy(
            who_can_talk_mode=resolved.who_can_talk.mode,
            who_can_talk_senders=normalize_sender_list(channel, resolved.who_can_talk.senders, channel_owners),
            when_to_reply_mode=resolved.when_to_reply.mode,
            when_to_reply_senders=normalize_sender_list(channel, resolved.when_to_reply.senders, channel_owners),
            blocked_senders=normalize_sender_list(channel, resolved.blocked_senders.senders, channel_owners),
            allowed_tools_mode=resolved.allowed_tools.mode,
            allowed_tools_tools=_normalize_tool_names(resolved.allowed_tools.tools),
            allowed_tools_deny=_normalize_tool_names(resolved.allowed_tools.deny),
            tool_access_rules={
                tool_name.strip(): _CompiledToolAccessRule(
                    mode=rule.mode,
                    senders=normalize_sender_list(channel, rule.senders, channel_owners),
                )
                for tool_name, rule in resolved.tool_access.items()
                if tool_name.strip()
            },
            persona_file=resolved.persona_file,
            model_profile=resolved.model_profile,
            voice_input_wake_phrases=_normalize_wake_phrases(resolved.voice.input.wake_phrases),
            voice_output_mode=str(resolved.voice.output.mode),
            voice_output_tts_route=str(resolved.voice.output.tts_route),
            voice_output_voice=str(resolved.voice.output.voice),
            voice_output_format=str(resolved.voice.output.format),
            voice_output_max_sentences=int(resolved.voice.output.max_sentences),
            voice_output_max_chars=int(resolved.voice.output.max_chars),
            talkative_cooldown_enabled=bool(resolved.talkative_cooldown.enabled),
            talkative_cooldown_streak_threshold=int(
                resolved.talkative_cooldown.streak_threshold
            ),
            talkative_cooldown_topic_overlap_threshold=float(
                resolved.talkative_cooldown.topic_overlap_threshold
            ),
            talkative_cooldown_cooldown_seconds=int(resolved.talkative_cooldown.cooldown_seconds),
            talkative_cooldown_delay_seconds=float(resolved.talkative_cooldown.delay_seconds),
            talkative_cooldown_use_llm_message=bool(resolved.talkative_cooldown.use_llm_message),
            talkative_cooldown_notice=bool(resolved.talkative_cooldown.notice),
            reply_budget=resolved.reply_budget.model_dump(by_alias=False),
            spontaneity_enabled=bool(resolved.spontaneity.enabled),
            spontaneity_profile=str(resolved.spontaneity.profile),
            spontaneity_evening_reserve=resolved.spontaneity.evening_reserve,
            spontaneity_evening_starts_at=resolved.spontaneity.evening_starts_at,
            spontaneity_daily_cap=resolved.spontaneity.daily_cap,
            spontaneity_allowed_actions=(
                tuple(str(action) for action in resolved.spontaneity.allowed_actions)
                if resolved.spontaneity.allowed_actions is not None
                else None
            ),
            spontaneity_preview=(
                str(resolved.spontaneity.preview)
                if resolved.spontaneity.preview is not None
                else None
            ),
            spontaneity_quiet_hours_start=resolved.spontaneity.quiet_hours_start,
            spontaneity_quiet_hours_end=resolved.spontaneity.quiet_hours_end,
            contacts_disclosure=bool(resolved.contacts_disclosure),
            memes=bool(resolved.memes),
            polls=bool(resolved.polls),
            group_reminders=bool(resolved.group_reminders),
            decisions=bool(resolved.decisions),
            knowledge_recall=bool(resolved.knowledge_recall),
            reception_metrics=bool(resolved.reception_metrics),
            reception_tuning=bool(resolved.reception_tuning),
            session_history_limit=resolved.session_history_limit,
            participation=ParticipationPolicy.model_validate(
                resolved.participation.model_dump()
            ),
        )

    def resolve_compiled_policy(self, channel: str, chat_id: str) -> _CompiledPolicy:
        """Resolve compiled policy with precedence defaults -> channel default -> chat override."""
        key = (channel, chat_id)
        cached = self._resolved_cache.get(key)
        if cached is not None:
            return cached

        compiled = self._chat_rules.get(key)
        if compiled is None:
            # A topic of a chat follows the chat's own override unless it has one itself.
            base, topic = split_topic_chat_id(chat_id)
            if topic is not None:
                compiled = self._chat_rules.get((channel, base))
        if compiled is None:
            compiled = self._channel_defaults[channel]

        self._resolved_cache[key] = compiled
        return compiled

    def reception_enabled(self, channel: str, chat_id: str) -> bool:
        """Whether this chat opted into reception measurement."""
        return bool(self.resolve_compiled_policy(channel, chat_id).reception_metrics)

    def reception_tuning_enabled(self, channel: str, chat_id: str) -> bool:
        """Whether this chat opted into reception self-tuning *and* measurement.

        The tuning flag alone never enables anything: it is a modifier of
        ``receptionMetrics``, exactly like the owner's per-chat policy comment.
        """
        compiled = self.resolve_compiled_policy(channel, chat_id)
        return bool(compiled.reception_metrics and compiled.reception_tuning)

    def reception_tuning_chats(self, channel: str = "whatsapp") -> tuple[str, ...]:
        """Every chat with both the measurement and the tuning flag, in policy order."""
        return tuple(
            chat_id
            for (rule_channel, chat_id), rule in self._chat_rules.items()
            if rule_channel == channel
            and rule.reception_metrics
            and rule.reception_tuning
        )

    def reception_chats(self, channel: str = "whatsapp") -> tuple[str, ...]:
        """Every explicitly enabled chat id of one channel, in policy order.

        Only chat overrides are listed: enabling a channel default would silently
        measure every future group, while the owner wants a one-line opt-in per chat.
        """
        return tuple(
            chat_id
            for (rule_channel, chat_id), rule in self._chat_rules.items()
            if rule_channel == channel and rule.reception_metrics
        )

    def validate(self, known_tools: set[str]) -> None:
        """Validate high-risk policy issues at startup."""
        self._validate_owner_only()
        self._validate_tools(known_tools)
        self._validate_persona_paths()

    def _validate_owner_only(self) -> None:
        default_mode = self.policy.defaults.who_can_talk.mode
        reply_default_mode = self.policy.defaults.when_to_reply.mode
        default_tool_owner_only = any(rule.mode == "owner_only" for rule in self.policy.defaults.tool_access.values())
        for channel in self.apply_channels:
            owners = self._owner_index.get(channel, frozenset())
            if not owners and (default_mode == "owner_only" or reply_default_mode == "owner_only" or default_tool_owner_only):
                raise ValueError(f"policy owner_only configured but owners.{channel} is empty")

        for channel, channel_policy in self.policy.channels.items():
            if channel not in self.apply_channels:
                continue
            owners = self._owner_index.get(channel, frozenset())
            if not owners and self._channel_uses_owner_only(channel_policy):
                raise ValueError(
                    f"policy owner_only configured for {channel} but owners.{channel} is empty"
                )

    @staticmethod
    def _channel_uses_owner_only(channel_policy: Any) -> bool:
        if PolicyEngine._override_uses_owner_only(channel_policy.default):
            return True
        return any(PolicyEngine._override_uses_owner_only(ov) for ov in channel_policy.chats.values())

    @staticmethod
    def _override_uses_owner_only(override: ChatPolicyOverride) -> bool:
        who = override.who_can_talk.mode if override.who_can_talk else None
        rep = override.when_to_reply.mode if override.when_to_reply else None
        tool_owner_only = any(
            rule.mode == "owner_only"
            for rule in (override.tool_access or {}).values()
        )
        return who == "owner_only" or rep == "owner_only" or tool_owner_only

    def _validate_tools(self, known_tools: set[str]) -> None:
        for mode, allow, deny, path in self._iter_tool_policy_refs():
            if mode == "allowlist":
                unknown = sorted(set(allow) - known_tools)
                if unknown:
                    raise ValueError(f"unknown tools in allowlist at {path}: {unknown}")
            unknown_deny = sorted(set(deny) - known_tools)
            if unknown_deny:
                raise ValueError(f"unknown tools in deny list at {path}: {unknown_deny}")
        # Default owner tools may be absent from a trimmed deployment; evaluation
        # intersects with the registered tools, so only other names are typos.
        unknown_owner = sorted(set(self.policy.owner_tools) - known_tools - set(DEFAULT_OWNER_TOOLS))
        if unknown_owner:
            raise ValueError(f"unknown tools in ownerTools: {unknown_owner}")
        for tools, path in self._iter_tool_access_refs():
            unknown = sorted({tool.strip() for tool in tools if tool.strip()} - known_tools)
            if unknown:
                raise ValueError(f"unknown tools in toolAccess at {path}: {unknown}")

    def _validate_persona_paths(self) -> None:
        for persona_file, path in self._iter_persona_refs():
            if not persona_file:
                continue
            try:
                resolve_persona_path(persona_file, self.workspace)
            except ValueError as e:
                raise ValueError(f"invalid personaFile at {path}: {e}") from e

    def _iter_tool_policy_refs(self) -> list[tuple[str, list[str], list[str], str]]:
        refs: list[tuple[str, list[str], list[str], str]] = []
        d = self.policy.defaults.allowed_tools
        refs.append((d.mode, d.tools, d.deny, "defaults.allowedTools"))
        for channel, cp in self.policy.channels.items():
            if cp.default.allowed_tools:
                ad = cp.default.allowed_tools
                refs.append(
                    (
                        ad.mode or "all",
                        ad.tools or [],
                        ad.deny or [],
                        f"channels.{channel}.default.allowedTools",
                    )
                )
            for chat, ov in cp.chats.items():
                if ov.allowed_tools:
                    ao = ov.allowed_tools
                    refs.append(
                        (
                            ao.mode or "all",
                            ao.tools or [],
                            ao.deny or [],
                            f"channels.{channel}.chats.{chat}.allowedTools",
                        )
                    )
        return refs

    def _iter_tool_access_refs(self) -> list[tuple[list[str], str]]:
        refs: list[tuple[list[str], str]] = []
        refs.append((list(self.policy.defaults.tool_access.keys()), "defaults.toolAccess"))
        for channel, cp in self.policy.channels.items():
            if cp.default.tool_access:
                refs.append((list(cp.default.tool_access.keys()), f"channels.{channel}.default.toolAccess"))
            for chat, ov in cp.chats.items():
                if ov.tool_access:
                    refs.append((list(ov.tool_access.keys()), f"channels.{channel}.chats.{chat}.toolAccess"))
        return refs

    def _iter_persona_refs(self) -> list[tuple[str | None, str]]:
        refs: list[tuple[str | None, str]] = [(self.policy.defaults.persona_file, "defaults.personaFile")]
        for channel, cp in self.policy.channels.items():
            refs.append((cp.default.persona_file, f"channels.{channel}.default.personaFile"))
            for chat, ov in cp.chats.items():
                refs.append((ov.persona_file, f"channels.{channel}.chats.{chat}.personaFile"))
        return refs

    def resolve_policy(self, channel: str, chat_id: str) -> EffectivePolicy:
        """Return resolved policy in non-compiled form."""
        resolved = self.resolve_compiled_policy(channel, chat_id)
        return EffectivePolicy(
            who_can_talk_mode=resolved.who_can_talk_mode,
            who_can_talk_senders=sorted(resolved.who_can_talk_senders),
            when_to_reply_mode=resolved.when_to_reply_mode,
            when_to_reply_senders=sorted(resolved.when_to_reply_senders),
            blocked_senders=sorted(resolved.blocked_senders),
            allowed_tools_mode=resolved.allowed_tools_mode,
            allowed_tools_tools=sorted(resolved.allowed_tools_tools),
            allowed_tools_deny=sorted(resolved.allowed_tools_deny),
            tool_access={
                tool_name: {
                    "mode": rule.mode,
                    "senders": sorted(rule.senders),
                }
                for tool_name, rule in sorted(resolved.tool_access_rules.items())
            },
            persona_file=resolved.persona_file,
            model_profile=resolved.model_profile,
            voice_input_wake_phrases=sorted(resolved.voice_input_wake_phrases),
            voice_output_mode=resolved.voice_output_mode,
            voice_output_tts_route=resolved.voice_output_tts_route,
            voice_output_voice=resolved.voice_output_voice,
            voice_output_format=resolved.voice_output_format,
            voice_output_max_sentences=resolved.voice_output_max_sentences,
            voice_output_max_chars=resolved.voice_output_max_chars,
            talkative_cooldown_enabled=resolved.talkative_cooldown_enabled,
            talkative_cooldown_streak_threshold=resolved.talkative_cooldown_streak_threshold,
            talkative_cooldown_topic_overlap_threshold=resolved.talkative_cooldown_topic_overlap_threshold,
            talkative_cooldown_cooldown_seconds=resolved.talkative_cooldown_cooldown_seconds,
            talkative_cooldown_delay_seconds=resolved.talkative_cooldown_delay_seconds,
            talkative_cooldown_use_llm_message=resolved.talkative_cooldown_use_llm_message,
            talkative_cooldown_notice=resolved.talkative_cooldown_notice,
            reply_budget=dict(resolved.reply_budget),
            spontaneity_enabled=resolved.spontaneity_enabled,
            spontaneity_profile=resolved.spontaneity_profile,
            spontaneity_evening_reserve=resolved.spontaneity_evening_reserve,
            spontaneity_evening_starts_at=resolved.spontaneity_evening_starts_at,
            spontaneity_daily_cap=resolved.spontaneity_daily_cap,
            spontaneity_allowed_actions=(
                list(resolved.spontaneity_allowed_actions)
                if resolved.spontaneity_allowed_actions is not None
                else None
            ),
            spontaneity_preview=resolved.spontaneity_preview,
            spontaneity_quiet_hours_start=resolved.spontaneity_quiet_hours_start,
            spontaneity_quiet_hours_end=resolved.spontaneity_quiet_hours_end,
            contacts_disclosure=resolved.contacts_disclosure,
            memes=resolved.memes,
            polls=resolved.polls,
            group_reminders=resolved.group_reminders,
            decisions=resolved.decisions,
            knowledge_recall=resolved.knowledge_recall,
            reception_metrics=resolved.reception_metrics,
            reception_tuning=resolved.reception_tuning,
            session_history_limit=resolved.session_history_limit,
            participation=ParticipationPolicy.model_validate(
                resolved.participation.model_dump()
            ),
        )

    def resolve_participation(self, channel: str, chat_id: str) -> ParticipationPolicy:
        """Resolved participation policy: defaults -> channel default -> chat override."""
        value, _sources = self._participation_with_sources(channel, chat_id)
        return value

    def participation_sources(self, channel: str, chat_id: str) -> dict[str, str]:
        """Origin layer of every resolved participation field (inspection output)."""
        _value, sources = self._participation_with_sources(channel, chat_id)
        return sources

    def _participation_with_sources(
        self, channel: str, chat_id: str
    ) -> tuple[ParticipationPolicy, dict[str, str]]:
        """One validated merge path. Unvalidated dicts never become effective settings."""
        layers: list[tuple[str, ParticipationPolicyOverride]] = []
        channel_policy = self.policy.channels.get(channel)
        if channel_policy is not None:
            layers.append(
                (f"channels.{channel}.default.participation", channel_policy.default.participation)
                if channel_policy.default.participation is not None
                else (f"channels.{channel}.default.participation", ParticipationPolicyOverride())
            )
            chat_override = channel_policy.chats.get(chat_id)
            if chat_override is None:
                base, topic = split_topic_chat_id(chat_id)
                if topic is not None:
                    chat_override = channel_policy.chats.get(base)
            if chat_override is not None and chat_override.participation is not None:
                layers.append(
                    (
                        f"channels.{channel}.chats.{chat_id}.participation",
                        chat_override.participation,
                    )
                )
        current = self.policy.defaults.participation
        values: dict[str, Any] = {
            field_name: getattr(current, field_name) for field_name in _PARTICIPATION_FIELDS
        }
        sources: dict[str, str] = {
            field_name: "defaults.participation" for field_name in _PARTICIPATION_FIELDS
        }
        for layer_name, override in layers:
            for field_name in _PARTICIPATION_FIELDS:
                candidate = getattr(override, field_name)
                if candidate is None:
                    continue
                values[field_name] = candidate
                sources[field_name] = layer_name
        return ParticipationPolicy.model_validate(values), sources

    def resolve_participation_snapshot(
        self,
        channel: str,
        chat_id: str,
        *,
        processing_config: Any,
        activation_epoch: int = 1,
        policy_version: str = "",
        managed: bool = True,
        processing_shadowed: bool = False,
    ) -> ParticipationSnapshot:
        """Resolve the activation matrix into one snapshot (spec section 6.1).

        The snapshot reports ``invalid_reason`` instead of silently enabling a target
        whose dependencies (feature switch, opt-in, judge route, managed target,
        processing shadow, shadow lane) do not support it.
        """
        participation_config = getattr(processing_config, "participation", None)
        resolved = self.resolve_participation(channel, chat_id)
        sources = self.participation_sources(channel, chat_id)
        processing_enabled = bool(getattr(processing_config, "enabled", False))
        enabled = bool(getattr(participation_config, "enabled", False))
        shadow = bool(getattr(participation_config, "shadow", True))
        judge_route = str(getattr(participation_config, "judge_route", "") or "")
        invalid_reason = ""
        if enabled and not processing_enabled:
            invalid_reason = "processing_disabled"
        elif enabled and not judge_route.strip():
            invalid_reason = "missing_judge_route"
        elif enabled and resolved.enabled and not managed:
            invalid_reason = "target_not_managed"
        elif enabled and resolved.enabled and processing_shadowed:
            invalid_reason = "processing_shadow_conflict"
        return ParticipationSnapshot(
            channel=str(channel),
            chat_id=str(chat_id),
            enabled=enabled,
            shadow=shadow,
            judge_route=judge_route,
            judge_timeout_seconds=float(
                getattr(participation_config, "judge_timeout_seconds", 12.0)
            ),
            judge_max_input_tokens=int(
                getattr(participation_config, "judge_max_input_tokens", 4000)
            ),
            judge_max_output_tokens=int(
                getattr(participation_config, "judge_max_output_tokens", 256)
            ),
            context_window_minutes=int(
                getattr(participation_config, "context_window_minutes", 120)
            ),
            context_max_messages=int(getattr(participation_config, "context_max_messages", 40)),
            max_pending_chats=int(getattr(participation_config, "max_pending_chats", 64)),
            max_pending_source_refs=int(
                getattr(participation_config, "max_pending_source_refs", 64)
            ),
            max_pending_source_bytes=int(
                getattr(participation_config, "max_pending_source_bytes", 16_384)
            ),
            max_concurrent_decisions=int(
                getattr(participation_config, "max_concurrent_decisions", 2)
            ),
            max_reevaluations=int(getattr(participation_config, "max_reevaluations", 1)),
            opportunity_ttl_seconds=int(
                getattr(participation_config, "opportunity_ttl_seconds", 120)
            ),
            participation=resolved,
            policy_version=str(policy_version),
            activation_epoch=int(activation_epoch),
            sources=sources,
            invalid_reason=invalid_reason,
            context_mode=str(getattr(participation_config, "context_mode", "window")),
            comment_settle_seconds=float(getattr(participation_config, "comment_settle_seconds", 20)),
            conversation_min_messages=int(
                getattr(participation_config, "conversation_min_messages", 20)
            ),
        )

    @staticmethod
    def _sender_match(sender_primary: str, sender_aliases: list[str], allowed: frozenset[str]) -> bool:
        if not allowed:
            return False
        normalized = {
            normalize_identity_token(sender_primary),
            *[normalize_identity_token(a) for a in sender_aliases],
        }
        normalized.discard("")
        return any(item in allowed for item in normalized)

    def _owner_match(self, actor: ActorContext) -> bool:
        owners = self._owner_index.get(actor.channel, frozenset())
        return self._sender_match(actor.sender_primary, actor.sender_aliases, owners)

    def is_owner(self, actor: ActorContext) -> bool:
        """Public check: is the actor a configured owner for their channel?"""
        return self._owner_match(actor)

    def _evaluate_who_can_talk(self, actor: ActorContext, policy: _CompiledPolicy) -> tuple[bool, str]:
        mode = policy.who_can_talk_mode
        if mode == "everyone":
            return True, "who_can_talk:everyone"
        if mode == "allowlist":
            ok = self._sender_match(actor.sender_primary, actor.sender_aliases, policy.who_can_talk_senders)
            return ok, "who_can_talk:allowlist"
        if mode == "owner_only":
            return self._owner_match(actor), "who_can_talk:owner_only"
        return False, f"who_can_talk:unknown_mode:{mode}"

    def _evaluate_blocked_sender(self, actor: ActorContext, policy: _CompiledPolicy) -> tuple[bool, str]:
        blocked = self._sender_match(actor.sender_primary, actor.sender_aliases, policy.blocked_senders)
        return blocked, "blocked_sender"

    def _evaluate_when_to_reply(self, actor: ActorContext, policy: _CompiledPolicy) -> tuple[bool, str]:
        mode = policy.when_to_reply_mode
        if mode == "all":
            return True, "when_to_reply:all"
        if mode == "off":
            return False, "when_to_reply:off"
        if mode == "mention_only":
            if not actor.is_group:
                return True, "when_to_reply:mention_only_dm"
            if _FORWARD_COMMAND.fullmatch(str(actor.content or "").strip()):
                return True, "when_to_reply:explicit_command"
            if actor.mentioned_bot or actor.reply_to_bot:
                return True, "when_to_reply:mention_only_group"
            if actor.is_voice and _wake_phrase_match(actor.content, policy.voice_input_wake_phrases):
                return True, "when_to_reply:mention_only_group_voice_wake_phrase"
            return False, "when_to_reply:mention_only_group"
        if mode == "allowed_senders":
            ok = self._sender_match(actor.sender_primary, actor.sender_aliases, policy.when_to_reply_senders)
            return ok, "when_to_reply:allowed_senders"
        if mode == "owner_only":
            return self._owner_match(actor), "when_to_reply:owner_only"
        return False, f"when_to_reply:unknown_mode:{mode}"

    def _is_tool_allowed_for_actor(
        self,
        actor: ActorContext,
        tool_name: str,
        policy: _CompiledPolicy,
    ) -> bool:
        rule = policy.tool_access_rules.get(tool_name)
        if rule is None:
            return True
        if rule.mode == "everyone":
            return True
        if rule.mode == "allowlist":
            return self._sender_match(actor.sender_primary, actor.sender_aliases, rule.senders)
        if rule.mode == "owner_only":
            return self._owner_match(actor)
        return False

    def _resolve_allowed_tools(self, actor: ActorContext, policy: _CompiledPolicy, all_tools: set[str]) -> set[str]:
        if policy.allowed_tools_mode == "all":
            allowed = set(all_tools)
        else:
            allowed = set(policy.allowed_tools_tools)
        allowed -= set(policy.allowed_tools_deny)
        allowed &= all_tools
        # Guardrail: deny spawn whenever exec is denied.
        if "exec" not in allowed:
            allowed.discard("spawn")
        allowed = {tool for tool in allowed if self._is_tool_allowed_for_actor(actor, tool, policy)}
        if self.policy.owner_tools and self._owner_match(actor):
            allowed |= set(self.policy.owner_tools) & all_tools
        if not policy.memes:
            # Opt-in per chat: neither allowedTools nor ownerTools can switch memes on.
            allowed.discard(MEME_TOOL)
        if not policy.polls:
            # Same opt-in as memes: a poll speaks to the whole chat.
            allowed.discard(POLL_TOOL)
        if not policy.group_reminders:
            allowed.discard(GROUP_REMINDER_TOOL)
        if not policy.decisions:
            allowed.discard(DECISIONS_TOOL)
        return allowed

    def evaluate(self, actor: ActorContext, all_tools: set[str]) -> PolicyDecision:
        """Evaluate policy decision for an actor."""
        if actor.channel not in self.apply_channels:
            return PolicyDecision(
                accept_message=True,
                should_respond=True,
                allowed_tools=set(all_tools),
                persona_file=None,
                reason="policy_not_applied",
            )

        policy = self.resolve_compiled_policy(actor.channel, actor.chat_id)
        is_blocked, blocked_reason = self._evaluate_blocked_sender(actor, policy)
        if is_blocked:
            return PolicyDecision(
                accept_message=False,
                should_respond=False,
                allowed_tools=set(),
                persona_file=policy.persona_file,
                reason=blocked_reason,
            )

        accepted, accept_reason = self._evaluate_who_can_talk(actor, policy)
        if not accepted:
            return PolicyDecision(
                accept_message=False,
                should_respond=False,
                allowed_tools=set(),
                persona_file=policy.persona_file,
                reason=accept_reason,
            )

        should_respond, reply_reason = self._evaluate_when_to_reply(actor, policy)
        if not should_respond:
            return PolicyDecision(
                accept_message=True,
                should_respond=False,
                allowed_tools=set(),
                persona_file=policy.persona_file,
                reason=reply_reason,
            )

        return PolicyDecision(
            accept_message=True,
            should_respond=True,
            allowed_tools=self._resolve_allowed_tools(actor, policy, all_tools),
            persona_file=policy.persona_file,
            reason=f"{accept_reason}|{reply_reason}",
        )

    def persona_text(self, persona_file: str | None) -> str | None:
        """Load persona text for a decision."""
        return load_persona_text(persona_file, self.workspace)

