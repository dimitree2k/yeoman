"""A config.json that cannot be loaded stops the program instead of running on defaults."""

import json

import pytest
from yeoman_shared.config.loader import ConfigLoadError, load_config


def test_invalid_config_raises_and_leaves_the_file_alone(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    original = json.dumps({"configVersion": 3, "processing": {"budgets": {"unknownKey": 1}}})
    config_path.write_text(original)

    with pytest.raises(ConfigLoadError, match="processing.budgets.unknown_key"):
        load_config(config_path)

    assert config_path.read_text() == original


def test_malformed_json_raises(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text("{not json")

    with pytest.raises(ConfigLoadError, match=str(config_path)):
        load_config(config_path)


def test_missing_config_still_loads_defaults(tmp_path) -> None:
    assert load_config(tmp_path / "config.json").gateway.port == 18790
