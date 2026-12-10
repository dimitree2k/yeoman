"""Discover and stop gateway daemon processes."""

from __future__ import annotations

from pathlib import Path

from yeoman_shared.utils.process import command_for_pid, pid_alive, read_pid_file, signal_pid


def _gateway_pid_path() -> Path:
    from yeoman_shared.utils.helpers import get_run_path

    return get_run_path() / "gateway.pid"


def _pid_has_env(pid: int, key: str, value: str | None = None) -> bool:
    env_path = Path(f"/proc/{pid}/environ")
    try:
        raw = env_path.read_bytes()
    except OSError:
        return False

    marker = f"{key}={value}" if value is not None else f"{key}="
    for item in raw.split(b"\x00"):
        if not item:
            continue
        text = item.decode(errors="ignore")
        if value is None:
            if text.startswith(marker):
                return True
        elif text == marker:
            return True
    return False


def _gateway_cmd_port(cmd: str) -> int | None:
    import shlex

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()

    if "gateway" not in tokens:
        return None

    resolved = 18790
    for i, tok in enumerate(tokens):
        if tok == "--port" and i + 1 < len(tokens):
            try:
                resolved = int(tokens[i + 1])
            except ValueError:
                return None
        elif tok == "-p" and i + 1 < len(tokens):
            try:
                resolved = int(tokens[i + 1])
            except ValueError:
                return None
    return resolved


def _is_yeoman_gateway_command(cmd: str) -> bool:
    import shlex

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()

    if "gateway" not in tokens:
        return False

    if "-m" in tokens:
        i = tokens.index("-m")
        if i + 1 < len(tokens) and tokens[i + 1] in ("yeoman.cli.commands", "yeoman_gateway.cli.commands"):
            return True

    exe = tokens[0] if tokens else ""
    if exe == "yeoman" or exe.endswith("/yeoman"):
        return True

    if "python" in exe and len(tokens) > 1:
        script = tokens[1]
        if script == "yeoman" or script.endswith("/yeoman"):
            return True

    return False


def _is_gateway_process_on_port(pid: int, port: int) -> bool:
    import os

    if pid == os.getpid():
        return False

    cmd = command_for_pid(pid)
    if not cmd:
        return False

    if _pid_has_env(pid, "Yeoman_GATEWAY_DAEMON", "1"):
        return _gateway_cmd_port(cmd) == port

    if not _is_yeoman_gateway_command(cmd):
        return False

    return _gateway_cmd_port(cmd) == port


def _find_gateway_pids(port: int) -> list[int]:
    import subprocess

    pids: set[int] = set()

    stored = read_pid_file(_gateway_pid_path())
    if stored is not None and pid_alive(stored) and _is_gateway_process_on_port(stored, port):
        pids.add(stored)

    result = subprocess.run(
        ["ps", "-eo", "pid=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return sorted(pids)

    for line in result.stdout.splitlines():
        text = line.strip()
        if not text:
            continue
        parts = text.split(maxsplit=1)
        if not parts:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid_alive(pid) and _is_gateway_process_on_port(pid, port):
            pids.add(pid)

    return sorted(pids)


# The graceful shutdown saves a ~140 MiB history index snapshot (about 14 s on the Pi);
# stay under systemd's 90 s stop timeout.
def _stop_gateway_processes(port: int, timeout_s: float = 60.0) -> int:
    import signal
    import time

    pids = _find_gateway_pids(port)
    if not pids:
        _gateway_pid_path().unlink(missing_ok=True)
        return 0

    for pid in pids:
        signal_pid(pid, signal.SIGTERM)

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        remaining = [pid for pid in pids if pid_alive(pid)]
        listeners = _find_gateway_pids(port)
        if not remaining and not listeners:
            break
        time.sleep(0.2)
    else:
        for pid in [pid for pid in pids if pid_alive(pid)]:
            signal_pid(pid, signal.SIGKILL)
        for pid in _find_gateway_pids(port):
            signal_pid(pid, signal.SIGKILL)

    _gateway_pid_path().unlink(missing_ok=True)
    return len(pids)
