"""An older policy.json with trend settings still loads."""

import json

from yeoman_gateway.policy.loader import load_policy


def test_trends_blocks_are_dropped_from_defaults_and_chats(tmp_path) -> None:
    trends = {"enabled": False, "topics": "", "avoid": ""}
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "version": 2,
                "defaults": {"trends": trends},
                "channels": {
                    "whatsapp": {
                        "default": {"trends": trends},
                        "chats": {"group@g.us": {"trends": trends, "comment": "kept"}},
                    },
                },
            }
        )
    )

    policy = load_policy(policy_path)

    assert policy.channels["whatsapp"].chats["group@g.us"].comment == "kept"
