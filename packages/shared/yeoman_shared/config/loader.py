"""Configuration loading utilities."""

import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from yeoman_shared.config.defaults import apply_missing_defaults
from yeoman_shared.config.schema import (
    Config,
    UnsupportedHistoryConfigError,
    _reject_disabled_history_selectors,
)
from yeoman_shared.utils.backups import backup_file

CONFIG_VERSION = 3


class ConfigLoadError(ValueError):
    """config.json exists but cannot be parsed or validated.

    Running on the default configuration instead would start without channels
    and could later save those defaults over the real file, so this is fatal.
    """


def get_config_path() -> Path:
    """Get the default configuration file path."""
    return get_data_dir() / "config.json"


def get_data_dir() -> Path:
    """Get the yeoman data directory."""
    from yeoman_shared.utils.helpers import get_data_path

    return get_data_path()


def _load_dotenv() -> None:
    """Load ~/.yeoman/.env (or $YEOMAN_HOME/.env) into os.environ.

    Existing environment variables are never overwritten — real env vars
    always take priority over the .env file.
    """
    from yeoman_shared.utils.helpers import get_yeoman_home

    base = get_yeoman_home()
    env_file = base / ".env"
    if not env_file.exists():
        return
    try:
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            # Strip surrounding quotes (single or double)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


def set_dotenv_value(key: str, value: str) -> Path:
    """Write ``key=value`` into ~/.yeoman/.env (owner-only) and os.environ.

    Replaces an existing ``key=`` line in place or appends one; every other
    line is kept byte for byte. The file is replaced atomically with 0600.
    """
    from yeoman_shared.utils.helpers import get_yeoman_home

    env_file = get_yeoman_home() / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    new_line = f"{key}={value}"
    replaced = False
    for index, line in enumerate(lines):
        name, sep, _ = line.strip().partition("=")
        if sep and name.strip().removeprefix("export ").strip() == key:
            lines[index] = new_line
            replaced = True
    if not replaced:
        lines.append(new_line)
    fd, tmp_raw = tempfile.mkstemp(prefix=".env.tmp-", dir=str(env_file.parent), text=True)
    tmp_path = Path(tmp_raw)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp_path, env_file)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    os.environ[key] = value
    return env_file


def _secret_env_bindings() -> list[tuple[tuple[str, ...], tuple[str, ...]]]:
    """Return every config secret field with the env vars that supply it.

    Each entry is ``(snake_case field path, env var names in priority order)``.
    The first non-empty env var wins. This one table drives both reading
    (``_apply_env_overrides``) and writing (``_config_payload``), so a secret
    loaded from the environment is never written back into config.json.
    """
    from yeoman_gateway.providers.registry import PROVIDERS

    bindings: list[tuple[tuple[str, ...], tuple[str, ...]]] = [
        (("providers", spec.name, "api_key"), (spec.env_key,)) for spec in PROVIDERS if spec.env_key
    ]
    bindings += [
        # ElevenLabs is not in PROVIDERS.
        (("providers", "elevenlabs", "api_key"), ("ELEVENLABS_API_KEY",)),
        (("channels", "telegram", "token"), ("TELEGRAM_BOT_TOKEN",)),
        (("channels", "whatsapp", "bridge_token"), ("WHATSAPP_BRIDGE_TOKEN",)),
        # Prefer Tavily; BRAVE_SEARCH_API_KEY stays as backward-compatible fallback.
        (("tools", "web", "search", "tavily_api_key"), ("TAVILY_API_KEY", "BRAVE_SEARCH_API_KEY")),
    ]
    return bindings


def _env_secret(env_names: tuple[str, ...]) -> str:
    for name in env_names:
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def _apply_env_overrides(config: Config) -> Config:
    """Patch api_keys and tokens from environment variables.

    Environment variables (including those loaded from .env) take priority
    over values already present in config.json. This means the .env file
    is the canonical source for secrets; config.json can have empty keys.
    """
    from yeoman_shared.config.schema import ProviderConfig

    for path, env_names in _secret_env_bindings():
        env_val = _env_secret(env_names)
        if not env_val:
            continue
        *parents, field = path
        target: Any = config
        for name in parents:
            target = getattr(target, name, None)
            if target is None:
                break
        if target is None:
            continue
        if parents[0] == "providers" and not isinstance(target, ProviderConfig):
            continue
        setattr(target, field, env_val)
    return config


def _blank_env_supplied_secrets(data: dict[str, Any]) -> None:
    """Empty every secret field (snake_case dump) whose value the environment supplies."""
    for path, env_names in _secret_env_bindings():
        if not _env_secret(env_names):
            continue
        *parents, field = path
        node: Any = data
        for name in parents:
            node = node.get(name) if isinstance(node, dict) else None
        if isinstance(node, dict) and node.get(field):
            node[field] = ""


def load_config(config_path: Path | None = None) -> Config:
    """Load configuration from file, or the defaults when no file exists.

    Loading order:
      1. Parse ~/.yeoman/.env and inject into os.environ (if not already set).
      2. Load config.json, applying schema migration.
      3. Override empty api_key / token fields with env var values.

    Args:
        config_path: Optional path to config file. Uses default if not provided.

    Returns:
        Loaded configuration object.

    Raises:
        ConfigLoadError: config.json exists but is not valid JSON or fails validation.
    """
    _load_dotenv()

    path = config_path or get_config_path()

    if path.exists():
        try:
            with open(path) as f:
                raw = json.load(f)

            original = convert_keys(raw)
            migrated_raw, _changed = _migrate_config_with_change(raw)
            validated = Config.model_validate(convert_keys(migrated_raw))
            _restore_path_default_provenance(validated, original)
            persisted = _config_payload(validated)
            if raw != persisted:
                _backup_config(path)
                _atomic_write_config(path, validated)
            return _apply_env_overrides(validated)
        except UnsupportedHistoryConfigError:
            raise
        except (json.JSONDecodeError, ValueError) as e:
            raise ConfigLoadError(f"Cannot load config from {path}: {e}") from e

    return _apply_env_overrides(Config())


def save_config(config: Config, config_path: Path | None = None) -> None:
    """Save configuration to file.

    Args:
        config: Configuration to save.
        config_path: Optional path to save to. Uses default if not provided.
    """
    path = config_path or get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    _backup_config(path)
    _atomic_write_config(path, config)


def _migrate_config(data: dict[str, Any]) -> dict[str, Any]:
    """Backward-compatible migration helper returning migrated payload only."""
    migrated, _ = _migrate_config_with_change(data)
    return migrated


def _restore_path_default_provenance(config: Config, original: Any) -> None:
    """Undo migration's inserted path defaults so runtime can distinguish omissions."""
    root = original if isinstance(original, dict) else {}
    channels = root.get("channels") if isinstance(root.get("channels"), dict) else {}
    whatsapp = channels.get("whatsapp") if isinstance(channels.get("whatsapp"), dict) else {}
    agents = root.get("agents") if isinstance(root.get("agents"), dict) else {}
    agent_defaults = agents.get("defaults") if isinstance(agents.get("defaults"), dict) else {}
    memory = root.get("memory") if isinstance(root.get("memory"), dict) else {}
    if "db_path" not in memory:
        legacy_memory = root.get("memory2")
        if isinstance(legacy_memory, dict) and "db_path" in legacy_memory:
            memory = {**memory, "db_path": legacy_memory["db_path"]}
    knowledge = root.get("knowledge") if isinstance(root.get("knowledge"), dict) else {}
    ipc = root.get("ipc") if isinstance(root.get("ipc"), dict) else {}

    for model, source, fields in (
        (config.channels.whatsapp, whatsapp, ("auth_dir",)),
        (config.channels.whatsapp.media, whatsapp.get("media", {}), ("incoming_dir", "outgoing_dir")),
        (config.agents.defaults, agent_defaults, ("workspace",)),
        (config.memory, memory, ("db_path",)),
        (config.memory.wal, memory.get("wal", {}), ("state_dir",)),
        (config.knowledge, knowledge, ("db_path", "legacy_contacts_paths", "legacy_memory_paths")),
        (config.ipc, ipc, ("gateway_socket_path",)),
    ):
        for field in fields:
            if not isinstance(source, dict) or field not in source:
                model.__pydantic_fields_set__.discard(field)


# Settings that were removed from sections which reject unknown keys. An
# older config.json still carries them, so they are dropped before validation.
_RETIRED_KEYS: tuple[tuple[str, ...], ...] = (
    ("processing", "extraction"),
    ("processing", "threads", "max_generations_per_thread"),
    ("processing", "retention", "shared_fact_days"),
    ("processing", "reception", "alert_hour"),
    ("processing", "reception", "sticker_vision"),
    ("processing", "reception", "lessons_approval"),
)


def _drop_retired_keys(snake: dict[str, Any]) -> None:
    for *parents, key in _RETIRED_KEYS:
        section: Any = snake
        for part in parents:
            section = section.get(part) if isinstance(section, dict) else None
        if isinstance(section, dict):
            section.pop(key, None)


def _migrate_config_with_change(data: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Migrate old config formats to current schema version.

    Returns:
        (migrated_data, changed)
    """
    if not isinstance(data, dict):
        raise ValueError("Config root must be a JSON object")

    original = json.dumps(data, sort_keys=True, separators=(",", ":"))
    data = json.loads(json.dumps(data))

    # Legacy key migrations on camelCase payload before snake_case normalization.
    # Move tools.exec.restrictToWorkspace → tools.restrictToWorkspace
    tools = data.get("tools", {})
    if not isinstance(tools, dict):
        tools = {}
        data["tools"] = tools

    exec_cfg = tools.get("exec", {})
    if not isinstance(exec_cfg, dict):
        exec_cfg = {}
        tools["exec"] = exec_cfg

    if "restrictToWorkspace" in exec_cfg and "restrictToWorkspace" not in tools:
        tools["restrictToWorkspace"] = exec_cfg.pop("restrictToWorkspace")

    # Legacy shortcuts → tools.exec.isolation.*
    isolation_cfg = exec_cfg.get("isolation")
    if not isinstance(isolation_cfg, dict):
        isolation_cfg = {}
        exec_cfg["isolation"] = isolation_cfg

    if "isolationEnabled" in exec_cfg and "enabled" not in isolation_cfg:
        isolation_cfg["enabled"] = exec_cfg.pop("isolationEnabled")

    if "isolationBackend" in exec_cfg and "backend" not in isolation_cfg:
        isolation_cfg["backend"] = exec_cfg.pop("isolationBackend")

    if "allowlist" in isolation_cfg and "allowlistPath" not in isolation_cfg:
        isolation_cfg["allowlistPath"] = isolation_cfg.pop("allowlist")

    channels = data.get("channels")
    if isinstance(channels, dict):
        wa = channels.get("whatsapp")
        if isinstance(wa, dict):
            bridge_url = wa.get("bridgeUrl")
            if isinstance(bridge_url, str) and bridge_url.strip():
                parsed = urlparse(bridge_url)
                if "bridgeHost" not in wa and parsed.hostname:
                    wa["bridgeHost"] = parsed.hostname
                if "bridgePort" not in wa and parsed.port is not None:
                    wa["bridgePort"] = parsed.port

    # Retired history selectors are ignored only when they never explicitly disable.
    _reject_disabled_history_selectors(data.get("history"))

    # Normalize to snake_case for semantic migrations.
    snake = convert_keys(data)
    if not isinstance(snake, dict):
        raise ValueError("Config migration produced invalid root payload")

    _reject_disabled_history_selectors(snake.get("history"))
    snake.pop("history", None)

    channels_cfg = snake.get("channels")
    whatsapp_cfg = channels_cfg.get("whatsapp") if isinstance(channels_cfg, dict) else None
    if isinstance(whatsapp_cfg, dict):
        if "window_limit" in whatsapp_cfg and "reply_context_window_limit" not in whatsapp_cfg:
            whatsapp_cfg["reply_context_window_limit"] = whatsapp_cfg["window_limit"]
        if "line_max_chars" in whatsapp_cfg and "reply_context_line_max_chars" not in whatsapp_cfg:
            whatsapp_cfg["reply_context_line_max_chars"] = whatsapp_cfg["line_max_chars"]
        whatsapp_cfg.pop("window_limit", None)
        whatsapp_cfg.pop("line_max_chars", None)

    # `runtime.whatsappBridge` was an unused second copy of the operational
    # Bridge settings. Fold it into the channel config once, with the channel
    # value winning when both files contain a value, then drop the legacy copy.
    runtime_cfg = snake.pop("runtime", None)
    legacy_bridge = runtime_cfg.get("whatsapp_bridge") if isinstance(runtime_cfg, dict) else None
    if isinstance(legacy_bridge, dict):
        if not isinstance(channels_cfg, dict):
            channels_cfg = {}
            snake["channels"] = channels_cfg
        if not isinstance(whatsapp_cfg, dict):
            whatsapp_cfg = {}
            channels_cfg["whatsapp"] = whatsapp_cfg

        for channel_key, legacy_key in (
            ("bridge_host", "host"),
            ("bridge_port", "port"),
            ("bridge_token", "token"),
            ("bridge_auto_repair", "auto_repair"),
            ("bridge_startup_timeout_ms", "startup_timeout_ms"),
            ("max_payload_bytes", "max_payload_bytes"),
        ):
            if channel_key not in whatsapp_cfg and legacy_key in legacy_bridge:
                whatsapp_cfg[channel_key] = legacy_bridge[legacy_key]

    # Collapse deprecated memory2 config into single memory config.
    memory_cfg = snake.get("memory")
    memory2_cfg = snake.get("memory2")
    if isinstance(memory2_cfg, dict):
        if not isinstance(memory_cfg, dict):
            memory_cfg = {}
            snake["memory"] = memory_cfg
        for key in ("enabled", "mode", "db_path", "capture", "recall", "embedding", "scoring", "acl", "wal"):
            if key in memory2_cfg:
                memory_cfg[key] = memory2_cfg[key]
        snake.pop("memory2", None)

    _drop_retired_keys(snake)

    apply_missing_defaults(snake)
    snake["config_version"] = CONFIG_VERSION

    migrated = convert_to_camel(snake)
    changed = original != json.dumps(migrated, sort_keys=True, separators=(",", ":"))
    return migrated, changed


def _backup_config(path: Path) -> None:
    """Snapshot config into "backups/config" before a rewrite.

    Identical content is never snapshotted twice and snapshots older
    than the retention window (30 days by default) are pruned; see
    :mod:`yeoman_shared.utils.backups`.
    """
    backup_file(path, category="config")


def _atomic_write_config(path: Path, config: Config) -> None:
    """Atomically write config as camelCase JSON with secure permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = _config_payload(config)
    fd, tmp_raw = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=str(path.parent), text=True)
    tmp_path = Path(tmp_raw)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        try:
            tmp_path.chmod(0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _config_payload(config: Config) -> dict[str, Any]:
    """Build the JSON written to config.json.

    Unset home paths are omitted so serialized defaults retain their provenance,
    and secrets supplied by the environment are written as empty strings.
    """
    data = config.model_dump()
    path_fields = (
        (config.channels.whatsapp, data["channels"]["whatsapp"], ("auth_dir",)),
        (
            config.channels.whatsapp.media,
            data["channels"]["whatsapp"]["media"],
            ("incoming_dir", "outgoing_dir"),
        ),
        (config.agents.defaults, data["agents"]["defaults"], ("workspace",)),
        (config.memory, data["memory"], ("db_path",)),
        (config.memory.wal, data["memory"]["wal"], ("state_dir",)),
        (
            config.knowledge,
            data["knowledge"],
            ("db_path", "legacy_contacts_paths", "legacy_memory_paths"),
        ),
        (config.ipc, data["ipc"], ("gateway_socket_path",)),
    )
    for model, payload, fields in path_fields:
        for field in fields:
            if field not in model.model_fields_set:
                payload.pop(field, None)
    _blank_env_supplied_secrets(data)
    return convert_to_camel(data)


def convert_keys(data: Any) -> Any:
    """Convert camelCase keys to snake_case for Pydantic."""
    if isinstance(data, dict):
        return {camel_to_snake(k): convert_keys(v) for k, v in data.items()}
    if isinstance(data, list):
        return [convert_keys(item) for item in data]
    return data


def convert_to_camel(data: Any) -> Any:
    """Convert snake_case keys to camelCase."""
    if isinstance(data, dict):
        return {snake_to_camel(k): convert_to_camel(v) for k, v in data.items()}
    if isinstance(data, list):
        return [convert_to_camel(item) for item in data]
    return data


def camel_to_snake(name: str) -> str:
    """Convert camelCase to snake_case."""
    result = []
    for i, char in enumerate(name):
        if char.isupper() and i > 0:
            result.append("_")
        result.append(char.lower())
    return "".join(result)


def snake_to_camel(name: str) -> str:
    """Convert snake_case to camelCase."""
    components = name.split("_")
    return components[0] + "".join(x.title() for x in components[1:])
