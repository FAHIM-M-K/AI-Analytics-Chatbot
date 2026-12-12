"""Enable JSON console trace and metric export with FINLYTICS_TELEMETRY=1."""

from contextvars import ContextVar
import os
from functools import lru_cache
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    ConsoleMetricExporter,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

tracer = trace.get_tracer("finlytics")
meter = metrics.get_meter("finlytics")
# Subsecond buckets distinguish cache hits from database reads on a local API.
latency = meter.create_histogram(
    "finlytics.http.duration",
    unit="s",
    explicit_bucket_boundaries_advisory=(
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        0.5,
        1,
        2.5,
        5,
        10,
        30,
    ),
)
queue_wait = meter.create_histogram("finlytics.queue.wait", unit="s")
admission_lock_wait = meter.create_histogram("finlytics.admission.lock_wait", unit="s")
oldest = meter.create_gauge("finlytics.queue.oldest", unit="s")
pool_use = meter.create_gauge("finlytics.pool.utilization")
throttled = meter.create_counter("finlytics.model.throttled")
tokens = meter.create_histogram("finlytics.model.tokens")
run_usage = ContextVar("run_usage", default=None)
run_tokens = meter.create_histogram("finlytics.worker.tokens")
propagator = TraceContextTextMapPropagator()


@lru_cache
def configure():
    if os.getenv("FINLYTICS_TELEMETRY") == "1":
        provider = TracerProvider()
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        trace.set_tracer_provider(provider)
        reader = PeriodicExportingMetricReader(ConsoleMetricExporter())
        metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))


def carrier():
    headers = {}
    propagator.inject(headers)
    return headers.get("traceparent")
