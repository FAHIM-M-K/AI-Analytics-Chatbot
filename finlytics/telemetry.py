"""Export console telemetry and optional OpenTelemetry metrics for Prometheus."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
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
HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
latency = meter.create_histogram(
    "finlytics.http.duration",
    unit="s",
    explicit_bucket_boundaries_advisory=HTTP_BUCKETS,
)
queue_wait = meter.create_histogram("finlytics.queue.wait", unit="s")
admission_lock_wait = meter.create_histogram("finlytics.admission.lock_wait", unit="s")
oldest = meter.create_gauge("finlytics.queue.oldest", unit="s")
worker_heartbeat = meter.create_gauge("finlytics.worker.heartbeat", unit="s")
pool_use = meter.create_gauge("finlytics.pool.utilization")
throttled = meter.create_counter("finlytics.model.throttled")
tokens = meter.create_histogram("finlytics.model.tokens")
run_usage = ContextVar("run_usage", default=None)
run_tokens = meter.create_histogram("finlytics.worker.tokens")
provider_duration = meter.create_histogram("finlytics.model.duration", unit="s")
completions = meter.create_counter("finlytics.worker.completions")
completion_duration = meter.create_histogram(
    "finlytics.worker.completion.duration",
    unit="s",
    explicit_bucket_boundaries_advisory=(*HTTP_BUCKETS, 60, 120, 210),
)
retries = meter.create_counter("finlytics.worker.retries")
cache_lookups = meter.create_counter("finlytics.cache.lookups")
sql_cancellations = meter.create_counter("finlytics.sql.cancellations")
submission_duration = meter.create_histogram(
    "finlytics.submission.duration",
    unit="s",
    explicit_bucket_boundaries_advisory=HTTP_BUCKETS,
)
propagator = TraceContextTextMapPropagator()


@contextmanager
def span(name, **options):
    # Exceptions can contain SQL parameters or question text.
    with tracer.start_as_current_span(
        name, record_exception=False, set_status_on_exception=False, **options
    ) as current:
        try:
            yield current
        except Exception:
            current.set_status(trace.StatusCode.ERROR)
            raise


@lru_cache
def configure():
    readers = []
    if os.getenv("FINLYTICS_TELEMETRY") == "1":
        provider = TracerProvider()
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        trace.set_tracer_provider(provider)
        readers.append(PeriodicExportingMetricReader(ConsoleMetricExporter()))
    if port := os.getenv("FINLYTICS_METRICS_PORT"):
        from opentelemetry.exporter.prometheus import PrometheusMetricReader
        from prometheus_client import start_http_server

        readers.append(PrometheusMetricReader())
        start_http_server(int(port), addr="0.0.0.0")
    if readers:
        metrics.set_meter_provider(MeterProvider(metric_readers=readers))


def carrier():
    headers = {}
    propagator.inject(headers)
    return headers.get("traceparent")
