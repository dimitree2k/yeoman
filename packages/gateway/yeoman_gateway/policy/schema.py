"""Policy schema for per-channel and per-chat access control."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator


class PolicyModel(BaseModel):
    """Base model with strict config parsing."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


WhoCanTalkMode = Literal["everyone", "allowlist", "owner_only"]
WhenToReplyMode = Literal["all", "mention_only", "allowed_senders", "owner_only", "off"]
AllowedToolsMode = Literal["all", "allowlist"]
ToolAccessMode = Literal["everyone", "allowlist", "owner_only"]
VoiceOutputMode = Literal["text", "in_kind", "always", "off"]
LongFormBypassMode = Literal["off", "owner_only", "always"]
ActionType = Literal[
    "answer_open_question",
    "surface_memory",
    "correct_error",
    "share_opinion",
    "light_humor",
    "cold_joke",
    "observation",
    "contrarian",
]
PreviewMode = Literal["none", "owner_dm"]


class WhoCanTalkPolicy(PolicyModel):
    """Who is allowed to send messages to the bot."""

    mode: WhoCanTalkMode = "everyone"
    senders: list[str] = Field(default_factory=list)


class WhoCanTalkPolicyOverride(PolicyModel):
    """Partial override for who-can-talk policy."""

    mode: WhoCanTalkMode | None = None
    senders: list[str] | None = None


class WhenToReplyPolicy(PolicyModel):
    """When the bot should respond after a message is accepted."""

    mode: WhenToReplyMode = "all"
    senders: list[str] = Field(default_factory=list)


class WhenToReplyPolicyOverride(PolicyModel):
    """Partial override for when-to-reply policy."""

    mode: WhenToReplyMode | None = None
    senders: list[str] | None = None


class AllowedToolsPolicy(PolicyModel):
    """Which tools the model can call in this context."""

    mode: AllowedToolsMode = "all"
    tools: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)


class AllowedToolsPolicyOverride(PolicyModel):
    """Partial override for allowed-tools policy."""

    mode: AllowedToolsMode | None = None
    tools: list[str] | None = None
    deny: list[str] | None = None


class BlockedSendersPolicy(PolicyModel):
    """Explicit sender deny-list evaluated before whoCanTalk."""

    senders: list[str] = Field(default_factory=list)


class BlockedSendersPolicyOverride(PolicyModel):
    """Partial override for blocked senders deny-list."""

    senders: list[str] | None = None


class ToolAccessRule(PolicyModel):
    """Per-tool sender access rule."""

    mode: ToolAccessMode = "everyone"
    senders: list[str] = Field(default_factory=list)


class ToolAccessRuleOverride(PolicyModel):
    """Partial override for per-tool sender access rule."""

    mode: ToolAccessMode | None = None
    senders: list[str] | None = None


class VoiceInputPolicy(PolicyModel):
    """Voice input settings for a chat."""

    wake_phrases: list[str] = Field(default_factory=list, alias="wakePhrases")


class VoiceInputPolicyOverride(PolicyModel):
    """Partial override for voice input settings."""

    wake_phrases: list[str] | None = Field(default=None, alias="wakePhrases")


class VoiceOutputPolicy(PolicyModel):
    """Voice output settings for a chat."""

    mode: VoiceOutputMode = "text"
    tts_route: str = Field(default="tts.speak", alias="ttsRoute")
    voice: str = "alloy"
    format: str = "opus"
    max_sentences: int = Field(default=4, alias="maxSentences", ge=1)
    max_chars: int = Field(default=750, alias="maxChars", ge=1)


class VoiceOutputPolicyOverride(PolicyModel):
    """Partial override for voice output settings."""

    mode: VoiceOutputMode | None = None
    tts_route: str | None = Field(default=None, alias="ttsRoute")
    voice: str | None = None
    format: str | None = None
    max_sentences: int | None = Field(default=None, alias="maxSentences", ge=1)
    max_chars: int | None = Field(default=None, alias="maxChars", ge=1)


class VoicePolicy(PolicyModel):
    """Voice policy settings for a chat (input + output)."""

    input: VoiceInputPolicy = Field(default_factory=VoiceInputPolicy)
    output: VoiceOutputPolicy = Field(default_factory=VoiceOutputPolicy)


class VoicePolicyOverride(PolicyModel):
    """Partial override for voice policy settings."""

    input: VoiceInputPolicyOverride | None = None
    output: VoiceOutputPolicyOverride | None = None


class TalkativeCooldownPolicy(PolicyModel):
    """Playful cooldown behavior for very long same-topic back-and-forth in groups."""

    enabled: bool = False
    streak_threshold: int = Field(default=7, alias="streakThreshold", ge=3, le=30)
    topic_overlap_threshold: float = Field(default=0.34, alias="topicOverlapThreshold", ge=0.0, le=1.0)
    cooldown_seconds: int = Field(default=900, alias="cooldownSeconds", ge=10, le=86_400)
    delay_seconds: float = Field(default=2.5, alias="delaySeconds", ge=0.0, le=30.0)
    use_llm_message: bool = Field(default=False, alias="useLlmMessage")
    #: Send the playful cooldown notice; False makes the cooldown silent but still active.
    notice: bool = True


class TalkativeCooldownPolicyOverride(PolicyModel):
    """Partial override for talkative-cooldown behavior."""

    enabled: bool | None = None
    streak_threshold: int | None = Field(default=None, alias="streakThreshold", ge=3, le=30)
    topic_overlap_threshold: float | None = Field(
        default=None, alias="topicOverlapThreshold", ge=0.0, le=1.0
    )
    cooldown_seconds: int | None = Field(default=None, alias="cooldownSeconds", ge=10, le=86_400)
    delay_seconds: float | None = Field(default=None, alias="delaySeconds", ge=0.0, le=30.0)
    use_llm_message: bool | None = Field(default=None, alias="useLlmMessage")
    notice: bool | None = None


class ReplyBudgetPolicy(PolicyModel):
    """Per-chat answer-length budget for group replies."""

    enabled: bool = False
    targets: dict[str, int] = Field(
        default_factory=lambda: {
            "social_one_liner": 180,
            "one_liner": 220,
            "short_take": 420,
            "repair": 700,
            "researched_answer": 1200,
        }
    )
    hard_max_chars: int = Field(default=600, alias="hardMaxChars", ge=1)
    long_form_max_chars: int = Field(default=2200, alias="longFormMaxChars", ge=1)
    long_form_bypass: LongFormBypassMode = Field(default="owner_only", alias="longFormBypass")
    session_history_limit: int | None = Field(default=None, alias="sessionHistoryLimit", ge=1, le=100)
    # Load old policies without failing; ambient count is owned by channel config only.
    ambient_window_limit: int | None = Field(default=None, alias="ambientWindowLimit", ge=1, le=50)


class ReplyBudgetPolicyOverride(PolicyModel):
    """Partial override for per-chat answer-length budgets."""

    enabled: bool | None = None
    targets: dict[str, int] | None = None
    hard_max_chars: int | None = Field(default=None, alias="hardMaxChars", ge=1)
    long_form_max_chars: int | None = Field(default=None, alias="longFormMaxChars", ge=1)
    long_form_bypass: LongFormBypassMode | None = Field(default=None, alias="longFormBypass")
    session_history_limit: int | None = Field(default=None, alias="sessionHistoryLimit", ge=1, le=100)
    # Backward-compatible no-op; answer length must not discard input context.
    ambient_window_limit: int | None = Field(default=None, alias="ambientWindowLimit", ge=1, le=50)


class SpontaneityPolicy(PolicyModel):
    """Per-chat eligibility and safety policy for proactive speakups."""

    enabled: bool = False
    profile: str = "off"
    daily_cap: int | None = Field(default=None, alias="dailyCap", ge=0, le=10)
    evening_reserve: int = Field(default=0, alias="eveningReserve", ge=0, le=10)
    evening_starts_at: str = Field(default='18:00', alias="eveningStartsAt", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    allowed_actions: list[ActionType] | None = Field(default=None, alias="allowedActions")
    preview: PreviewMode | None = None
    quiet_hours_start: str | None = Field(default=None, alias="quietHoursStart")
    quiet_hours_end: str | None = Field(default=None, alias="quietHoursEnd")

    @model_validator(mode="after")
    def validate_evening_reserve(self):
        if self.daily_cap is not None and (self.evening_reserve or 0) > self.daily_cap:
            raise ValueError("eveningReserve must not exceed dailyCap")
        return self



class SpontaneityPolicyOverride(PolicyModel):
    """Partial override for proactive speakup policy."""

    enabled: bool | None = None
    profile: str | None = None
    daily_cap: int | None = Field(default=None, alias="dailyCap", ge=0, le=10)
    evening_reserve: int | None = Field(default=None, alias="eveningReserve", ge=0, le=10)
    evening_starts_at: str | None = Field(default=None, alias="eveningStartsAt", pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    allowed_actions: list[ActionType] | None = Field(default=None, alias="allowedActions")
    preview: PreviewMode | None = None
    quiet_hours_start: str | None = Field(default=None, alias="quietHoursStart")
    quiet_hours_end: str | None = Field(default=None, alias="quietHoursEnd")

    @model_validator(mode="after")
    def validate_evening_reserve(self):
        if self.daily_cap is not None and (self.evening_reserve or 0) > self.daily_cap:
            raise ValueError("eveningReserve must not exceed dailyCap")
        return self



#: Owner-authored default participation guidance (participation spec section 6). The
#: spec default lives in one place so policy inspection and the judge cannot drift.
DEFAULT_PARTICIPATION_GUIDANCE = (
    "Join when you can add a specific, relevant contribution or fitting brief social "
    "response. Consider whether a reply is actually useful even when it relates to you. "
    "Prefer a reaction for acknowledgment when appropriate. Do not chase unanswered "
    "posts, explain jokes after laughter, or interrupt an exchange directed at another "
    "person without a good reason. Yield when the exchange closes or moves on."
)

#: Bounds enforced on the owner-authored guidance string.
MAX_PARTICIPATION_GUIDANCE_CHARS = 4000


class ParticipationPolicy(PolicyModel):
    """Resolved per-chat autonomous participation policy (participation spec section 6).

    ``enabled`` is the explicit per-chat opt-in. ``all``/``mention_only`` no longer
    determine participation for an opted-in autonomous chat; they stay meaningful for
    every non-migrated chat. Off, who-can-talk, blocked senders, reply-action vetoes
    and tool permissions remain hard constraints everywhere.
    """

    enabled: bool = False
    guidance: str = DEFAULT_PARTICIPATION_GUIDANCE
    allow_initiation: bool = Field(default=True, alias="allowInitiation")
    allow_continuation: bool = Field(default=True, alias="allowContinuation")
    allow_reactions: bool = Field(default=True, alias="allowReactions")
    max_unaddressed_judge_calls_per_hour: int = Field(
        default=12, alias="maxUnaddressedJudgeCallsPerHour", ge=0, le=120
    )
    continuation_judge_reserve: int = Field(
        default=4, alias="continuationJudgeReserve", ge=0
    )
    min_unaddressed_judge_gap_seconds: int = Field(
        default=30, alias="minUnaddressedJudgeGapSeconds", ge=0, le=3600
    )
    max_unsolicited_comments_per_window: int = Field(
        default=3, alias="maxUnsolicitedCommentsPerWindow", ge=0, le=20
    )
    comment_window_minutes: int = Field(
        default=30, alias="commentWindowMinutes", ge=1, le=1440
    )
    max_reactions_per_window: int = Field(
        default=6, alias="maxReactionsPerWindow", ge=0, le=60
    )
    #: Message spacing on top of the time window: after a reaction, at least this many
    #: new messages must arrive before the next one. ``0`` disables the rule.
    min_messages_between_reactions: int = Field(
        default=0, alias="minMessagesBetweenReactions", ge=0, le=100
    )
    #: Lets the judge post a meme or sticker on its own. Off unless the chat opts in.
    auto_memes: bool = Field(default=False, alias="autoMemes")
    #: Hard caps; the judge is asked to stay well below them (rolling 7 days / 24 hours).
    max_memes_per_week: int = Field(default=3, alias="maxMemesPerWeek", ge=0, le=14)
    max_stickers_per_day: int = Field(default=2, alias="maxStickersPerDay", ge=0, le=10)
    #: New messages required after an autonomous meme or sticker before the next one.
    min_messages_between_memes: int = Field(
        default=15, alias="minMessagesBetweenMemes", ge=0, le=500
    )

    @field_validator("guidance")
    @classmethod
    def _validate_guidance(cls, value: str) -> str:
        text = str(value or "")
        if len(text) > MAX_PARTICIPATION_GUIDANCE_CHARS:
            raise ValueError(
                "participation.guidance must not exceed "
                f"{MAX_PARTICIPATION_GUIDANCE_CHARS} characters"
            )
        return text

    @model_validator(mode="after")
    def _validate_reserve(self) -> "ParticipationPolicy":
        if self.continuation_judge_reserve > self.max_unaddressed_judge_calls_per_hour:
            raise ValueError(
                "participation.continuationJudgeReserve must not exceed "
                "maxUnaddressedJudgeCallsPerHour"
            )
        return self


class ParticipationPolicyOverride(PolicyModel):
    """Partial override at channel-default or specific-chat level.

    An absent field inherits; an explicit empty list clears. Guidance inherits as one
    string and is never concatenated with the layer below it.
    """

    enabled: bool | None = None
    guidance: str | None = None
    allow_initiation: bool | None = Field(default=None, alias="allowInitiation")
    allow_continuation: bool | None = Field(default=None, alias="allowContinuation")
    allow_reactions: bool | None = Field(default=None, alias="allowReactions")
    max_unaddressed_judge_calls_per_hour: int | None = Field(
        default=None, alias="maxUnaddressedJudgeCallsPerHour", ge=0, le=120
    )
    continuation_judge_reserve: int | None = Field(
        default=None, alias="continuationJudgeReserve", ge=0
    )
    min_unaddressed_judge_gap_seconds: int | None = Field(
        default=None, alias="minUnaddressedJudgeGapSeconds", ge=0, le=3600
    )
    max_unsolicited_comments_per_window: int | None = Field(
        default=None, alias="maxUnsolicitedCommentsPerWindow", ge=0, le=20
    )
    comment_window_minutes: int | None = Field(
        default=None, alias="commentWindowMinutes", ge=1, le=1440
    )
    max_reactions_per_window: int | None = Field(
        default=None, alias="maxReactionsPerWindow", ge=0, le=60
    )
    min_messages_between_reactions: int | None = Field(
        default=None, alias="minMessagesBetweenReactions", ge=0, le=100
    )
    auto_memes: bool | None = Field(default=None, alias="autoMemes")
    max_memes_per_week: int | None = Field(
        default=None, alias="maxMemesPerWeek", ge=0, le=14
    )
    max_stickers_per_day: int | None = Field(
        default=None, alias="maxStickersPerDay", ge=0, le=10
    )
    min_messages_between_memes: int | None = Field(
        default=None, alias="minMessagesBetweenMemes", ge=0, le=500
    )

    @field_validator("guidance")
    @classmethod
    def _validate_guidance(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value)
        if len(text) > MAX_PARTICIPATION_GUIDANCE_CHARS:
            raise ValueError(
                "participation.guidance must not exceed "
                f"{MAX_PARTICIPATION_GUIDANCE_CHARS} characters"
            )
        return text

    @model_validator(mode="after")
    def _validate_reserve_within_quota(self) -> "ParticipationPolicyOverride":
        """Reject a candidate whose reserve exceeds the quota it protects.

        Checked on the candidate itself so an invalid reload is refused even when a
        different layer would have supplied the missing half of the pair.
        """
        quota = self.max_unaddressed_judge_calls_per_hour
        reserve = self.continuation_judge_reserve
        if quota is not None and reserve is not None and reserve > quota:
            raise ValueError(
                "participation.continuationJudgeReserve must not exceed "
                "maxUnaddressedJudgeCallsPerHour"
            )
        return self


class ChatPolicy(PolicyModel):
    """Resolved chat policy (no optional fields)."""

    who_can_talk: WhoCanTalkPolicy = Field(default_factory=WhoCanTalkPolicy, alias="whoCanTalk")
    when_to_reply: WhenToReplyPolicy = Field(default_factory=WhenToReplyPolicy, alias="whenToReply")
    blocked_senders: BlockedSendersPolicy = Field(
        default_factory=BlockedSendersPolicy, alias="blockedSenders"
    )
    allowed_tools: AllowedToolsPolicy = Field(
        default_factory=AllowedToolsPolicy, alias="allowedTools"
    )
    tool_access: dict[str, ToolAccessRule] = Field(default_factory=dict, alias="toolAccess")
    group_tags: list[str] = Field(default_factory=list, alias="groupTags")
    persona_file: str | None = Field(default=None, alias="personaFile")
    model_profile: str | None = Field(default=None, alias="modelProfile")
    voice: VoicePolicy = Field(default_factory=VoicePolicy)
    talkative_cooldown: TalkativeCooldownPolicy = Field(
        default_factory=TalkativeCooldownPolicy, alias="talkativeCooldown"
    )
    reply_budget: ReplyBudgetPolicy = Field(default_factory=ReplyBudgetPolicy, alias="replyBudget")
    spontaneity: SpontaneityPolicy = Field(default_factory=SpontaneityPolicy)
    participation: ParticipationPolicy = Field(default_factory=ParticipationPolicy)
    contacts_disclosure: bool = Field(default=False, alias="contactsDisclosure")
    #: Opt-in switch for the make_meme tool; off unless a chat or channel enables it.
    memes: bool = False
    #: Opt-in switch for the poll tool; off unless a chat or channel enables it.
    polls: bool = False
    #: Opt-in switch for the group_reminder tool; off unless a chat or channel enables it.
    group_reminders: bool = Field(default=False, alias="groupReminders")
    #: Opt-in switch for the decisions tool; off unless a chat or channel enables it.
    decisions: bool = False
    #: Group reply recall opt-in when the global Knowledge recall switch is off.
    knowledge_recall: bool = Field(default=False, alias="knowledgeRecall")
    #: Opt-in switch for reception measurement (sentiment.db); off unless a chat enables it.
    reception_metrics: bool = Field(default=False, alias="receptionMetrics")
    #: Opt-in switch for reception self-tuning (stance notes and lessons). It only has an
    #: effect where ``receptionMetrics`` is also on.
    reception_tuning: bool = Field(default=False, alias="receptionTuning")
    session_history_limit: int | None = Field(default=None, alias="sessionHistoryLimit")


class ChatPolicyOverride(PolicyModel):
    """Partial override at channel-default or specific-chat level."""

    comment: str | None = Field(default=None, alias="comment")
    persona_file: str | None = Field(default=None, alias="personaFile")
    model_profile: str | None = Field(default=None, alias="modelProfile")
    who_can_talk: WhoCanTalkPolicyOverride | None = Field(default=None, alias="whoCanTalk")
    when_to_reply: WhenToReplyPolicyOverride | None = Field(default=None, alias="whenToReply")
    blocked_senders: BlockedSendersPolicyOverride | None = Field(
        default=None, alias="blockedSenders"
    )
    allowed_tools: AllowedToolsPolicyOverride | None = Field(default=None, alias="allowedTools")
    tool_access: dict[str, ToolAccessRuleOverride] | None = Field(default=None, alias="toolAccess")
    group_tags: list[str] | None = Field(default=None, alias="groupTags")
    voice: VoicePolicyOverride | None = None
    talkative_cooldown: TalkativeCooldownPolicyOverride | None = Field(
        default=None, alias="talkativeCooldown"
    )
    reply_budget: ReplyBudgetPolicyOverride | None = Field(default=None, alias="replyBudget")
    spontaneity: SpontaneityPolicyOverride | None = None
    participation: ParticipationPolicyOverride | None = None
    contacts_disclosure: bool | None = Field(default=None, alias="contactsDisclosure")
    memes: bool | None = None
    polls: bool | None = None
    group_reminders: bool | None = Field(default=None, alias="groupReminders")
    decisions: bool | None = None
    #: Per-chat group reply Knowledge recall opt-in; membership proof remains mandatory.
    knowledge_recall: bool | None = Field(default=None, alias="knowledgeRecall")
    #: Per-chat reception measurement opt-in; the owner sets it for selected groups.
    reception_metrics: bool | None = Field(default=None, alias="receptionMetrics")
    #: Per-chat reception self-tuning opt-in; effective only beside ``receptionMetrics``.
    reception_tuning: bool | None = Field(default=None, alias="receptionTuning")
    session_history_limit: int | None = Field(default=None, alias="sessionHistoryLimit", ge=1, le=100)


class ChannelPolicy(PolicyModel):
    """Per-channel policy section."""

    default: ChatPolicyOverride = Field(default_factory=ChatPolicyOverride)
    chats: dict[str, ChatPolicyOverride] = Field(default_factory=dict)


class RuntimePolicy(PolicyModel):
    """Runtime behavior for policy handling."""

    reload_on_change: bool = Field(default=True, alias="reloadOnChange")
    reload_check_interval_seconds: float = Field(
        default=1.0, alias="reloadCheckIntervalSeconds", ge=0.1
    )
    feature_flags: dict[str, bool] = Field(default_factory=dict, alias="featureFlags")
    admin_command_rate_limit_per_minute: int = Field(
        default=30, alias="adminCommandRateLimitPerMinute", ge=1
    )
    admin_require_confirm_for_risky: bool = Field(
        default=False, alias="adminRequireConfirmForRisky"
    )


def _default_owners() -> dict[str, list[str]]:
    return {
        "telegram": [],
        "whatsapp": [],
    }


def _default_policy_defaults() -> ChatPolicy:
    # Conservative baseline for remote chat channels.
    return ChatPolicy.model_validate(
        {
            "allowedTools": {
                "mode": "allowlist",
                "tools": ["list_dir", "read_file", "web_search", "web_fetch"],
                "deny": [],
            }
        }
    )


def _default_channels() -> dict[str, ChannelPolicy]:
    def mention_only_default() -> ChatPolicyOverride:
        return ChatPolicyOverride.model_validate(
            {
                "whenToReply": {"mode": "mention_only", "senders": []},
            }
        )

    return {
        "telegram": ChannelPolicy(
            default=mention_only_default(),
            chats={},
        ),
        "whatsapp": ChannelPolicy(
            default=mention_only_default(),
            chats={},
        ),
    }


FileAccessMode = Literal["read", "read-write"]


class FileAccessGrantPolicy(PolicyModel):
    """Single scoped file-access grant."""

    id: str
    path: str
    recursive: bool = True
    mode: FileAccessMode = "read"
    description: str = ""

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        raw = str(value or "").strip()
        if not raw:
            raise ValueError("grant path must not be empty")
        expanded = Path(raw).expanduser()
        if not expanded.is_absolute():
            raise ValueError(f"grant path must be absolute (got: {value})")
        resolved = expanded.resolve()
        return resolved.as_posix()


class FileAccessPolicy(PolicyModel):
    """Scoped file-access grants for owner sessions."""

    grants: list[FileAccessGrantPolicy] = Field(default_factory=list)
    blocked_paths: list[str] = Field(default_factory=list, alias="blockedPaths")
    blocked_patterns: list[str] = Field(default_factory=list, alias="blockedPatterns")
    owner_only: bool = Field(default=True, alias="ownerOnly")
    audit: bool = True

    @field_validator("blocked_paths")
    @classmethod
    def _validate_blocked_paths(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            raw = str(value or "").strip()
            if not raw:
                raise ValueError("blocked path must not be empty")
            expanded = Path(raw).expanduser()
            if not expanded.is_absolute():
                raise ValueError(f"blocked path must be absolute (got: {value})")
            resolved = expanded.resolve()
            normalized.append(resolved.as_posix())
        return normalized

    @model_validator(mode="after")
    def _validate_unique_grant_ids(self) -> "FileAccessPolicy":
        seen: set[str] = set()
        for grant in self.grants:
            if grant.id in seen:
                raise ValueError(f"duplicate fileAccess grant id: {grant.id}")
            seen.add(grant.id)
        return self


class CapabilityQuotaPolicy(PolicyModel):
    """Cooldown for one globally keyed expensive capability."""

    cooldown_seconds: StrictInt = Field(default=86_400, alias="cooldownSeconds", gt=0)


#: Read-only web capabilities the owner keeps in every chat, whatever the chat allowlist.
DEFAULT_OWNER_TOOLS: tuple[str, ...] = (
    "web_search",
    "web_fetch",
    "web_map",
    "web_crawl",
    "deep_research",
    "youtube_transcript",
    "video_understand",
    "browse",
)


class PolicyConfig(PolicyModel):
    """Root policy configuration."""

    version: int = 2
    owners: dict[str, list[str]] = Field(default_factory=_default_owners)
    # Fully qualified owner principals ("channel:value"). Declaring them replaces the
    # owners-derived fallback used by the Knowledge admin/owner paths; an absent key
    # stays empty so a policy file without it behaves exactly as before. Values are
    # stored verbatim: normalization happens at the resolution site, not here.
    admin_principals: list[str] = Field(default_factory=list)
    runtime: RuntimePolicy = Field(default_factory=RuntimePolicy)
    defaults: ChatPolicy = Field(default_factory=_default_policy_defaults)
    # Tools granted to a configured owner on top of each chat's resolved tool set, so the
    # owner can research from any chat. Other senders are unaffected; [] turns this off.
    owner_tools: list[str] = Field(default_factory=lambda: list(DEFAULT_OWNER_TOOLS), alias="ownerTools")
    channels: dict[str, ChannelPolicy] = Field(default_factory=_default_channels)
    file_access: FileAccessPolicy | None = Field(default=None, alias="fileAccess")
    capability_quotas: dict[str, CapabilityQuotaPolicy] = Field(
        default_factory=dict, alias="capabilityQuotas"
    )

    @field_validator("admin_principals")
    @classmethod
    def _validate_admin_principals(cls, values: list[str]) -> list[str]:
        """Each entry names one channel-qualified principal, exactly once."""
        seen: set[str] = set()
        for value in values:
            token = str(value).strip()
            channel, separator, rest = token.partition(":")
            if not separator or not channel.strip() or not rest.strip():
                raise ValueError(
                    f"admin_principals entry must be 'channel:value': {value!r}"
                )
            if token in seen:
                raise ValueError(f"duplicate admin_principals entry: {token}")
            seen.add(token)
        return values

    @field_validator("capability_quotas")
    @classmethod
    def _validate_capability_quota_names(
        cls, values: dict[str, CapabilityQuotaPolicy]
    ) -> dict[str, CapabilityQuotaPolicy]:
        supported = {"deep_research", "trading_guru"}
        unknown = sorted(set(values) - supported)
        if unknown:
            raise ValueError(f"unsupported capability quota: {unknown[0]}")
        return values
