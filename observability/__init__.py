"""Optional OpenTelemetry observability for the orchestrator."""

from .setup import (
    configure_observability,
    instrument_fastapi_app,
    shutdown_observability,
)
from .tracing import span_attributes, trace_span, tracer

__all__ = [
    "configure_observability",
    "instrument_fastapi_app",
    "shutdown_observability",
    "span_attributes",
    "trace_span",
    "tracer",
]
