"""Tests for shared configuration schema and loading."""

import json

import pytest
from pydantic import ValidationError
from yeoman_shared.config.loader import _migrate_config, load_config
from yeoman_shared.config.schema import (
    Config,
    ConsciousnessConfig,
    IpcConfig,
)
from yeoman_shared.utils.helpers import get_run_path


def test_ipc_config_defaults() -> None:
    cfg = IpcConfig()
    assert cfg.gateway_socket_path == "~/.yeoman/run/gateway.sock"
    assert cfg.overseer_socket_path == "~/.yeoman/run/overseer.sock"
    assert cfg.command_rate_limit == 10


def test_config_has_ipc() -> None:
    assert isinstance(Config().ipc, IpcConfig)


def test_loading_config_ignores_legacy_webhooks(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "configVersion": 3,
                "gateway": {"port": 18791},
                "webhooks": {
                    "enabled": True,
                    "sources": {
                        "github": {
                            "secret_env": "TEST_WEBHOOK_KEY",
                            "deliver_to": {"channel": "whatsapp", "chat_id": "test"},
                        },
                    },
                },
            }
        )
    )

    loaded = load_config(config_path)

    assert loaded.gateway.port == 18791
    assert "webhooks" not in loaded.model_dump()


def test_legacy_bridge_runtime_is_folded_into_channel_config() -> None:
    migrated = _migrate_config(
        {
            "configVersion": 2,
            "channels": {"whatsapp": {"bridgeHost": "channel-host"}},
            "runtime": {
                "whatsappBridge": {
                    "host": "legacy-host",
                    "port": 3999,
                    "token": "legacy-token",
                    "autoRepair": False,
                    "startupTimeoutMs": 22000,
                    "maxPayloadBytes": 131072,
                }
            },
        }
    )

    whatsapp = migrated["channels"]["whatsapp"]
    assert "runtime" not in migrated
    assert whatsapp["bridgeHost"] == "channel-host"
    assert whatsapp["bridgePort"] == 3999
    assert whatsapp["bridgeToken"] == "legacy-token"
    assert whatsapp["bridgeAutoRepair"] is False
    assert whatsapp["bridgeStartupTimeoutMs"] == 22000
    assert whatsapp["maxPayloadBytes"] == 131072


def test_loading_config_drops_legacy_bridge_runtime_block(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "configVersion": 2,
                "channels": {"whatsapp": {"enabled": True}},
                "runtime": {"whatsappBridge": {"port": 3999}},
            }
        )
    )

    loaded = load_config(config_path)

    persisted = json.loads(config_path.read_text())
    assert loaded.channels.whatsapp.bridge_port == 3999
    assert "runtime" not in persisted


def test_consciousness_config_defaults_disabled() -> None:
    cfg = ConsciousnessConfig()
    assert cfg.enabled is False
    assert cfg.owner_dm_default_enabled is False
    assert cfg.default_daily_cap == 1
    assert cfg.burst_enabled is False


def test_consciousness_config_accepts_aliases() -> None:
    cfg = ConsciousnessConfig.model_validate(
        {
            "enabled": True,
            "ownerDmDefaultEnabled": True,
            "maxSpeakupLengthChars": 240,
            "defaultDailyCap": 2,
            "approvalTimeoutSeconds": 900,
            "burstEnabled": True,
            "burstThresholdMessages": 6,
            "burstWindowMinutes": 10,
        }
    )
    assert cfg.enabled is True
    assert cfg.owner_dm_default_enabled is True
    assert cfg.burst_enabled is True


def test_consciousness_config_accepts_snake_case_from_loader() -> None:
    cfg = ConsciousnessConfig.model_validate(
        {
            "enabled": True,
            "owner_dm_default_enabled": True,
            "max_speakup_length_chars": 240,
            "default_daily_cap": 2,
            "approval_timeout_seconds": 900,
            "burst_enabled": True,
            "burst_threshold_messages": 6,
            "burst_window_minutes": 10,
        }
    )
    assert cfg.enabled is True
    assert cfg.owner_dm_default_enabled is True
    assert cfg.default_daily_cap == 2
    assert cfg.burst_enabled is True
    assert cfg.burst_threshold_messages == 6
    assert cfg.burst_window_minutes == 10


def test_consciousness_config_ignores_removed_keys() -> None:
    """Runtime configs may still carry the retired keys; loading must not break."""
    cfg = ConsciousnessConfig.model_validate(
        {
            "enabled": True,
            "cronHour": 8,
            "cronMinute": 30,
            "agentMaxIterations": 4,
            "agentMaxInputTokens": 12000,
            "cron_hour": 8,
            "cron_minute": 30,
            "agent_max_iterations": 4,
            "agent_max_input_tokens": 12000,
        }
    )

    assert cfg.enabled is True
    assert not hasattr(cfg, "cron_hour")
    assert not hasattr(cfg, "cron_minute")
    assert not hasattr(cfg, "agent_max_iterations")
    assert not hasattr(cfg, "agent_max_input_tokens")


@pytest.mark.parametrize(
    "payload",
    [
        {"defaultDailyCap": 11},
        {"burstThresholdMessages": 1},
    ],
)
def test_consciousness_config_rejects_invalid_values(payload: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        ConsciousnessConfig.model_validate(payload)


def test_config_has_consciousness() -> None:
    cfg = Config()
    assert isinstance(cfg.consciousness, ConsciousnessConfig)
    assert cfg.consciousness.enabled is False


def test_config_does_not_generate_legacy_consciousness_model_routes() -> None:
    cfg = Config()
    assert not any(route.startswith("consciousness.") for route in cfg.models.routes)
    assert "consciousness_judgment" not in cfg.models.profiles


def test_config_has_assistant_model_route() -> None:
    cfg = Config()
    profile = cfg.models.profiles[cfg.models.routes["assistant.reply"]]
    assert profile.kind == "chat"
    assert profile.model is not None


def test_run_path_uses_canonical_runtime_root(tmp_path, monkeypatch) -> None:
    runtime = tmp_path / "yeoman"
    monkeypatch.setenv("YEOMAN_HOME", str(runtime))

    assert get_run_path() == runtime / "run"
    assert (runtime / "run").is_dir()


def test_memory_session_state_default_is_runtime_owned() -> None:
    assert Config().memory.wal.state_dir == "data/memory/session-state"
