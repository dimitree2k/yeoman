"""ops/deploy/deploy.sh against a throwaway repo with stubbed yeoman, systemctl and gh."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "ops" / "deploy" / "deploy.sh"

STUB_YEOMAN = """#!/usr/bin/env bash
# Fake deploy: records the source and commit; a commit with a BAD file never connects.
[ "$1" = --help ] && exit 0
src="${YEOMAN_SOURCE_DIR:?}"
echo "$src $(git -C "$src" rev-parse HEAD)" >> "$STUB_DIR/deploys"
if [ -e "$src/BAD" ]; then echo "starting" >> "$YEOMAN_GATEWAY_LOG"; exit 0; fi
echo "Connected to WhatsApp bridge (protocol v6)" >> "$YEOMAN_GATEWAY_LOG"
"""


def _run(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        cmd, cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def world(tmp_path: Path):
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    stubs = tmp_path / "stubs"
    home = tmp_path / "yh"
    stubs.mkdir()
    (home / "var" / "logs").mkdir(parents=True)
    log = home / "var" / "logs" / "gateway.log"
    log.write_text("")
    _run(["git", "init", "-q", "--bare", "-b", "main", str(origin)])
    _run(["git", "clone", "-q", str(origin), str(repo)])
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }

    def commit(name: str, *, bad: bool = False) -> str:
        work = tmp_path / "work"
        if not work.exists():
            _run(["git", "clone", "-q", str(origin), str(work)])
        (work / f"{name}.txt").write_text(name)
        if bad:
            (work / "BAD").write_text("x")
        elif (work / "BAD").exists():
            (work / "BAD").unlink()
        _run(["git", "add", "-A"], cwd=work)
        _run(["git", "commit", "-q", "-m", name], cwd=work, env=git_env)
        _run(["git", "push", "-q", "origin", "HEAD:main"], cwd=work)
        return _run(["git", "rev-parse", "HEAD"], cwd=work)

    first = commit("first")
    _run(["git", "pull", "-q", "--ff-only"], cwd=repo, env=git_env)
    (repo / "bin").mkdir(exist_ok=True)

    for name, body in {
        "yeoman": STUB_YEOMAN,
        "systemctl": "#!/bin/sh\nexit 0\n",
        "gh": '#!/bin/sh\necho "${GH_CHECKS:-completed success}"\n',
        "npm": "#!/bin/sh\nexit 0\n",
    }.items():
        path = stubs / name
        path.write_text(body)
        path.chmod(0o755)

    env = {
        **git_env,
        "PATH": f"{stubs}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "YEOMAN_HOME": str(home),
        "YEOMAN_DEPLOY_REPO": str(repo),
        "YEOMAN_GOOD_WORKTREE": str(tmp_path / "good"),
        "YEOMAN_GATEWAY_LOG": str(log),
        "YEOMAN_BIN": str(stubs / "yeoman"),
        "STUB_DIR": str(stubs),
        "DEPLOY_SMOKE_S": "3",
        "DEPLOY_SMOKE_POLL_S": "1",
        "DEPLOY_NO_NOTIFY": "1",
    }

    def deploy(mode: str, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPT), mode], env={**env, **extra}, capture_output=True, text=True
        )

    def state() -> dict:
        return json.loads((home / "data" / "ops" / "deploy" / "state.json").read_text())

    def deploys() -> list[str]:
        path = stubs / "deploys"
        return path.read_text().splitlines() if path.exists() else []

    return {"commit": commit, "deploy": deploy, "state": state, "deploys": deploys,
            "repo": repo, "good": tmp_path / "good", "first": first, "home": home}


def test_nothing_to_do_adopts_the_running_version(world) -> None:
    result = world["deploy"]("auto")
    assert result.returncode == 0, result.stdout + result.stderr
    assert world["state"]()["good"] == world["first"]
    assert world["deploys"]() == []


def test_new_merge_is_deployed_from_the_main_checkout(world) -> None:
    world["deploy"]("auto")
    second = world["commit"]("second")
    result = world["deploy"]("auto")
    assert result.returncode == 0, result.stdout + result.stderr
    state = world["state"]()
    assert state["live"] == second and state["live_kind"] == "main"
    assert state["goods"][:2] == [second, world["first"]]
    assert world["deploys"]() == [f"{world['repo']} {second}"]
    assert _run(["git", "-C", str(world["repo"]), "rev-parse", "HEAD"]) == second


def test_pending_ci_waits(world) -> None:
    world["deploy"]("auto")
    world["commit"]("second")
    result = world["deploy"]("auto", GH_CHECKS="in_progress null")
    assert result.returncode == 5
    assert world["deploys"]() == []


def test_red_ci_is_not_deployed_but_now_forces_it(world) -> None:
    world["deploy"]("auto")
    second = world["commit"]("second")
    assert world["deploy"]("auto", GH_CHECKS="completed failure").returncode == 2
    assert world["deploys"]() == []
    assert world["deploy"]("now", GH_CHECKS="completed failure").returncode == 0
    assert world["state"]()["live"] == second


def test_failed_smoke_rolls_back_and_holds_the_commit(world) -> None:
    world["deploy"]("auto")
    bad = world["commit"]("bad", bad=True)
    result = world["deploy"]("auto")
    assert result.returncode == 1, result.stdout + result.stderr
    state = world["state"]()
    assert state["held"] == bad
    assert state["live"] == world["first"] and state["live_kind"] == "restore"
    assert world["deploys"]()[-1] == f"{world['good']} {world['first']}"
    # The held commit is not retried; the main checkout stays on main.
    assert world["deploy"]("auto").returncode == 1
    assert len(world["deploys"]()) == 2
    assert _run(["git", "-C", str(world["repo"]), "symbolic-ref", "--short", "HEAD"]) == "main"
    # A newer merge is tried again and deployed from the main checkout.
    fixed = world["commit"]("fixed")
    assert world["deploy"]("auto").returncode == 0
    state = world["state"]()
    assert state["live"] == fixed and state["held"] == "" and state["live_kind"] == "main"


def test_restore_goes_one_good_version_further_back_each_time(world) -> None:
    world["deploy"]("auto")
    second = world["commit"]("second")
    world["deploy"]("auto")
    third = world["commit"]("third")
    world["deploy"]("auto")
    assert world["state"]()["goods"][:3] == [third, second, world["first"]]

    assert world["deploy"]("restore").returncode == 0
    state = world["state"]()
    assert state["live"] == second and state["held"] == third
    assert world["deploy"]("restore").returncode == 0
    assert world["state"]()["live"] == world["first"]
    # The held commit stays held for auto mode.
    assert world["deploy"]("auto").returncode == 1


def test_dirty_main_checkout_is_not_touched(world) -> None:
    world["deploy"]("auto")
    world["commit"]("second")
    (world["repo"] / "first.txt").write_text("local edit")
    assert world["deploy"]("auto").returncode == 2
    assert world["deploys"]() == []


def test_auto_switch_off(world) -> None:
    world["deploy"]("auto")
    world["commit"]("second")
    (world["home"] / "data" / "ops" / "deploy" / "auto").write_text("off\n")
    assert world["deploy"]("auto").returncode == 6
    assert world["deploys"]() == []


def test_hand_run_deploy_counts_as_live(world) -> None:
    world["deploy"]("auto")
    second = world["commit"]("second")
    _run(["git", "-C", str(world["repo"]), "pull", "-q", "--ff-only"])
    (world["home"] / "data" / "ops" / "deploy" / "last-deploy.json").write_text(json.dumps(
        {"sha": second, "source": str(world["repo"]), "at": "2026-12-27T10:00:00+0100"}
    ))
    assert world["deploy"]("auto").returncode == 0
    assert world["deploys"]() == []
    state = world["state"]()
    assert state["live"] == second and state["live_kind"] == "manual"
    assert state["good"] == second
    # A later automatic deploy is not undone by the old hand-run record.
    third = world["commit"]("third")
    assert world["deploy"]("auto").returncode == 0
    assert world["deploy"]("auto").returncode == 0
    state = world["state"]()
    assert state["live"] == third and state["live_kind"] == "main"
    assert world["deploys"]() == [f"{world['repo']} {third}"]
