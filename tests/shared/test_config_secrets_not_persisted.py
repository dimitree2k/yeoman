"""Secrets supplied by the environment never end up in config.json."""

import json
import os
import stat
from pathlib import Path

import pytest
from yeoman_shared.config.loader import load_config, save_config, set_dotenv_value

SECRET_ENV = {
    "OPENROUTER_API_KEY": "fake-openrouter-0000000000",
    "GROQ_API_KEY": "fake-groq-0000000000",
    "ELEVENLABS_API_KEY": "fake-elevenlabs-0000000000",
    "TELEGRAM_BOT_TOKEN": "fake-telegram-0000000000",
    "WHATSAPP_BRIDGE_TOKEN": "fake-bridge-0000000000",
    "TAVILY_API_KEY": "fake-tavily-0000000000",
}


@pytest.fixture
def home(monkeypatch, tmp_path: Path) -> Path:
    home = tmp_path / "yeoman-home"
    home.mkdir()
    monkeypatch.setenv("YEOMAN_HOME", str(home))
    for name in (*SECRET_ENV, "BRAVE_SEARCH_API_KEY"):
        # setenv first so monkeypatch restores the original state afterwards,
        # including keys that set_dotenv_value writes straight into os.environ.
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)
    return home


def _write_config(path: Path, *, with_keys: bool) -> None:
    value = (lambda v: v) if with_keys else (lambda v: "")
    path.write_text(
        json.dumps(
            {
                "configVersion": 3,
                "providers": {
                    "openrouter": {"apiKey": value("stale-openrouter-key")},
                    "groq": {"apiKey": value("stale-groq-key")},
                    "elevenlabs": {"apiKey": value("stale-elevenlabs-key")},
                },
                "channels": {
                    "telegram": {"token": value("stale-telegram-token")},
                    "whatsapp": {"bridgeToken": value("stale-bridge-token")},
                },
                "tools": {"web": {"search": {"tavilyApiKey": value("stale-tavily-key")}}},
            }
        )
    )


def test_save_after_load_keeps_env_secrets_out_of_config(monkeypatch, home: Path) -> None:
    for name, value in SECRET_ENV.items():
        monkeypatch.setenv(name, value)
    config_path = home / "config.json"
    _write_config(config_path, with_keys=False)

    config = load_config(config_path)
    assert config.providers.openrouter.api_key == SECRET_ENV["OPENROUTER_API_KEY"]
    assert config.channels.whatsapp.bridge_token == SECRET_ENV["WHATSAPP_BRIDGE_TOKEN"]

    save_config(config, config_path)

    text = config_path.read_text()
    for value in SECRET_ENV.values():
        assert value not in text
    data = json.loads(text)
    assert data["providers"]["openrouter"]["apiKey"] == ""
    assert data["channels"]["telegram"]["token"] == ""
    assert data["tools"]["web"]["search"]["tavilyApiKey"] == ""


def test_load_scrubs_stale_keys_that_env_supplies(monkeypatch, home: Path) -> None:
    for name, value in SECRET_ENV.items():
        monkeypatch.setenv(name, value)
    config_path = home / "config.json"
    _write_config(config_path, with_keys=True)

    config = load_config(config_path)

    # Runtime still gets the env values, and the file no longer holds any key.
    assert config.providers.groq.api_key == SECRET_ENV["GROQ_API_KEY"]
    assert "stale-" not in config_path.read_text()


def test_secret_without_env_counterpart_is_kept(home: Path) -> None:
    config_path = home / "config.json"
    _write_config(config_path, with_keys=True)

    config = load_config(config_path)
    save_config(config, config_path)

    data = json.loads(config_path.read_text())
    assert data["providers"]["openrouter"]["apiKey"] == "stale-openrouter-key"


def test_brave_fallback_also_counts_as_env_supplied(monkeypatch, home: Path) -> None:
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "fake-brave-0000000000")
    config_path = home / "config.json"
    _write_config(config_path, with_keys=False)

    config = load_config(config_path)
    assert config.tools.web.search.tavily_api_key == "fake-brave-0000000000"
    save_config(config, config_path)
    assert "fake-brave" not in config_path.read_text()


def test_set_dotenv_value_replaces_in_place_and_is_owner_only(monkeypatch, home: Path) -> None:
    env_file = home / ".env"
    env_file.write_text("# header\nA=1\nWHATSAPP_BRIDGE_TOKEN=old\nB='two'\n")
    env_file.chmod(0o644)

    set_dotenv_value("WHATSAPP_BRIDGE_TOKEN", "new-token")
    set_dotenv_value("ADDED_KEY", "x")

    assert (
        env_file.read_text()
        == "# header\nA=1\nWHATSAPP_BRIDGE_TOKEN=new-token\nB='two'\nADDED_KEY=x\n"
    )
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    assert os.environ["WHATSAPP_BRIDGE_TOKEN"] == "new-token"


def test_bridge_token_generation_and_rotation_write_env_not_config(monkeypatch, home: Path) -> None:
    from yeoman_gateway.channels.whatsapp_runtime import WhatsAppRuntimeManager

    config_path = home / "config.json"
    _write_config(config_path, with_keys=False)
    config = load_config(config_path)
    runtime = WhatsAppRuntimeManager(config=config)

    token = runtime.ensure_bridge_token(quiet=True)
    assert f"WHATSAPP_BRIDGE_TOKEN={token}\n" in (home / ".env").read_text()

    old, new = runtime.rotate_bridge_token()
    assert old == token and new != token
    assert f"WHATSAPP_BRIDGE_TOKEN={new}\n" in (home / ".env").read_text()
    assert token not in config_path.read_text()
    assert new not in config_path.read_text()
