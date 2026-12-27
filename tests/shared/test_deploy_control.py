from __future__ import annotations

import json
from pathlib import Path

import pytest
from yeoman_shared import deploy_control


@pytest.mark.parametrize(
    ("text", "mode"),
    [
        ("/restore", "confirm_restore"),
        ("  /RESTORE@yeoman_bot ", "confirm_restore"),
        ("/restore_yes", "restore"),
        ("/restore_yes@yeoman_bot", "restore"),
        ("/deploy", "confirm_now"),
        ("/deploy_yes", "now"),
        ("/deploy status", "status"),
        ("/deploy_status", "status"),
        ("/deploy@yeoman_bot status", "status"),
        ("/deploy_yes status", None),
        ("/restore_status", None),
        ("/restore please", None),
        ("restore", None),
        ("/deploy now now", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_owner_command(text: str | None, mode: str | None) -> None:
    assert deploy_control.parse_owner_command(text) == mode


def test_owner_ids_are_numeric_only() -> None:
    policy = {"owners": {"telegram": ["123", "456|dimi", "@someone", "evil"]}}
    assert deploy_control.telegram_owner_ids(policy) == frozenset({"123", "456"})
    assert deploy_control.telegram_owner_ids({}) == frozenset()


def test_owner_must_write_in_a_private_chat() -> None:
    owners = frozenset({"123"})
    assert deploy_control.is_owner_private_chat(123, "private", owners)
    assert not deploy_control.is_owner_private_chat(123, "group", owners)
    assert not deploy_control.is_owner_private_chat(999, "private", owners)


def test_status_text(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    assert "no automatic deploy" in deploy_control.status_text(state)
    state.write_text(json.dumps({
        "live": "a" * 40, "live_kind": "main", "live_at": "now", "good": "b" * 40,
        "held": "c" * 40, "goods": ["b" * 40, "d" * 40],
    }))
    text = deploy_control.status_text(state)
    assert "aaaaaaaaaa (main" in text and "bbbbbbbbbb" in text and "Held" in text
    assert "Restore points (newest first): bbbbbbbbbb, dddddddddd" in text


def test_start_deploy_unit_runs_systemd_run(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "ops" / "deploy" / "deploy.sh"
    script.parent.mkdir(parents=True)
    script.write_text("#!/bin/sh\n")
    calls: list[list[str]] = []

    class _Done:
        returncode = 0
        stdout = stderr = ""

    monkeypatch.setattr(deploy_control.subprocess, "run", lambda cmd, **_: calls.append(cmd) or _Done())
    ok, unit = deploy_control.start_deploy_unit("restore", repo=tmp_path)
    assert ok and unit.startswith("yeoman-deploy-restore-")
    assert calls[0][:3] == ["systemd-run", "--user", "--collect"]
    assert calls[0][-2:] == [str(script), "restore"]
    assert deploy_control.start_deploy_unit("status", repo=tmp_path)[0] is False
    assert deploy_control.start_deploy_unit("now", repo=tmp_path / "missing")[0] is False


def test_deploy_in_progress_follows_the_lock(tmp_path: Path) -> None:
    import fcntl
    import os
    import time

    lock = tmp_path / "deploy.lock"
    assert not deploy_control.deploy_in_progress(tmp_path)
    lock.write_text("")
    assert not deploy_control.deploy_in_progress(tmp_path)
    with open(lock, "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert deploy_control.deploy_in_progress(tmp_path)
        old = time.time() - deploy_control.DEPLOY_QUIET_MAX_S - 5
        os.utime(lock, (old, old))
        assert not deploy_control.deploy_in_progress(tmp_path)
    assert not deploy_control.deploy_in_progress(tmp_path)


def test_confirm_text_names_the_restore_target(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state.write_text(json.dumps({"live": a, "goods": [a, b, c]}))
    assert "to bbbbbbbbbb" in deploy_control.confirm_text("confirm_restore", state)
    assert "/restore_yes" in deploy_control.confirm_text("confirm_restore", state)
    state.write_text(json.dumps({"live": "x" * 40, "goods": [a, b]}))
    assert "to aaaaaaaaaa" in deploy_control.confirm_text("confirm_restore", state)
    state.write_text(json.dumps({"live": b, "goods": [a, b]}))
    assert "nothing to restore" in deploy_control.confirm_text("confirm_restore", state)
    assert "/deploy_yes" in deploy_control.confirm_text("confirm_now", state)


def test_a_bare_tap_only_asks(monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(deploy_control, "start_deploy_unit", lambda mode: started.append(mode) or (True, "u"))
    deploy_control.handle_owner_command("confirm_restore")
    assert started == []
    deploy_control.handle_owner_command("restore")
    assert started == ["restore"]


def test_owner_menu_names_are_valid_telegram_commands() -> None:
    import re

    for name, description in deploy_control.OWNER_MENU:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", name)
        assert deploy_control.parse_owner_command(f"/{name}") is not None
        assert 3 <= len(description) <= 256
