"""An older config.json with settings that were removed still loads."""

import json

from yeoman_shared.config.loader import load_config


def test_retired_processing_keys_are_dropped_and_the_rest_is_kept(tmp_path) -> None:
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "configVersion": 3,
                "gateway": {"port": 18791},
                "processing": {
                    "extraction": {"enabled": False},
                    "threads": {"maxGenerationsPerThread": 1, "maxActivePerChat": 3},
                    "retention": {"sharedFactDays": 90, "unresolvedDays": 45},
                    "reception": {
                        "alertHour": 8,
                        "stickerVision": False,
                        "lessonsApproval": "owner",
                        "digestHour": 6,
                    },
                },
            }
        )
    )

    loaded = load_config(config_path)

    assert loaded.gateway.port == 18791
    assert loaded.processing.threads.max_active_per_chat == 3
    assert loaded.processing.retention.unresolved_days == 45
    assert loaded.processing.reception.digest_hour == 6

    rewritten = json.loads(config_path.read_text())["processing"]
    assert "extraction" not in rewritten
    assert "maxGenerationsPerThread" not in rewritten["threads"]
    assert "sharedFactDays" not in rewritten["retention"]
    for key in ("alertHour", "stickerVision", "lessonsApproval"):
        assert key not in rewritten["reception"]
