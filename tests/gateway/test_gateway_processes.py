from pathlib import Path
from types import SimpleNamespace

import pytest
from yeoman_gateway.adapters import policy_engine
from yeoman_gateway.app import gateway_processes
from yeoman_gateway.channels import whatsapp_runtime


def test_panic_worker_stops_gateway_and_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = SimpleNamespace(gateway=SimpleNamespace(port=18791))
    pid_file = tmp_path / "gateway.pid"
    pid_file.write_text("123")
    stopped = []

    def find_gateway_pids(port: int) -> list[int]:
        stopped.append(("gateway", port))
        return []

    def stop_bridge() -> None:
        assert not pid_file.exists()
        stopped.append(("bridge",))

    monkeypatch.setattr(policy_engine, "load_config", lambda: config)
    monkeypatch.setattr(gateway_processes, "_gateway_pid_path", lambda: pid_file)
    monkeypatch.setattr(gateway_processes, "_find_gateway_pids", find_gateway_pids)
    monkeypatch.setattr(
        whatsapp_runtime,
        "WhatsAppRuntimeManager",
        lambda *, config: SimpleNamespace(stop_bridge=stop_bridge),
    )

    policy_engine.EnginePolicyAdapter._panic_shutdown_worker(0)

    assert stopped == [("gateway", 18791), ("bridge",)]
