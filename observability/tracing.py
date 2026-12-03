"""Small tracing helpers used at orchestrator boundaries."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace

tracer = trace.get_tracer("orchestrator")


def span_attributes(**values) -> dict:
    return {key: value for key, value in values.items() if value is not None}


@contextmanager
def trace_span(name: str, **attributes) -> Iterator:
    with tracer.start_as_current_span(name, attributes=span_attributes(**attributes)) as span:
        yield span
