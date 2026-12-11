"""Telemetry backends for yeoman observability.

Provides a telemetry protocol and an in-memory backend.
"""

from yeoman_shared.telemetry.base import TelemetryPort
from yeoman_shared.telemetry.inmemory import InMemoryTelemetry

__all__ = [
    "TelemetryPort",
    "InMemoryTelemetry",
]
