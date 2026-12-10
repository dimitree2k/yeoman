"""Typed core domain and orchestration primitives."""

from typing import TYPE_CHECKING

from yeoman_gateway.core.intents import (
    PersistSessionIntent,
    RecordMetricIntent,
    SendOutboundIntent,
    SendReactionIntent,
    SetTypingIntent,
)
from yeoman_gateway.core.models import (
    ArchivedMessage,
    InboundEvent,
    OutboundEvent,
    PolicyDecision,
)

if TYPE_CHECKING:
    from yeoman_gateway.core.orchestrator import Orchestrator as Orchestrator

__all__ = [
    "ArchivedMessage",
    "InboundEvent",
    "Orchestrator",
    "OutboundEvent",
    "PersistSessionIntent",
    "PolicyDecision",
    "RecordMetricIntent",
    "SendOutboundIntent",
    "SendReactionIntent",
    "SetTypingIntent",
]


def __getattr__(name: str) -> object:
    if name == "Orchestrator":
        from yeoman_gateway.core.orchestrator import Orchestrator

        return Orchestrator
    raise AttributeError(name)
