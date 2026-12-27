"""Owner deploy commands from Telegram: ``/restore``, ``/deploy`` and ``/deploy status``.

The Gateway's Telegram channel and the Overseer's fallback poller (used while the
Gateway is down) both parse the command here and start ``ops/deploy/deploy.sh`` as a
transient systemd unit, so the run survives the restarts it causes. The script sends
its own Telegram result.

Only an explicit slash command from a numeric owner id in ``policy.json``
``owners.telegram``, sent in a private chat, is accepted.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from yeoman_shared.utils.helpers import get_yeoman_home

#: Owner commands -> script mode. A bare ``/restore`` or ``/deploy`` (one tap in the
#: Telegram menu) only asks for confirmation; ``/restore_yes`` and ``/deploy_yes`` act.
_COMMAND = re.compile(
    r"^/(restore|deploy)(?:_(yes|status))?(?:@\w+)?(?:\s+(status))?\s*$", re.IGNORECASE
)
_MODES = {
    ("restore", None): "confirm_restore",
    ("restore", "yes"): "restore",
    ("deploy", None): "confirm_now",
    ("deploy", "yes"): "now",
    ("deploy", "status"): "status",
}

#: The owner's command menu in the private chat (names allow no spaces).
OWNER_MENU = (
    ("deploy_status", "What is live, restore points"),
    ("restore", "Go back to the last good version (asks first)"),
    ("deploy", "Deploy origin/main now (asks first)"),
)

STARTED_REPLIES = {
    "restore": "⏪ Restore started: going back to the last version that passed the smoke check. "
    "The result follows here in a few minutes.",
    "now": "🚀 Deploy of origin/main started. The result follows here in a few minutes.",
}


def parse_owner_command(text: str | None) -> str | None:
    """Return the deploy script mode for an exact owner command, else None."""
    match = _COMMAND.match((text or "").strip())
    if match is None:
        return None
    suffix, arg = (match.group(2) or "").lower(), (match.group(3) or "").lower()
    if suffix and arg:
        return None
    return _MODES.get((match.group(1).lower(), suffix or arg or None))


def telegram_owner_ids(policy: dict[str, Any] | None = None) -> frozenset[str]:
    """Numeric Telegram owner ids from ``policy.json`` (usernames never count)."""
    if policy is None:
        try:
            policy = json.loads((get_yeoman_home() / "policy.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return frozenset()
    owners = (policy.get("owners") or {}).get("telegram") or []
    ids = {str(entry).split("|", 1)[0].strip() for entry in owners}
    return frozenset(i for i in ids if i.isdigit())


def is_owner_private_chat(user_id: object, chat_type: str | None, owners: frozenset[str]) -> bool:
    return chat_type == "private" and str(user_id) in owners


#: A deploy that holds the lock longer than this no longer silences the Overseer.
DEPLOY_QUIET_MAX_S = 30 * 60


def deploy_in_progress(run_dir: Path | None = None, *, max_age_s: float = DEPLOY_QUIET_MAX_S) -> bool:
    """True while a deploy holds ``run/deploy.lock`` (taken at most ``max_age_s`` ago).

    Every deploy path takes this lock: ``ops/deploy/deploy.sh`` (auto, /deploy,
    /restore) and a hand-run ``yeoman deploy``. Both set the file's mtime when they
    take it, so a hung deploy stops counting after ``max_age_s``.
    """
    path = (run_dir or get_yeoman_home() / "run") / "deploy.lock"
    try:
        age = time.time() - path.stat().st_mtime
        with open(path, "rb") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return age < max_age_s
            fcntl.flock(handle, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def source_repo() -> Path:
    return Path(os.environ.get("YEOMAN_DEPLOY_REPO") or Path.home() / "Documents" / "yeoman")


def status_text(state_path: Path | None = None) -> str:
    """One short status message from the deploy state file."""
    path = state_path or get_yeoman_home() / "data" / "ops" / "deploy" / "state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "Deploy status: no automatic deploy has run yet."
    auto = "on" if state.get("auto", "on") != "off" else "off"
    lines = [
        f"Live: {state.get('live', '?')[:10]} ({state.get('live_kind', '?')}, {state.get('live_at', '?')})",
        f"Last good: {state.get('good', '?')[:10]}",
        "Restore points (newest first): "
        + (", ".join(sha[:10] for sha in state.get("goods") or []) or "none"),
        f"Auto-deploy: {auto}",
    ]
    if state.get("held"):
        lines.append(f"Held (failed, not redeployed): {state['held'][:10]}")
    return "Deploy status\n" + "\n".join(lines)


def start_deploy_unit(mode: str, *, repo: Path | None = None) -> tuple[bool, str]:
    """Start ``deploy.sh <mode>`` as a transient user unit. Returns (ok, detail)."""
    if mode not in STARTED_REPLIES:
        return False, f"unknown mode {mode!r}"
    script = (repo or source_repo()) / "ops" / "deploy" / "deploy.sh"
    if not script.is_file():
        return False, f"deploy script missing: {script}"
    unit = f"yeoman-deploy-{mode}-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    try:
        proc = subprocess.run(
            [
                "systemd-run", "--user", "--collect", f"--unit={unit}",
                "--property=TimeoutStartSec=1h", str(script), mode,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"systemd-run failed: {exc}"
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "systemd-run failed").strip()[:300]
    return True, unit


def _load_state(state_path: Path | None = None) -> dict[str, Any]:
    path = state_path or get_yeoman_home() / "data" / "ops" / "deploy" / "state.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def confirm_text(mode: str, state_path: Path | None = None) -> str:
    """What a confirmed command would do, and the command that confirms it."""
    state = _load_state(state_path)
    if mode == "confirm_now":
        return "Deploy origin/main now, skipping the CI wait and any hold?\nTap /deploy_yes to confirm."
    goods = list(state.get("goods") or [])
    live = state.get("live", "")
    # Same choice as deploy.sh: the good version after the live one, or the newest.
    if live in goods:
        index = goods.index(live) + 1
        target = goods[index] if index < len(goods) else ""
    else:
        target = goods[0] if goods else ""
    if not target:
        return "No earlier good version is recorded, so there is nothing to restore to."
    return (
        f"Go back from {live[:10] or '?'} to {target[:10]} (the last good version before it)?\n"
        "Tap /restore_yes to confirm."
    )


def handle_owner_command(mode: str) -> str:
    """Run one parsed command and return the immediate reply text."""
    if mode == "status":
        return status_text()
    if mode.startswith("confirm_"):
        return confirm_text(mode)
    ok, detail = start_deploy_unit(mode)
    if not ok:
        return f"⚠️ Could not start the {mode}: {detail}"
    return STARTED_REPLIES[mode]
