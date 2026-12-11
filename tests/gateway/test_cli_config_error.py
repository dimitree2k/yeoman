"""The yeoman command reports an unloadable config.json in one line and exits 1."""

import pytest
import yeoman_gateway.__main__ as entry
from yeoman_shared.config.loader import ConfigLoadError


def test_config_load_error_exits_with_message(monkeypatch, capsys) -> None:
    def broken_app() -> None:
        raise ConfigLoadError("Cannot load config from /x/config.json: bad")

    monkeypatch.setattr(entry, "app", broken_app)

    with pytest.raises(SystemExit) as exit_info:
        entry.main()

    assert exit_info.value.code == 1
    assert capsys.readouterr().err.strip() == (
        "Error: Cannot load config from /x/config.json: bad"
    )
