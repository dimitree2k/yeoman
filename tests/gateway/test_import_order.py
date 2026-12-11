import subprocess
import sys


def test_pipeline_access_imports_before_core() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import yeoman_gateway.pipeline.access\n"
            "from yeoman_gateway.core import Orchestrator\n"
            "from yeoman_gateway.core.orchestrator import Orchestrator as DirectOrchestrator\n"
            "assert Orchestrator is DirectOrchestrator",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
