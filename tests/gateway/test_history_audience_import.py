import subprocess
import sys


def test_history_queries_import_without_loading_knowledge_api() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from yeoman_gateway.history.queries import EvidenceAudience as HistoryAudience\n"
            "assert 'yeoman_gateway.knowledge.api' not in sys.modules\n"
            "from yeoman_gateway.knowledge.authority import EvidenceAudience\n"
            "assert EvidenceAudience is HistoryAudience",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
