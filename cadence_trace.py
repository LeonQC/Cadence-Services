"""Optional metadata-only spans. Never serialize requests, exceptions or excerpts."""
from contextlib import contextmanager
from functools import lru_cache
import os


@lru_cache
def provider(service):
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    resource = Resource({"service.name": service, "openinference.project.name": "cadence"})
    result = TracerProvider(resource=resource)
    host = "host.docker.internal" if os.getenv("CADENCE_CONTAINER") == "1" else "127.0.0.1"
    exporter = OTLPSpanExporter(endpoint=f"http://{host}:6006/v1/traces", timeout=2,
                                 headers={"Authorization": "Bearer " + os.getenv("CADENCE_PHOENIX_KEY", "")})
    result.add_span_processor(BatchSpanProcessor(exporter, schedule_delay_millis=500))
    return result


@contextmanager
def span(name, kind="CHAIN", *, service="cadence-api", parent=None):
    if os.getenv("CADENCE_TRACE") != "1" or not os.getenv("CADENCE_PHOENIX_KEY"):
        yield None
        return
    try:
        from opentelemetry.trace import StatusCode
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
        context = TraceContextTextMapPropagator().extract({"traceparent": parent}) if parent else None
        tracer = provider(service).get_tracer("cadence")
    except ImportError:
        yield None
        return
    with tracer.start_as_current_span(name, context=context, record_exception=False,
                                      set_status_on_exception=False) as current:
        current.set_attribute("openinference.span.kind", kind)
        try:
            yield current
        except Exception:
            current.set_status(StatusCode.ERROR)
            raise


def trace_headers():
    try:
        from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
    except ImportError:
        return {}
    headers = {}
    TraceContextTextMapPropagator().inject(headers)
    return {k: v for k, v in headers.items() if k == "traceparent"}
