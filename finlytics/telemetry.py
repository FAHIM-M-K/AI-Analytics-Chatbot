"""Enable JSON console trace and metric export with FINLYTICS_TELEMETRY=1."""
import os
from functools import lru_cache
from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

tracer = trace.get_tracer("finlytics")
meter = metrics.get_meter("finlytics")
latency = meter.create_histogram("finlytics.http.duration", unit="s")
queue_wait = meter.create_histogram("finlytics.queue.wait", unit="s")
oldest = meter.create_gauge("finlytics.queue.oldest",unit="s")
pool_use = meter.create_gauge("finlytics.pool.utilization")
throttled = meter.create_counter("finlytics.model.throttled")
tokens = meter.create_histogram("finlytics.model.tokens")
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
