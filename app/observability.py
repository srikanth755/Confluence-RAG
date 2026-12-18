import functools
import inspect
from typing import Callable

from opentelemetry import trace as otel_trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Status, StatusCode

from app.config import settings

_tracer = None


def _get_tracer():
    """Lazily set up the OTLP tracer provider once and return the tracer."""
    global _tracer
    if _tracer is None:
        cfg = settings()
        endpoint = cfg.otel_exporter_otlp_endpoint.rstrip('/')
        # The exporter uses an explicit endpoint as-is, so add the traces path if it is missing.
        if not endpoint.endswith('/v1/traces'):
            endpoint += '/v1/traces'
        provider = TracerProvider(
            resource=Resource.create({"service.name": cfg.otel_service_name})
        )
        provider.add_span_processor(
            BatchSpanProcessor(
                OTLPSpanExporter(endpoint=endpoint)
            )
        )
        otel_trace.set_tracer_provider(provider)
        _tracer = otel_trace.get_tracer(cfg.otel_service_name)
    return _tracer


def trace(name: str) -> Callable:
    """Decorator that wraps a sync or async function in an OpenTelemetry span.

    Usage:
        @trace("embed")
        def embed(...): ...
    """

    def decorator(fn: Callable) -> Callable:
        def _record_error(span, exc: Exception):
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, str(exc)))

        if inspect.iscoroutinefunction(fn):

            @functools.wraps(fn)
            async def async_wrapper(*args, **kwargs):
                with _get_tracer().start_as_current_span(name) as span:
                    try:
                        return await fn(*args, **kwargs)
                    except Exception as exc:
                        _record_error(span, exc)
                        raise

            return async_wrapper

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            with _get_tracer().start_as_current_span(name) as span:
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:
                    _record_error(span, exc)
                    raise

        return wrapper

    return decorator
