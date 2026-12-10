"""CLI command registration and compatibility exports."""

from __future__ import annotations

from yeoman_gateway.app.gateway_processes import _stop_gateway_processes

# Import command modules for side-effect registration on the shared `app`.
from . import a2a_commands as _a2a_commands  # noqa: F401
from . import agent_commands as _agent_commands  # noqa: F401
from . import channel_commands as _channel_commands  # noqa: F401
from . import chat_commands as _chat_commands  # noqa: F401
from . import config_commands as _config_commands  # noqa: F401
from . import conversation_history_commands as _conversation_history_commands  # noqa: F401
from . import cron_commands as _cron_commands  # noqa: F401
from . import deploy_commands as _deploy_commands  # noqa: F401
from . import doctor_commands as _doctor_commands  # noqa: F401
from . import env_commands as _env_commands  # noqa: F401
from . import eval_commands as _eval_commands  # noqa: F401
from . import group_state_commands as _group_state_commands  # noqa: F401
from . import history_commands as _history_commands  # noqa: F401
from . import knowledge_commands as _knowledge_commands  # noqa: F401
from . import memory_commands as _memory_commands  # noqa: F401
from . import model_commands as _model_commands  # noqa: F401
from . import overseer_commands as _overseer_commands  # noqa: F401
from . import people_commands as _people_commands  # noqa: F401
from . import policy_commands as _policy_commands  # noqa: F401
from . import processing_commands as _processing_commands  # noqa: F401
from . import raw_commands as _raw_commands  # noqa: F401
from . import sentiment_commands as _sentiment_commands  # noqa: F401
from . import status_commands as _status_commands  # noqa: F401
from . import trends_commands as _trends_commands  # noqa: F401
from .core import app, console

__all__ = ["app", "console", "_stop_gateway_processes"]

if __name__ == "__main__":
    app()
