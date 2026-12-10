"""Configuration schema using Pydantic."""

from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, EnvSettingsSource, PydanticBaseSettingsSource

from yeoman_shared.config.defaults import (
    DEFAULT_KNOWLEDGE,
    DEFAULT_MEMORY,
    DEFAULT_PROCESSING_DB_PATH,
    DEFAULT_SECURITY,
    DEFAULT_WHATSAPP_MEDIA,
    DEFAULT_WHATSAPP_REPLY_CONTEXT,
    default_model_profiles,
    default_model_routes,
)
from yeoman_shared.reactions import DEFAULT_REACTION_EMOJIS, looks_like_emoji


def _default_model_profiles() -> dict[str, "ModelProfile"]:
    return {
        name: ModelProfile.model_validate(payload)
        for name, payload in default_model_profiles().items()
    }


class ModelProfile(BaseModel):
    """One model profile used for a specific capability route.

    Supports fallback chains: when the primary model fails (429/5xx),
    the router tries each fallback in order. Cooldown tracking prevents
    repeated failures from overwhelming degraded providers.
    """

    model_config = ConfigDict(extra="ignore")

    kind: Literal["chat", "vision", "asr", "ocr", "video", "embedding", "tts", "image"]
    model: str | None = None
    provider: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    timeout_ms: int | None = None
    # Fallback chain: list of profile names to try if this profile fails
    fallback: list[str] = Field(default_factory=list)
    # Cooldown seconds after a 429/5xx error before retrying this profile
    cooldown_seconds: int = 60
    # OpenRouter reasoning tokens config: {enabled, effort, max_tokens, exclude}
    reasoning: dict[str, Any] | None = None
    # Embedding profiles: vector size to request (models with adjustable output size)
    dimensions: int | None = Field(default=None, gt=0)
    # Optional override, only to ask for less than the provider supports. Unset, the
    # route uses the strictest mode the provider accepts (gateway provider registry).
    structured_output: Literal["json_schema_strict", "json_object", "prompt_only"] | None = None


class ModelRoutingConfig(BaseModel):
    """Capability-oriented model routing configuration."""

    model_config = ConfigDict(extra="ignore")

    profiles: dict[str, ModelProfile] = Field(default_factory=_default_model_profiles)
    routes: dict[str, str] = Field(default_factory=default_model_routes)

    @model_validator(mode="after")
    def _validate_routes(self) -> "ModelRoutingConfig":
        # Normalize route values (profile references) to snake_case so that
        # camelCase values in JSON match profile keys converted by convert_keys().
        from yeoman_shared.config.loader import camel_to_snake

        self.routes = {key: camel_to_snake(val) for key, val in self.routes.items()}
        missing = sorted({name for name in self.routes.values() if name not in self.profiles})
        if missing:
            raise ValueError("models.routes references unknown profiles: " + ", ".join(missing))
        return self


class WhatsAppMediaConfig(BaseModel):
    """WhatsApp media processing and retention settings."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_WHATSAPP_MEDIA["enabled"])
    incoming_dir: str = str(DEFAULT_WHATSAPP_MEDIA["incoming_dir"])
    outgoing_dir: str = str(DEFAULT_WHATSAPP_MEDIA["outgoing_dir"])
    retention_days: int = int(DEFAULT_WHATSAPP_MEDIA["retention_days"])
    image_retention_days: int = int(DEFAULT_WHATSAPP_MEDIA["image_retention_days"])
    video_retention_days: int = int(DEFAULT_WHATSAPP_MEDIA["video_retention_days"])
    describe_images: bool = bool(DEFAULT_WHATSAPP_MEDIA["describe_images"])
    pass_image_to_assistant: bool = bool(DEFAULT_WHATSAPP_MEDIA["pass_image_to_assistant"])
    max_image_bytes_mb: int = int(DEFAULT_WHATSAPP_MEDIA["max_image_bytes_mb"])
    persist_incoming_audio: bool = bool(DEFAULT_WHATSAPP_MEDIA["persist_incoming_audio"])
    transcribe_audio: bool = bool(DEFAULT_WHATSAPP_MEDIA["transcribe_audio"])
    max_audio_bytes_mb: int = int(DEFAULT_WHATSAPP_MEDIA["max_audio_bytes_mb"])
    delete_audio_after_transcription: bool = bool(
        DEFAULT_WHATSAPP_MEDIA["delete_audio_after_transcription"]
    )
    max_asr_concurrency: int = Field(
        default=int(DEFAULT_WHATSAPP_MEDIA["max_asr_concurrency"]), ge=1
    )
    max_tts_concurrency: int = Field(
        default=int(DEFAULT_WHATSAPP_MEDIA["max_tts_concurrency"]), ge=1
    )
    describe_videos: bool = bool(DEFAULT_WHATSAPP_MEDIA["describe_videos"])
    #: Watch Instagram/TikTok post links when they arrive, so everyone reading the chat
    #: later (judge, writer, summaries) knows what the shared post is about.
    describe_video_links: bool = bool(DEFAULT_WHATSAPP_MEDIA["describe_video_links"])
    max_video_bytes_mb: int = int(DEFAULT_WHATSAPP_MEDIA["max_video_bytes_mb"])
    delete_video_after_description: bool = bool(
        DEFAULT_WHATSAPP_MEDIA["delete_video_after_description"]
    )
    describe_stickers: bool = bool(DEFAULT_WHATSAPP_MEDIA["describe_stickers"])
    delete_sticker_after_description: bool = bool(
        DEFAULT_WHATSAPP_MEDIA["delete_sticker_after_description"]
    )
    persist_incoming_documents: bool = bool(
        DEFAULT_WHATSAPP_MEDIA["persist_incoming_documents"]
    )
    max_document_bytes_mb: int = int(DEFAULT_WHATSAPP_MEDIA["max_document_bytes_mb"])
    max_document_text_pages: int = int(DEFAULT_WHATSAPP_MEDIA["max_document_text_pages"])
    max_document_prompt_chars: int = int(DEFAULT_WHATSAPP_MEDIA["max_document_prompt_chars"])
    ocr_images: bool = bool(DEFAULT_WHATSAPP_MEDIA["ocr_images"])

    @property
    def incoming_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "incoming_dir")

    @property
    def outgoing_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "outgoing_dir")


class WhatsAppConfig(BaseModel):
    """WhatsApp channel configuration."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    bridge_url: str = "ws://localhost:3001"
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 3001
    bridge_token: str = ""
    bridge_auto_repair: bool = True
    bridge_startup_timeout_ms: int = 15000
    auth_dir: str = "~/.yeoman/secrets/whatsapp-auth"
    debounce_ms: int = 0
    debounce_media_ms: int = 500
    read_receipts: bool = True
    accept_from_me: bool = False
    media_max_mb: int = 50
    max_dedupe_entries: int = 5000
    max_debounce_buckets: int = 2000
    reconnect_initial_ms: int = 1000
    reconnect_max_ms: int = 30000
    reconnect_factor: float = 2.0
    reconnect_jitter: float = 0.25
    reconnect_max_attempts: int = 0  # 0 means unlimited retries
    max_payload_bytes: int = 262144
    reply_context_window_limit: int = int(DEFAULT_WHATSAPP_REPLY_CONTEXT["window_limit"])
    reply_context_line_max_chars: int = int(DEFAULT_WHATSAPP_REPLY_CONTEXT["line_max_chars"])
    ambient_window_limit: int = int(DEFAULT_WHATSAPP_REPLY_CONTEXT["ambient_window_limit"])
    session_history_limit: int = int(DEFAULT_WHATSAPP_REPLY_CONTEXT["session_history_limit"])
    session_history_limit_group: int = int(DEFAULT_WHATSAPP_REPLY_CONTEXT["session_history_limit_group"])
    media: WhatsAppMediaConfig = Field(default_factory=WhatsAppMediaConfig)

    @property
    def resolved_auth_dir(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "auth_dir")

    @property
    def resolved_bridge_port(self) -> int:
        if self.bridge_port:
            return self.bridge_port
        parsed = urlparse(self.bridge_url)
        if parsed.port is not None:
            return parsed.port
        if parsed.scheme == "wss":
            return 443
        if parsed.scheme == "ws":
            return 80
        return 3001

    @property
    def resolved_bridge_url(self) -> str:
        host = (self.bridge_host or "").strip()
        if not host:
            parsed = urlparse(self.bridge_url)
            host = parsed.hostname or "127.0.0.1"
        return f"ws://{host}:{self.resolved_bridge_port}"


class TelegramConfig(BaseModel):
    """Telegram channel configuration."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    token: str = ""  # Bot token from @BotFather
    proxy: str | None = (
        None  # HTTP/SOCKS5 proxy URL, e.g. "http://127.0.0.1:7890" or "socks5://127.0.0.1:1080"
    )


class FeishuConfig(BaseModel):
    """Feishu/Lark channel configuration using WebSocket long connection."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    app_id: str = ""  # App ID from Feishu Open Platform
    app_secret: str = ""  # App Secret from Feishu Open Platform
    encrypt_key: str = ""  # Encrypt Key for event subscription (optional)
    verification_token: str = ""  # Verification Token for event subscription (optional)


class DiscordConfig(BaseModel):
    """Discord channel configuration."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = False
    token: str = ""  # Bot token from Discord Developer Portal
    gateway_url: str = "wss://gateway.discord.gg/?v=10&encoding=json"
    intents: int = 37377  # GUILDS + GUILD_MESSAGES + DIRECT_MESSAGES + MESSAGE_CONTENT


class ChannelsConfig(BaseModel):
    """Configuration for chat channels."""

    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    discord: DiscordConfig = Field(default_factory=DiscordConfig)
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)


class AgentDefaults(BaseModel):
    """Default agent configuration."""

    model_config = ConfigDict(
        extra="ignore", populate_by_name=True, env_prefix="YEOMAN_", env_nested_delimiter="__"
    )
    workspace: str = "~/.yeoman/workspace"
    model: str = "anthropic/claude-opus-4-5"
    max_tool_iterations: int = 20
    timing_logs_enabled: bool = False
    subagent_model: str | None = Field(default=None, alias="subagentModel")

    @property
    def resolved_workspace(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "workspace")


class AgentsConfig(BaseModel):
    """Agent configuration."""

    defaults: AgentDefaults = Field(default_factory=AgentDefaults)


class ProviderConfig(BaseModel):
    """Provider credential configuration."""

    api_key: str = ""
    api_base: str | None = None
    extra_headers: dict[str, str] | None = None  # Custom headers (e.g. APP-Code for AiHubMix)


class ElevenLabsProviderConfig(ProviderConfig):
    """ElevenLabs provider config with optional TTS defaults."""

    model_config = ConfigDict(
        extra="ignore", populate_by_name=True, env_prefix="YEOMAN_", env_nested_delimiter="__"
    )

    voice_id: str | None = Field(default=None, alias="voiceId")
    model_id: str | None = Field(default=None, alias="modelId")


def _get_provider_names() -> list[str]:
    """Get provider names from registry."""
    from yeoman_gateway.providers.registry import PROVIDERS

    return [spec.name for spec in PROVIDERS]


class ProvidersConfig(BaseModel):
    """Configuration for provider credentials."""

    model_config = ConfigDict(extra="allow")
    elevenlabs: ElevenLabsProviderConfig = Field(default_factory=ElevenLabsProviderConfig)

    @model_validator(mode="after")
    def _inject_provider_defaults(self) -> "ProvidersConfig":
        """Auto-generate provider fields from registry."""
        from yeoman_gateway.providers.registry import PROVIDERS

        for spec in PROVIDERS:
            value = getattr(self, spec.name, None)
            if value is None:
                setattr(self, spec.name, ProviderConfig())
            elif isinstance(value, dict):
                setattr(self, spec.name, ProviderConfig.model_validate(value))
        return self


class GatewayConfig(BaseModel):
    """Gateway/server configuration."""

    host: str = "0.0.0.0"
    port: int = 18790


class WebSearchConfig(BaseModel):
    """Web search tool configuration."""

    tavily_api_key: str = ""  # Tavily API key (https://tavily.com)
    max_results: int = 5


class WebToolsConfig(BaseModel):
    """Web tools configuration."""

    search: WebSearchConfig = Field(default_factory=WebSearchConfig)
    max_fetch_bytes: int = 2_097_152  # 2 MB streaming cap
    blocked_domains: list[str] = Field(default_factory=list)
    allowed_domains: list[str] = Field(default_factory=list)  # empty = all allowed
    rate_limit_rpm: int = 20  # requests per minute across all web tools
    allowed_content_types: list[str] = Field(
        default_factory=lambda: [
            "text/",
            "application/json",
            "application/xml",
            "application/xhtml+xml",
        ]
    )


class MemoryCaptureConfig(BaseModel):
    """Capture configuration for semantic memory pipeline."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_MEMORY["capture"]["enabled"])
    channels: list[str] = Field(default_factory=lambda: list(DEFAULT_MEMORY["capture"]["channels"]))
    capture_assistant: bool = bool(DEFAULT_MEMORY["capture"]["capture_assistant"])
    queue_maxsize: int = int(DEFAULT_MEMORY["capture"]["queue_maxsize"])
    mode: Literal["heuristic", "llm", "hybrid"] = str(DEFAULT_MEMORY["capture"]["mode"])
    extract_route: str = str(DEFAULT_MEMORY["capture"]["extract_route"])
    max_candidates_per_message: int = int(DEFAULT_MEMORY["capture"]["max_candidates_per_message"])
    min_confidence: float = float(DEFAULT_MEMORY["capture"]["min_confidence"])
    min_salience: float = float(DEFAULT_MEMORY["capture"]["min_salience"])


class MemoryRecallConfig(BaseModel):
    """Recall configuration for semantic memory retrieval."""

    model_config = ConfigDict(extra="ignore")

    max_results: int = int(DEFAULT_MEMORY["recall"]["max_results"])
    max_prompt_chars: int = int(DEFAULT_MEMORY["recall"]["max_prompt_chars"])
    lexical_limit: int = int(DEFAULT_MEMORY["recall"]["lexical_limit"])
    vector_limit: int = int(DEFAULT_MEMORY["recall"]["vector_limit"])
    vector_candidate_limit: int = int(DEFAULT_MEMORY["recall"]["vector_candidate_limit"])
    include_trace: bool = bool(DEFAULT_MEMORY["recall"]["include_trace"])


class MemoryEmbeddingConfig(BaseModel):
    """Embedding configuration for semantic recall."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_MEMORY["embedding"]["enabled"])
    route: str = str(DEFAULT_MEMORY["embedding"]["route"])


class MemoryScoringConfig(BaseModel):
    """Scoring weights for composite ranking."""

    model_config = ConfigDict(extra="ignore")

    lexical_weight: float = float(DEFAULT_MEMORY["scoring"]["lexical_weight"])
    vector_weight: float = float(DEFAULT_MEMORY["scoring"]["vector_weight"])
    salience_weight: float = float(DEFAULT_MEMORY["scoring"]["salience_weight"])
    recency_weight: float = float(DEFAULT_MEMORY["scoring"]["recency_weight"])


class MemoryAclConfig(BaseModel):
    """ACL controls for capture."""

    model_config = ConfigDict(extra="ignore")

    owner_only_preference: bool = bool(DEFAULT_MEMORY["acl"]["owner_only_preference"])


class MemoryWalConfig(BaseModel):
    """Session-state WAL config."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_MEMORY["wal"]["enabled"])
    state_dir: str = str(DEFAULT_MEMORY["wal"]["state_dir"])


class MemorySharedConfig(BaseModel):
    """Shared chat facts (Plan 05). Every switch is off by default."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_MEMORY["shared"]["enabled"])
    extraction_enabled: bool = bool(DEFAULT_MEMORY["shared"]["extraction_enabled"])
    extractor_version: str = str(DEFAULT_MEMORY["shared"]["extractor_version"])
    max_jobs_waiting: int = Field(
        default=int(DEFAULT_MEMORY["shared"]["max_jobs_waiting"]), ge=1
    )
    require_known_membership: bool = bool(DEFAULT_MEMORY["shared"]["require_known_membership"])

    @model_validator(mode="after")
    def _validate_switches(self) -> "MemorySharedConfig":
        if self.extraction_enabled and not self.enabled:
            raise ValueError("memory.shared.extractionEnabled requires memory.shared.enabled")
        return self


class KnowledgeConfig(BaseModel):
    """Consolidated person-knowledge store (people, statements, provenance).

    ``enabled`` defaults to false: the runtime only opens the consolidated store once a
    verified offline migration produced it.  With the switch off nothing changes; with
    the switch on a missing or unverified store is a hard startup error instead of a
    silent second writer.

    ``capture_enabled`` gates **promotion only**.  It is read exactly once, in the
    composition root, and passed down as an explicit constructor argument; nothing else
    reads the field.  ``False`` means: no promotion worker runs and no promotion job is
    created.  It never means "stop observing" - durable observation capture through
    ``ProcessingStore.events`` continues either way, and the observations wait for a later
    decision.  The remaining fields tune the bounded producer and worker.
    """

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_KNOWLEDGE["enabled"])
    db_path: str = str(DEFAULT_KNOWLEDGE["db_path"])
    legacy_contacts_paths: list[str] = Field(
        default_factory=lambda: list(DEFAULT_KNOWLEDGE["legacy_contacts_paths"])
    )
    legacy_memory_paths: list[str] = Field(
        default_factory=lambda: list(DEFAULT_KNOWLEDGE["legacy_memory_paths"])
    )
    capture_enabled: bool = False
    capture_idle_seconds: int = 60
    capture_max_delay_seconds: int = 300
    capture_batch_max: int = 8
    capture_max_waiting: int = 64
    capture_poll_seconds: float = 5.0
    #: Restore Knowledge recall in group replies through a history-proven membership
    #: read.  Off keeps today's prompt byte-identical; on is the R eval arm's live shape.
    group_reply_recall: Literal["off", "on"] = str(DEFAULT_KNOWLEDGE["group_reply_recall"])

    @property
    def resolved_db_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "db_path")

    @property
    def resolved_legacy_contacts_paths(self) -> list[Path]:
        from yeoman_shared.utils.helpers import resolve_yeoman_path

        return [
            resolve_yeoman_path(path, is_default="legacy_contacts_paths" not in self.model_fields_set)
            for path in self.legacy_contacts_paths
        ]

    @property
    def resolved_legacy_memory_paths(self) -> list[Path]:
        from yeoman_shared.utils.helpers import resolve_yeoman_path

        return [
            resolve_yeoman_path(path, is_default="legacy_memory_paths" not in self.model_fields_set)
            for path in self.legacy_memory_paths
        ]


class MemoryConfig(BaseModel):
    """Single active semantic memory system configuration."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = bool(DEFAULT_MEMORY["enabled"])
    mode: Literal["primary", "shadow"] = str(DEFAULT_MEMORY["mode"])
    db_path: str = str(DEFAULT_MEMORY["db_path"])
    shared: MemorySharedConfig = Field(default_factory=MemorySharedConfig)
    capture: MemoryCaptureConfig = Field(default_factory=MemoryCaptureConfig)
    recall: MemoryRecallConfig = Field(default_factory=MemoryRecallConfig)
    embedding: MemoryEmbeddingConfig = Field(default_factory=MemoryEmbeddingConfig)
    scoring: MemoryScoringConfig = Field(default_factory=MemoryScoringConfig)
    acl: MemoryAclConfig = Field(default_factory=MemoryAclConfig)
    wal: MemoryWalConfig = Field(default_factory=MemoryWalConfig)

    @property
    def resolved_db_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "db_path")


class ExecIsolationConfig(BaseModel):
    """Container isolation configuration for exec tool."""

    enabled: bool = True
    backend: Literal["bubblewrap"] = "bubblewrap"
    fail_closed: bool = True
    batch_session_idle_seconds: int = 600
    max_containers: int = 5
    pressure_policy: Literal["preempt_oldest_active"] = "preempt_oldest_active"
    force_workspace_restriction: bool = True
    allowlist_path: str = "~/.config/yeoman/mount-allowlist.json"


class ExecToolConfig(BaseModel):
    """Shell exec tool configuration."""

    timeout: int = 60
    allow_host_execution: bool = False
    isolation: ExecIsolationConfig = Field(default_factory=ExecIsolationConfig)


class A2AWorkerConfig(BaseModel):
    """One named A2A worker reachable by Yeoman tools."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    url: str = Field(min_length=1)
    timeout_seconds: float = Field(default=120.0, gt=0, le=600)
    # Store only the environment-variable name; never persist a bearer token here.
    auth_token_env: str | None = Field(default=None, alias="authTokenEnv")
    # Remote peers require an explicit per-worker opt-in; local workers are the default.
    allow_remote: bool = Field(default=False, alias="allowRemote")
    #: Return immediately and deliver the peer's answer as its own chat message later.
    #: A long task (research, browsing) would otherwise hold the turn open until the worker
    #: timeout and block every other question in that chat.
    detach: bool = False


class A2AConfig(BaseModel):
    """Opt-in generic A2A worker registry configuration."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool = False
    workers: dict[str, A2AWorkerConfig] = Field(default_factory=dict)


class MemeToolConfig(BaseModel):
    """make_meme tool; each chat still has to opt in with `memes: true` in policy.json."""

    enabled: bool = True
    #: Generated (paid) backgrounds per day across all chats; 0 turns the mode off.
    background_daily_cap: int = Field(default=10, ge=0)


class VideoToolConfig(BaseModel):
    """Video understanding for links (video_understand) and forwarded clips."""

    enabled: bool = True
    #: Linked clips longer than this return only their caption and title.
    max_url_duration_seconds: int = Field(default=180, gt=0)
    max_download_mb: int = Field(default=40, gt=0)
    #: Optional Netscape cookies.txt for sites that require a login (e.g. Instagram).
    cookies_file: str = ""


class ToolsConfig(BaseModel):
    """Tools configuration."""

    web: WebToolsConfig = Field(default_factory=WebToolsConfig)
    exec: ExecToolConfig = Field(default_factory=ExecToolConfig)
    a2a: A2AConfig = Field(default_factory=A2AConfig)
    memes: MemeToolConfig = Field(default_factory=MemeToolConfig)
    video: VideoToolConfig = Field(default_factory=VideoToolConfig)
    restrict_to_workspace: bool = False  # If true, restrict all tool access to workspace directory


class SecurityStagesConfig(BaseModel):
    """Enable/disable security checks by stage."""

    input: bool = bool(DEFAULT_SECURITY["stages"]["input"])
    tool: bool = bool(DEFAULT_SECURITY["stages"]["tool"])
    output: bool = bool(DEFAULT_SECURITY["stages"]["output"])


class SecurityConfig(BaseModel):
    """Security middleware configuration."""

    enabled: bool = bool(DEFAULT_SECURITY["enabled"])
    fail_mode: Literal["open", "closed", "mixed"] = str(DEFAULT_SECURITY["fail_mode"])
    stages: SecurityStagesConfig = Field(default_factory=SecurityStagesConfig)
    block_user_message: str = str(DEFAULT_SECURITY["block_user_message"])
    strict_profile: bool = bool(DEFAULT_SECURITY["strict_profile"])
    redact_placeholder: str = str(DEFAULT_SECURITY["redact_placeholder"])


class IpcConfig(BaseModel):
    """Inter-process communication configuration."""

    gateway_socket_path: str = "~/.yeoman/run/gateway.sock"
    overseer_socket_path: str = "~/.yeoman/run/overseer.sock"
    command_rate_limit: int = 10  # max commands per second

    @property
    def resolved_gateway_socket_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "gateway_socket_path")

    @property
    def resolved_overseer_socket_path(self) -> Path:
        from yeoman_shared.utils.helpers import resolve_config_path

        return resolve_config_path(self, "overseer_socket_path")


class WebhookSourceConfig(BaseModel):
    """Configuration for a single webhook source."""

    secret_env: str  # env var name holding HMAC secret
    deliver_to: dict[str, str]  # {"channel": "whatsapp", "chat_id": "..."}
    allowed_events: list[str] | None = None  # None = allow all, [] = block all
    rate_limit: int = 30  # requests per minute


class WebhooksConfig(BaseModel):
    """Webhook ingestion configuration."""

    enabled: bool = False
    sources: dict[str, WebhookSourceConfig] = Field(default_factory=dict)


class BusConfig(BaseModel):
    """Message bus configuration."""

    inbound_maxsize: int = 2000
    outbound_maxsize: int = 2000
    event_maxsize: int = 100


class TrendsConfig(BaseModel):
    """Collector for fresh, funny or absurd topics that speak-ups may later use."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool = False
    interval_minutes: int = Field(default=180, alias="intervalMinutes", ge=15)
    # Sources: Google's trending searches for one country, and news feeds (RSS or Atom).
    # Each story from any source is scored like a trending topic.
    google_trends: bool = Field(default=True, alias="googleTrends")
    google_trends_geo: str = Field(default="DE", alias="googleTrendsGeo")
    rss_feeds: list[str] = Field(
        default_factory=lambda: ["https://www.reddit.com/r/popular/hot/.rss?geo_filter=DE"],
        alias="rssFeeds",
    )
    language: str = "de"
    min_score: int = Field(default=7, alias="minScore", ge=0, le=10)
    card_ttl_hours: int = Field(default=24, alias="cardTtlHours", ge=1)
    read_articles: bool = Field(default=True, alias="readArticles")
    max_article_age_hours: int = Field(default=48, alias="maxArticleAgeHours", ge=1)
    max_items_per_run: int = Field(default=40, alias="maxItemsPerRun", ge=1, le=80)
    route: str = "trends.score"
    # When groups with a trends block may get a card (local time, end exclusive).
    post_from: str = Field(default="07:00", alias="postFrom", pattern=r"^\d{2}:\d{2}$")
    post_until: str = Field(default="23:00", alias="postUntil", pattern=r"^\d{2}:\d{2}$")
    max_posts_per_day: int = Field(default=1, alias="maxPostsPerDay", ge=0, le=10)
    # A group silent this long gets a card offer even without a lull before it.
    idle_hours: float = Field(default=2.0, alias="idleHours", gt=0)


class ConsciousnessConfig(BaseModel):
    """Global controls for proactive consciousness service behavior."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    enabled: bool = False
    owner_dm_default_enabled: bool = Field(default=False, alias="ownerDmDefaultEnabled")
    max_speakup_length_chars: int = Field(default=500, alias="maxSpeakupLengthChars", ge=1)
    default_daily_cap: int = Field(default=1, alias="defaultDailyCap", ge=0, le=10)
    dynamic_daily_cap_enabled: bool = Field(default=False, alias="dynamicDailyCapEnabled")
    dynamic_daily_cap_max: int = Field(default=6, alias="dynamicDailyCapMax", ge=0, le=20)
    dynamic_daily_cap_min_confidence: float = Field(
        default=0.9, alias="dynamicDailyCapMinConfidence", ge=0.0, le=1.0
    )
    dynamic_daily_cap_min_activity_messages: int = Field(
        default=8, alias="dynamicDailyCapMinActivityMessages", ge=1
    )
    min_speakup_gap_minutes: int = Field(default=0, alias="minSpeakupGapMinutes", ge=0)
    burst_max_per_window: int = Field(default=0, alias="burstMaxPerWindow", ge=0)
    reserved_daily_slots: int = Field(default=0, alias="reservedDailySlots", ge=0, le=10)
    reserve_daily_slots_until_hour: int = Field(
        default=16, alias="reserveDailySlotsUntilHour", ge=0, le=23
    )
    approval_timeout_seconds: int = Field(default=3600, alias="approvalTimeoutSeconds", ge=60)
    burst_enabled: bool = Field(default=False, alias="burstEnabled")
    burst_threshold_messages: int = Field(default=8, alias="burstThresholdMessages", ge=2)
    burst_window_minutes: int = Field(default=15, alias="burstWindowMinutes", ge=1)
    lull_enabled: bool = Field(default=False, alias="lullEnabled")
    lull_silence_minutes: int = Field(default=25, alias="lullSilenceMinutes", ge=1)
    lull_activity_window_minutes: int = Field(
        default=120, alias="lullActivityWindowMinutes", ge=1
    )
    lull_min_recent_activity: int = Field(default=4, alias="lullMinRecentActivity", ge=1)
    lull_check_interval_seconds: int = Field(
        default=60, alias="lullCheckIntervalSeconds", ge=10
    )


class ProcessingBudgetsConfig(BaseModel):
    """Transport budgets and queue limits (spec R08 start values)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    thread_soft_units: int = Field(default=2, ge=1)
    thread_soft_window_seconds: int = Field(default=10, ge=1)
    chat_hard_units: int = Field(default=6, ge=1)
    chat_hard_window_seconds: int = Field(default=60, ge=1)
    outbox_waiting_per_chat: int = Field(default=20, ge=0)
    #: Enforce the soft thread limit as a refusal. Off until blocked effects can be
    #: re-queued when due - otherwise a chatty thread would lose a reply.
    thread_soft_enforce: bool = False


class ProcessingThreadsConfig(BaseModel):
    """Thread lifetime, follow-up and generation limits (spec R03, R04)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    #: Automatic continuation window (spec: "Fortsetzungsfenster"). Owner-set: ten
    #: minutes, changeable in config.json without a code change.
    followup_window_seconds: int = Field(default=600, ge=0)
    #: How far back an explicit mention may pick up one of Arvid's own exchanges with the
    #: same sender (a speak-up or a reply). Longer than the follow-up window, because a
    #: mention says the sender is talking to Arvid again.
    mention_continuation_window_seconds: int = Field(
        default=7200, alias="mentionContinuationWindowSeconds", ge=0
    )
    idle_seconds: int = Field(default=1800, ge=1)
    reopen_window_seconds: int = Field(default=604800, ge=0)
    pending_inputs_per_thread: int = Field(default=32, ge=1)
    dormant_after_seconds: int = Field(default=3600, alias="dormantAfterSeconds", ge=0)
    dormant_after_messages: int = Field(default=5, alias="dormantAfterMessages", ge=0)
    dormant_after_messages_dm: int = Field(default=0, alias="dormantAfterMessagesDm", ge=0)
    max_active_per_chat: int = Field(default=4, alias="maxActivePerChat", ge=1)
    lifecycle_shadow: bool = Field(default=True, alias="lifecycleShadow")
    lifecycle_enforce: bool = Field(default=True, alias="lifecycleEnforce")
    lifecycle_tick_seconds: float = Field(default=60, alias="lifecycleTickSeconds", gt=0)
    same_sender_gap_seconds: int = Field(default=120, alias="sameSenderGapSeconds", ge=0)
    #: Reopen a dormant thread when a new request is about the same topic (embeddings plus
    #: a verifier). "shadow" only logs the verdict, "enforce" routes by it.
    semantic_reopen: Literal["off", "shadow", "enforce"] = Field(
        default="off", alias="semanticReopen"
    )
    semantic_reopen_min_score: float = Field(
        default=0.8, alias="semanticReopenMinScore", ge=0, le=1
    )
    semantic_reopen_candidates: int = Field(default=8, alias="semanticReopenCandidates", ge=1, le=32)
    semantic_reopen_route: str = Field(default="", alias="semanticReopenRoute")
    semantic_reopen_timeout_seconds: float = Field(
        default=2.5, alias="semanticReopenTimeoutSeconds", gt=0
    )
    max_generations_global: int = Field(default=1, ge=1, le=2)
    max_generations_per_thread: int = Field(default=1, ge=1, le=2)


class ProcessingDeadlinesConfig(BaseModel):
    """Planning deadlines per effect class (spec section 4)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    reactive_ms: int = Field(default=120_000, ge=1)
    semantic_reaction_ms: int = Field(default=30_000, ge=1)
    proactive_ms: int = Field(default=60_000, ge=1)


class ProcessingReconciliationConfig(BaseModel):
    """Unknown-effect reconciliation bounds (spec R07)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    backoff_seconds: list[int] = Field(
        default_factory=lambda: [5, 15, 45, 120, 300, 600]
    )
    max_probes: int = Field(default=6, ge=1)
    deadline_seconds: int = Field(default=600, ge=1)
    claim_lease_seconds: int = Field(default=30, ge=1)
    probe_timeout_ms: int = Field(default=10_000, ge=1)
    #: Simultaneous probes per reconciliation tick.
    probe_concurrency: int = Field(default=2, ge=1, le=8)
    #: Provider lookups stay off by default: the reconciler works locally unless enabled.
    provider_lookup_enabled: bool = False
    #: Echo a client message id to the provider (off until the bridge proves idempotency).
    client_message_id: bool = False

    @model_validator(mode="after")
    def _validate_probe_within_lease(self) -> "ProcessingReconciliationConfig":
        if self.probe_timeout_ms > self.claim_lease_seconds * 1000:
            raise ValueError(
                "processing.reconciliation.probeTimeoutMs must not exceed claimLeaseSeconds"
            )
        if self.max_probes > len(self.backoff_seconds):
            raise ValueError(
                "processing.reconciliation.maxProbes exceeds the configured backoff schedule"
            )
        if any(step <= 0 for step in self.backoff_seconds):
            raise ValueError("processing.reconciliation.backoffSeconds must be positive")
        return self


class ProcessingExtractionConfig(BaseModel):
    """Async shared-memory extraction trigger (spec R09)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    idle_seconds: int = Field(default=60, ge=1)
    max_delay_seconds: int = Field(default=300, ge=1)
    #: IANA timezone for resolving relative dates in extracted facts. A name, not an
    #: offset: CET and CEST differ by an hour, and a fixed offset would shift every
    #: date by one hour twice a year.
    timezone: str = "UTC"

    @model_validator(mode="after")
    def _validate_windows(self) -> "ProcessingExtractionConfig":
        if self.max_delay_seconds < self.idle_seconds:
            raise ValueError(
                "processing.extraction.maxDelaySeconds must not be below idleSeconds"
            )
        return self


class ProcessingAmbientConfig(BaseModel):
    """How often Arvid may join a conversation he was not addressed in.

    The thresholds are a **precondition**, not a schedule: both must be met before the
    judge is asked at all, and the judge may still decline. An unaddressed message that
    fails them is observed - no turn, no typing indicator, no model call.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    min_seconds_between_answers: int = Field(default=300, ge=0)
    min_messages_since_answer: int = Field(default=6, ge=0)
    #: Model route for the small "should I join?" verdict. Empty means the reaction route.
    judge_route: str = ""
    #: The judge must be this sure of itself; a hesitant yes stays silence.
    judge_min_confidence: float = Field(default=0.75, ge=0.0, le=1.0)
    judge_timeout_seconds: float = Field(default=12.0, gt=0)


class ProcessingRetentionConfig(BaseModel):
    """Retention windows for journal payloads and lineage metadata (spec R06, R10)."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    journal_payload_days: int = Field(default=7, ge=0)
    lineage_metadata_days: int = Field(default=30, ge=0)
    unresolved_days: int = Field(default=90, ge=0)
    shared_fact_days: int = Field(default=90, ge=0)

    @model_validator(mode="after")
    def _validate_windows(self) -> "ProcessingRetentionConfig":
        if self.journal_payload_days > self.lineage_metadata_days:
            raise ValueError(
                "processing.retention.journalPayloadDays must not exceed lineageMetadataDays"
            )
        if self.lineage_metadata_days > self.unresolved_days:
            raise ValueError(
                "processing.retention.lineageMetadataDays must not exceed unresolvedDays"
            )
        return self


#: Owner-authored default participation guidance. Trusted input: it is written by the
#: owner, never by a chat participant or a model.
DEFAULT_PARTICIPATION_GUIDANCE = (
    "Join when you can add a specific, relevant contribution or fitting brief social "
    "response. Consider whether a reply is actually useful even when it relates to you. "
    "Prefer a reaction for acknowledgment when appropriate. Do not chase unanswered "
    "posts, explain jokes after laughter, or interrupt an exchange directed at another "
    "person without a good reason. Yield when the exchange closes or moves on."
)


class ProcessingParticipationConfig(BaseModel):
    """Autonomous conversation participation (participation spec section 6).

    Disabled and shadow-only by default. This block owns *resource* limits and the
    judge route; access, sender restrictions and tool permissions stay with policy.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    #: Global feature switch. It cannot enable a single chat by itself.
    enabled: bool = False
    #: Evaluate and record only: no generation, typing, approval or effect.
    shadow: bool = True
    #: Explicit existing model-route key. There is no hidden model fallback.
    judge_route: str = Field(default="", alias="judgeRoute")
    #: Optional protected same-chat knowledge for the Judge and Writer.
    knowledge_enabled: bool = Field(default=False, alias="knowledgeEnabled")
    judge_timeout_seconds: float = Field(default=12.0, alias="judgeTimeoutSeconds", gt=0, le=60)
    judge_max_input_tokens: int = Field(
        default=4000, alias="judgeMaxInputTokens", ge=512, le=16_000
    )
    judge_max_output_tokens: int = Field(
        default=256, alias="judgeMaxOutputTokens", ge=64, le=4096
    )
    #: Candidate search horizon. It bounds work and retention; it is not permission.
    context_window_minutes: int = Field(default=120, alias="contextWindowMinutes", ge=1, le=1440)
    context_max_messages: int = Field(default=40, alias="contextMaxMessages", ge=5, le=100)
    #: ``window``: every retained message of the window. ``conversation``: only the
    #: current conversation inside that window (lull/burst from ``consciousness``).
    context_mode: Literal["window", "conversation"] = Field(default="window", alias="contextMode")
    #: Conversation view floor: a conversation with fewer visible messages also shows
    #: the newest earlier window messages, marked as earlier context. ``0`` disables it.
    conversation_min_messages: int = Field(
        default=8, alias="conversationMinMessages", ge=0, le=100
    )
    #: Weekly group reaction notes for the Judge and Writer. ``off``: never rendered;
    #: ``shadow``: evaluated beside live decisions only; ``on``: rendered. The weekly
    #: digest job runs (route ``participation.digest``) whatever this says.
    group_notes: Literal["off", "shadow", "on"] = Field(default="off", alias="groupNotes")
    max_pending_chats: int = Field(default=64, alias="maxPendingChats", ge=1, le=1024)
    max_pending_source_refs: int = Field(
        default=64, alias="maxPendingSourceRefs", ge=1, le=256
    )
    max_pending_source_bytes: int = Field(
        default=16_384, alias="maxPendingSourceBytes", ge=1024, le=65_536
    )
    max_concurrent_decisions: int = Field(
        default=2, alias="maxConcurrentDecisions", ge=1, le=8
    )
    max_reevaluations: int = Field(default=1, alias="maxReevaluations", ge=0, le=2)
    opportunity_ttl_seconds: int = Field(
        default=120, alias="opportunityTtlSeconds", ge=10, le=600
    )

    @model_validator(mode="after")
    def _validate_activation(self) -> "ProcessingParticipationConfig":
        if self.enabled and not str(self.judge_route).strip():
            raise ValueError(
                "processing.participation.judgeRoute is required when participation is enabled"
            )
        return self


class ProcessingParticipationMaintenanceConfig(BaseModel):
    """Advisory learning and receipt reconciliation scheduling (spec section 10).

    Maintenance is independent of judging: disabling participation must not lose
    receipt reconciliation.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    enabled: bool = False
    interval_seconds: int = Field(default=900, alias="intervalSeconds", gt=0)
    observation_window_minutes: int = Field(
        default=120, alias="observationWindowMinutes", gt=0
    )
    batch_size: int = Field(default=20, alias="batchSize", gt=0, le=100)


class ProcessingPersonNotesConfig(BaseModel):
    """Per-person notes in groups: precomputed in the background, read by later tasks.

    ``off`` builds, queues and reads nothing and leaves every live prompt unchanged.
    ``build`` only stores notes; nothing on the reply or writer path reads them yet.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "build"] = "off"
    #: A models.routes key: lowercase and dotted, so the camelCase config round-trip
    #: never rewrites it (``knowledge.notes`` stays itself).
    route: str = "knowledge.notes"
    max_people_per_chat: int = Field(default=30, alias="maxPeoplePerChat", ge=1, le=500)
    min_new_messages: int = Field(default=5, alias="minNewMessages", ge=1)
    rebuild_every_seconds: int = Field(default=86_400, alias="rebuildEverySeconds", ge=60)
    daily_prompt_token_cap: int = Field(default=300_000, alias="dailyPromptTokenCap", ge=0)
    max_lines_per_person: int = Field(default=6, alias="maxLinesPerPerson", ge=1, le=20)


class ProcessingShortReplyRateLimitConfig(BaseModel):
    """Burst guard for short-reply reactions, read from durable effect history."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    count: int = Field(default=2, ge=1, le=20)
    window_seconds: int = Field(default=120, alias="windowSeconds", ge=1, le=3600)
    cooldown_seconds: int = Field(default=600, alias="cooldownSeconds", ge=0, le=86_400)


class ProcessingShortReplyConfig(BaseModel):
    """Short replies to the bot: one small decision instead of a fixed face.

    Spec: ``docs/superpowers/specs/2026-09-22-multilingual-reaction-decision-design.md``
    in the runtime repository. ``off`` keeps today's behaviour exactly.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "shadow", "live"] = "off"
    route: str = "reaction.decide"
    max_chars: int = Field(default=80, alias="maxChars", ge=1, le=400)
    timeout_seconds: float = Field(default=6.0, alias="timeoutSeconds", gt=0, le=30)
    max_output_tokens: int = Field(default=48, alias="maxOutputTokens", ge=16, le=1024)
    allow_answer: bool = Field(default=True, alias="allowAnswer")
    max_candidates: int = Field(default=3, alias="maxCandidates", ge=1, le=5)
    variety_window_minutes: int = Field(
        default=30, alias="varietyWindowMinutes", ge=1, le=1440
    )
    variety_history: int = Field(default=5, alias="varietyHistory", ge=1, le=50)
    fallback: Literal["neutral_rotation", "silence"] = "neutral_rotation"
    fallback_emojis: list[str] = Field(
        default_factory=lambda: ["👍", "🤙", "😄"], alias="fallbackEmojis"
    )
    rate_limit: ProcessingShortReplyRateLimitConfig = Field(
        default_factory=ProcessingShortReplyRateLimitConfig, alias="rateLimit"
    )
    chats: list[str] = Field(default_factory=list)

    def mode_for(self, channel: str, chat_id: str) -> str:
        """The effective mode for one chat: an allowlist narrows, it never widens."""
        if self.mode == "off":
            return "off"
        wanted = {str(entry).strip() for entry in self.chats if str(entry).strip()}
        # Bootstrap fills this with processing.chats ∩ shortReply.chats before wiring.
        # An empty set is fail-closed; it never means every chat visible to middleware.
        if not wanted or f"{channel}:{chat_id}" not in wanted:
            return "off"
        return self.mode


class ProcessingReceptionConfig(BaseModel):
    """Reception measurement: deterministic windows, labels, and owner reporting.

    The per-chat opt-in stays in policy (``receptionMetrics``); these are the global
    thresholds, budgets and schedule.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    enabled: bool = True
    label_route: str = Field(default="reception.label", alias="labelRoute")
    direct_window_minutes: int = Field(default=30, alias="directWindowMinutes", ge=1)
    indirect_window_minutes: int = Field(default=5, alias="indirectWindowMinutes", ge=1)
    silence_window_minutes: int = Field(default=10, alias="silenceWindowMinutes", ge=1)
    min_arvid_messages: int = Field(default=5, alias="minArvidMessages", ge=0)
    min_human_messages: int = Field(default=50, alias="minHumanMessages", ge=0)
    baseline_every: int = Field(default=5, alias="baselineEvery", ge=1)
    baseline_max: int = Field(default=200, alias="baselineMax", ge=1, le=500)
    #: Labeler batching and call bounds.
    label_hour: int = Field(default=3, alias="labelHour", ge=0, le=23)
    batch_messages: int = Field(default=6, alias="batchMessages", ge=1, le=20)
    max_input_tokens: int = Field(default=6_000, alias="maxInputTokens", ge=512)
    max_output_tokens: int = Field(default=3_000, alias="maxOutputTokens", ge=128)
    timeout_seconds: float = Field(default=30.0, alias="timeoutSeconds", gt=0, le=120)
    max_attempts: int = Field(default=2, alias="maxAttempts", ge=1, le=5)
    #: Weekly owner report and alerting.
    digest_hour: int = Field(default=5, alias="digestHour", ge=0, le=23)
    alert_hour: int = Field(default=8, alias="alertHour", ge=0, le=23)
    alert_threshold: int = Field(default=3, alias="alertThreshold", ge=1, le=20)
    alert_window_hours: int = Field(default=24, alias="alertWindowHours", ge=1, le=168)
    #: Sticker vision is deliberately not implemented; the switch stays off.
    sticker_vision: bool = Field(default=False, alias="stickerVision")
    #: Reception self-tuning (per-chat ``receptionTuning``): stance-note thresholds.
    stance_window_days: int = Field(default=30, alias="stanceWindowDays", ge=1, le=365)
    stance_min_replies: int = Field(default=3, alias="stanceMinReplies", ge=1, le=100)
    stance_min_days: int = Field(default=2, alias="stanceMinDays", ge=1, le=30)
    stance_hostile_min: int = Field(default=3, alias="stanceHostileMin", ge=1, le=100)
    stance_annoyed_min: int = Field(default=3, alias="stanceAnnoyedMin", ge=1, le=100)
    stance_playful_min: int = Field(default=3, alias="stancePlayfulMin", ge=1, le=100)
    stance_positive_min: int = Field(default=3, alias="stancePositiveMin", ge=1, le=100)
    stance_signal_min: int = Field(default=3, alias="stanceSignalMin", ge=1, le=100)
    stance_ratio_threshold: float = Field(
        default=0.5, alias="stanceRatioThreshold", gt=0, le=1
    )
    #: Maximum stance-note people in one prompt block and characters for that block.
    stance_max_people: int = Field(default=6, alias="stanceMaxPeople", ge=1, le=20)
    stance_block_max_chars: int = Field(
        default=1_500, alias="stanceBlockMaxChars", ge=200, le=8_000
    )
    #: Remembered moments (friction, warm, running themes) for tuned chats; falls
    #: back to the label route when ``reception.moments`` is not mapped.
    moments_route: str = Field(default="reception.moments", alias="momentsRoute")
    #: Chats whose running themes may touch religion, migration, origin or crime
    #: (owner decision per group); everywhere else those themes are dropped.
    moments_sensitive_chats: list[str] = Field(
        default_factory=list, alias="momentsSensitiveChats"
    )
    #: Lessons proposer and trial week.
    lessons_route: str = Field(default="reception.lessons", alias="lessonsRoute")
    lessons_approval: Literal["owner"] = Field(default="owner", alias="lessonsApproval")
    lessons_trial_days: int = Field(default=7, alias="lessonsTrialDays", ge=1, le=28)
    #: Rollback margin in annoyed+hostile labels per 100 outputs, and output growth.
    lessons_negative_margin: float = Field(
        default=5.0, alias="lessonsNegativeMargin", ge=0, le=100
    )
    lessons_output_increase_pct: int = Field(
        default=20, alias="lessonsOutputIncreasePct", ge=0, le=500
    )


class GroupStateLabelsConfig(BaseModel):
    """Background conversation labels: model-derived topic, mood, questions and plans.

    Ships off. While off the service constructs no model route and records no run rows.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "on"] = "off"
    #: ``"channel:chat_id"`` entries; each must also be a managed group-state chat.
    chats: list[str] = Field(default_factory=list)
    #: A models.routes key: lowercase and dotted, because config keys round-trip
    #: through camel/snake conversion and "groupState.labels" would not survive it.
    route: str = "conversation.labels"
    max_per_chat_day: int = Field(default=40, alias="maxPerChatDay", ge=0)
    max_global_day: int = Field(default=80, alias="maxGlobalDay", ge=0)
    max_tokens_day: int = Field(default=400_000, alias="maxTokensDay", ge=0)
    min_messages: int = Field(default=4, alias="minMessages", ge=1)
    refresh_after_messages: int = Field(default=30, alias="refreshAfterMessages", ge=1)
    max_input_chars: int = Field(default=6_000, alias="maxInputChars", ge=1)
    max_conversations: int = Field(default=3, alias="maxConversations", ge=1)
    timeout_seconds: float = Field(default=30.0, alias="timeoutSeconds", gt=0, le=300)


class GroupStateSummariesConfig(BaseModel):
    """Ended-conversation and weekly summaries in the ``past`` section.

    ``off`` builds and schedules nothing and leaves every live prompt unchanged.
    ``build`` stores content-only summaries; nothing reads them on a reply path yet.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "build"] = "off"
    #: A models.routes key: lowercase and dotted, so the camelCase config round-trip
    #: never rewrites it (``history.summaries`` stays itself).
    route: str = "history.summaries"
    #: ``"channel:chat_id"`` entries; empty summarizes every managed chat.
    chats: list[str] = Field(default_factory=list)
    min_messages: int = Field(default=4, alias="minMessages", ge=1)
    daily_prompt_token_cap: int = Field(default=300_000, alias="dailyPromptTokenCap", ge=0)
    keep_weeks: int = Field(default=12, alias="keepWeeks", ge=1, le=104)
    max_input_chars: int = Field(default=12_000, alias="maxInputChars", ge=1)
    timeout_seconds: float = Field(default=30.0, alias="timeoutSeconds", gt=0, le=300)


class GroupStateViewConfig(BaseModel):
    """One text path's bounded group-state view; off keeps today's prompt byte-identical."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "shadow", "on"] = "off"
    #: ``"channel:chat_id"`` entries; a chat must also be managed by the build.
    chats: list[str] = Field(default_factory=list)
    max_chars: int = Field(default=700, alias="maxChars", ge=1, le=4_000)
    max_state_age_seconds: int = Field(
        default=900, alias="maxStateAgeSeconds", ge=1, le=86_400
    )
    #: The long-term layers, independent of each other and of the state view modes.
    #: ``off`` reads no Knowledge and renders no past block.
    people: Literal["off", "on"] = "off"
    past: Literal["off", "on"] = "off"
    #: ``off`` renders only the long-term blocks above (no ``[Group State]`` header,
    #: presence, conversations or derived items): the evaluated people/past arms.
    state: Literal["on", "off"] = "on"


class GroupStateViewsConfig(BaseModel):
    """The reply and writer views are independent of each other and of the build mode."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    reply: GroupStateViewConfig = Field(default_factory=GroupStateViewConfig)
    writer: GroupStateViewConfig = Field(default_factory=GroupStateViewConfig)


class GroupStateConfig(BaseModel):
    """Shadow group-state scheduler (P1: observe only, no output path reads it)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    mode: Literal["off", "shadow"] = "off"
    #: ``"channel:chat_id"`` entries; an empty list manages no chat.
    chats: list[str] = Field(default_factory=list)
    min_interval_seconds: int = Field(default=30, alias="minIntervalSeconds", ge=1)
    rebuild_every_seconds: int = Field(default=600, alias="rebuildEverySeconds", ge=1)
    window_hours: int = Field(default=24, alias="windowHours", ge=1, le=168)
    people_window_days: int = Field(default=7, alias="peopleWindowDays", ge=1, le=30)
    actions_limit: int = Field(default=20, alias="actionsLimit", ge=1, le=200)
    snapshots_kept: int = Field(default=20, alias="snapshotsKept", ge=1, le=200)
    db_path: str = Field(default="data/ops/group-state.db", alias="dbPath")
    labels: GroupStateLabelsConfig = Field(default_factory=GroupStateLabelsConfig)
    summaries: GroupStateSummariesConfig = Field(default_factory=GroupStateSummariesConfig)
    views: GroupStateViewsConfig = Field(default_factory=GroupStateViewsConfig)


class ProcessingConfig(BaseModel):
    """State-aware message processing (spec section 4).

    Disabled by default. Activation is a separate, explicitly ordered step per chat;
    enabling it here without a chat allowlist only wires the durable core.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    enabled: bool = False
    chats: list[str] = Field(default_factory=list)
    shadow_chats: list[str] = Field(default_factory=list)
    #: Chats where an ambient (unaddressed) message may still be answered, each with its
    #: own short-lived lineage. Empty everywhere else (routing spec, owner decision).
    ambient_chats: list[str] = Field(default_factory=list)
    #: Per-chat reply action: "answer" (default), "react" or "silence". A chat that must
    #: never be answered produces no turn, no effect and no typing indicator; "react"
    #: answers with a reaction taken from :attr:`reaction_emojis` (routing spec).
    reply_actions: dict[str, str] = Field(default_factory=dict)
    #: The complete vocabulary a model-chosen reaction may use, e.g. ["👍", "🤙", "🥱"].
    #: Anything else is dropped and logged - never replaced by a guessed face, never sent
    #: as text. An explicitly empty list means "no model-chosen reactions at all".
    #: Confirmations the gateway decides itself are not model choices and stay unaffected
    #: (see ``yeoman_shared.reactions``).
    reaction_emojis: list[str] = Field(default_factory=lambda: list(DEFAULT_REACTION_EMOJIS))
    #: Model route that picks a reaction emoji for ``replyActions: "react"``. One message
    #: in, one emoji out - it should stay a cheap, fast chat route. Empty means "use the
    #: memory capture route", which is already a small extraction model.
    reaction_route: str = ""
    #: Short replies to the bot (react / answer / silence), off by default.
    short_reply: ProcessingShortReplyConfig = Field(
        default_factory=ProcessingShortReplyConfig, alias="shortReply"
    )
    #: Joining a conversation unaddressed: how often, and how sure the judge must be.
    ambient: ProcessingAmbientConfig = Field(default_factory=ProcessingAmbientConfig)
    participation: ProcessingParticipationConfig = Field(
        default_factory=ProcessingParticipationConfig
    )
    reception: ProcessingReceptionConfig = Field(default_factory=ProcessingReceptionConfig)
    person_notes: ProcessingPersonNotesConfig = Field(
        default_factory=ProcessingPersonNotesConfig, alias="personNotes"
    )
    group_state: GroupStateConfig = Field(default_factory=GroupStateConfig, alias="groupState")
    participation_maintenance: ProcessingParticipationMaintenanceConfig = Field(
        default_factory=ProcessingParticipationMaintenanceConfig
    )
    db_path: str = DEFAULT_PROCESSING_DB_PATH
    budgets: ProcessingBudgetsConfig = Field(default_factory=ProcessingBudgetsConfig)
    threads: ProcessingThreadsConfig = Field(default_factory=ProcessingThreadsConfig)
    deadlines: ProcessingDeadlinesConfig = Field(default_factory=ProcessingDeadlinesConfig)
    reconciliation: ProcessingReconciliationConfig = Field(
        default_factory=ProcessingReconciliationConfig
    )
    extraction: ProcessingExtractionConfig = Field(default_factory=ProcessingExtractionConfig)
    retention: ProcessingRetentionConfig = Field(default_factory=ProcessingRetentionConfig)

    @field_validator("reaction_emojis")
    @classmethod
    def _validate_reaction_emojis(cls, values: list[str]) -> list[str]:
        """Reject entries that are not emojis.

        A typo here would silently shrink Arvid's reactions ("thumbsup" instead of 👍), and
        the gateway would look broken rather than misconfigured. Naming the entry at
        startup is cheaper than debugging a missing face later.
        """
        approved: list[str] = []
        for value in values:
            entry = str(value).strip()
            if not looks_like_emoji(entry):
                raise ValueError(
                    "processing.reactionEmojis accepts single emojis only; "
                    f"{value!r} is not one"
                )
            approved.append(entry)
        return approved

    @model_validator(mode="after")
    def _validate_short_reply_fallback(self) -> "ProcessingConfig":
        """Fallback reactions must also be in the owner-approved vocabulary."""
        if self.short_reply.mode == "off" or self.short_reply.fallback != "neutral_rotation":
            return self
        approved = set(self.reaction_emojis)
        for value in self.short_reply.fallback_emojis:
            entry = str(value).strip()
            if not looks_like_emoji(entry) or entry not in approved:
                raise ValueError(
                    "processing.shortReply.fallbackEmojis must be emojis from "
                    f"processing.reactionEmojis; {value!r} is not"
                )
        return self

    def is_chat_enabled(self, channel: str, chat_id: str) -> bool:
        """True when the new mode owns this exact chat (effects are allowed)."""
        if not self.enabled:
            return False
        scoped = {entry.strip() for entry in self.chats if entry.strip()}
        return bool(scoped) and f"{channel}:{chat_id}" in scoped

    def is_chat_shadowed(self, channel: str, chat_id: str) -> bool:
        """True when this chat is only observed.

        Shadow chats decide and journal, but must not produce effects or change what the
        user sees (spec section 5).
        """
        if not self.enabled:
            return False
        shadowed = {entry.strip() for entry in self.shadow_chats if entry.strip()}
        return bool(shadowed) and f"{channel}:{chat_id}" in shadowed


class RawArchiveMediaConfig(BaseModel):
    """Raw media originals kept beside the raw archive (owner decision D10)."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    max_video_bytes: int = Field(default=50 * 1024 * 1024, ge=0)


class RawArchiveConfig(BaseModel):
    """Append-only raw message archive (V1 spec §4.0, R7). Disabling it is an owner decision."""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    media: RawArchiveMediaConfig = Field(default_factory=RawArchiveMediaConfig)


class UnsupportedHistoryConfigError(ValueError):
    """A retired history selector explicitly disables required behavior."""


def _reject_disabled_history_selectors(history: Any) -> None:
    if not isinstance(history, dict):
        return
    leaves = (
        (("liveProjectionEnabled", "live_projection_enabled"), "liveProjectionEnabled"),
        (("legacyWritersDisabled", "legacy_writers_disabled"), "legacyWritersDisabled"),
    )
    for keys, path in leaves:
        if any(history.get(key) is False for key in keys):
            raise UnsupportedHistoryConfigError(f"history.{path}=false is unsupported")
    readers = history.get("readers")
    if isinstance(readers, dict):
        for family in ("participation", "whatsapp", "responder", "tools", "secondary", "knowledge"):
            if readers.get(family) is False:
                raise UnsupportedHistoryConfigError(f"history.readers.{family}=false is unsupported")


class Config(BaseSettings):
    """Root configuration for yeoman."""

    model_config = ConfigDict(
        extra="ignore", populate_by_name=True, env_prefix="YEOMAN_", env_nested_delimiter="__"
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_retired_history_selectors(cls, values: Any) -> Any:
        if isinstance(values, dict):
            _reject_disabled_history_selectors(values.get("history"))
        return values

    @classmethod
    def settings_customise_sources(
        cls, settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource, env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource, file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        for source in (env_settings, dotenv_settings):
            if isinstance(source, EnvSettingsSource):
                source.env_vars = {key: value for key, value in source.env_vars.items()
                                   if key.casefold() != "yeoman_history"
                                   and not key.casefold().startswith("yeoman_history__")}
        return init_settings, env_settings, dotenv_settings, file_secret_settings

    config_version: int = 3
    models: ModelRoutingConfig = Field(default_factory=ModelRoutingConfig)
    agents: AgentsConfig = Field(default_factory=AgentsConfig)
    channels: ChannelsConfig = Field(default_factory=ChannelsConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    gateway: GatewayConfig = Field(default_factory=GatewayConfig)
    tools: ToolsConfig = Field(default_factory=ToolsConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    knowledge: KnowledgeConfig = Field(default_factory=KnowledgeConfig)
    bus: BusConfig = Field(default_factory=BusConfig)
    ipc: IpcConfig = Field(default_factory=IpcConfig)
    webhooks: WebhooksConfig = Field(default_factory=WebhooksConfig)
    consciousness: ConsciousnessConfig = Field(default_factory=ConsciousnessConfig)
    trends: TrendsConfig = Field(default_factory=TrendsConfig)
    processing: ProcessingConfig = Field(default_factory=ProcessingConfig)
    raw: RawArchiveConfig = Field(default_factory=RawArchiveConfig)


    @property
    def workspace_path(self) -> Path:
        """Get expanded workspace path."""
        from yeoman_shared.utils.helpers import get_data_path

        candidate = self.agents.defaults.resolved_workspace
        return candidate if candidate.is_absolute() else get_data_path() / candidate

    def get_provider(
        self, model: str | None = None, *, provider_name: str | None = None
    ) -> ProviderConfig | None:
        """Get matched provider config (api_key, api_base, extra_headers). Falls back to first available.
        Env vars from ProviderSpec.env_key are used as fallback when config.api_key is empty.
        When *provider_name* is given (e.g. from a profile's ``provider`` field),
        that provider is returned directly — skipping keyword matching."""
        import os

        from yeoman_gateway.providers.registry import PROVIDERS, ProviderSpec, find_by_name

        def _has_api_key(provider_config: ProviderConfig, spec: ProviderSpec) -> bool:
            """Check if provider has api_key in config or env."""
            if provider_config.api_key:
                return True
            # Fallback to env var
            return bool(os.environ.get(spec.env_key))

        # Explicit provider override — skip keyword matching entirely.
        # When the caller names a provider, routing is strict: either that
        # provider resolves with credentials, or we return None. Falling
        # through to keyword/gateway fallback would silently misroute the
        # request (e.g. an openai-pinned embedding call ending up at
        # OpenRouter because OPENAI_API_KEY is missing).
        if provider_name:
            spec = find_by_name(provider_name)
            if spec:
                p = getattr(self.providers, spec.name, None)
                if p and _has_api_key(p, spec):
                    return p
            return None

        model_lower = (model or self.agents.defaults.model).lower()

        # Match by keyword (order follows PROVIDERS registry)
        for spec in PROVIDERS:
            p = getattr(self.providers, spec.name, None)
            if p and any(kw in model_lower for kw in spec.keywords) and _has_api_key(p, spec):
                return p

        # Fallback: gateways first, then others (follows registry order)
        for spec in PROVIDERS:
            p = getattr(self.providers, spec.name, None)
            if p and _has_api_key(p, spec):
                return p
        return None

    def get_api_key(self, model: str | None = None) -> str | None:
        """Get API key for the given model. Falls back to first available key.
        Checks config first, then env vars from ProviderSpec.env_key."""
        import os

        from yeoman_gateway.providers.registry import PROVIDERS

        # Check if provider in config has a key
        p = self.get_provider(model)
        if p and p.api_key:
            return p.api_key

        # Fallback to env vars (check in registry order)
        model_lower = (model or self.agents.defaults.model).lower()

        for spec in PROVIDERS:
            if any(kw in model_lower for kw in spec.keywords):
                env_key = os.environ.get(spec.env_key)
                if env_key:
                    return env_key

        # Fallback: any available key from env (gateways first)
        for spec in PROVIDERS:
            env_key = os.environ.get(spec.env_key)
            if env_key:
                return env_key

        return None
