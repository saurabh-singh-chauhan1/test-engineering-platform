"""Observability: OpenTelemetry traces, Prometheus metrics and JSON logs.

Tracing is off unless configured, and costs nothing then (the OpenTelemetry API without an SDK is a no-op):
- `TESTENG_OTEL=console`               print spans (debugging)
- `OTEL_EXPORTER_OTLP_ENDPOINT=...`    OTLP/HTTP to Jaeger, Tempo, Honeycomb... or Langfuse, which ingests OTLP:
    OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
    OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <base64 of public_key:secret_key>
  LLM spans carry the OpenTelemetry GenAI attributes (gen_ai.system, gen_ai.request.model, gen_ai.operation.name),
  so Langfuse shows them as generations with latency per agent task.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager

from opentelemetry import trace
from prometheus_client import Counter, Histogram

_configured = False

# Process-local metrics (each worker serves its own on TESTENG_METRICS_PORT; the API derives fleet-wide gauges
# from the database at scrape time, see api /metrics).
LLM_CALLS = Counter("testeng_llm_calls_total", "LLM calls", ["provider", "task", "source"])
SANDBOX_SECONDS = Histogram("testeng_sandbox_seconds", "Sandbox command duration", ["sandbox", "kind"],
                            buckets=(0.5, 1, 2, 5, 10, 30, 60, 300, 1800))
JOBS = Counter("testeng_jobs_total", "Background jobs by outcome", ["job", "outcome"])
GATE_REJECTIONS = Counter("testeng_gate_rejections_total", "Generated tests rejected, by reason", ["reason"])


def setup_tracing(service: str = "testeng") -> None:
    global _configured
    if _configured:
        return
    _configured = True
    mode = os.getenv("TESTENG_OTEL", "").lower()
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if not mode and not endpoint:
        return
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter, SimpleSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    if endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    if mode == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)


tracer = trace.get_tracer("testeng")


@contextmanager
def span(name: str, **attributes) -> Iterator[trace.Span]:
    with tracer.start_as_current_span(name) as s:
        for k, v in attributes.items():
            if v is not None:
                s.set_attribute(k, v if isinstance(v, str | bool | int | float) else str(v))
        yield s


@contextmanager
def timed(histogram: Histogram, **labels) -> Iterator[None]:
    start = time.monotonic()
    try:
        yield
    finally:
        histogram.labels(**labels).observe(time.monotonic() - start)


class JsonFormatter(logging.Formatter):
    """One JSON object per line (for log shippers), with the trace id when a span is active."""

    def format(self, record: logging.LogRecord) -> str:
        out = {"ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"), "level": record.levelname, "logger": record.name,
               "msg": record.getMessage()}
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            out["trace_id"] = format(ctx.trace_id, "032x")
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out)


def setup_logging(json_logs: bool | None = None, level: int = logging.INFO) -> None:
    json_logs = os.getenv("TESTENG_LOG_JSON", "0") == "1" if json_logs is None else json_logs
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter() if json_logs else logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
