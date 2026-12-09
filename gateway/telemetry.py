"""OpenTelemetry distributed tracing instrumentation for the KubeChain Gateway."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagate import inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter

from core.logging import get_logger

logger = get_logger("kubechain.gateway.telemetry")


def setup_tracing(
    service_name: str = "kubechain-gateway",
    otlp_endpoint: str = "http://localhost:4317",
    enabled: bool = False,
    custom_exporter: SpanExporter | None = None,
) -> TracerProvider | None:
    """Configure OpenTelemetry TracerProvider with W3C TraceContext propagation."""
    if not enabled and custom_exporter is None:
        return None

    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    if custom_exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(custom_exporter))
    else:
        exporter = OTLPSpanExporter(endpoint=otlp_endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))

    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()
    logger.info(
        "Initialized OpenTelemetry tracing",
        extra={"service_name": service_name, "otlp_endpoint": otlp_endpoint},
    )
    return provider


def instrument_fastapi_app(app: FastAPI, provider: TracerProvider | None) -> None:
    """Attach OpenTelemetry FastAPI middleware when tracing is active."""
    if provider is not None:
        FastAPIInstrumentor.instrument_app(app, tracer_provider=provider)


def get_tracer(name: str = "kubechain.gateway") -> trace.Tracer:
    """Return an OpenTelemetry tracer instance."""
    return trace.get_tracer(name)


def inject_trace_headers(headers: dict[str, str]) -> dict[str, str]:
    """Inject active W3C traceparent/tracestate headers into outbound HTTP headers."""
    out = dict(headers)
    inject(out)
    return out


def set_span_attributes(span: trace.Span, attributes: dict[str, Any]) -> None:
    """Safely attach bounded-cardinality attributes to an OpenTelemetry span."""
    for key, value in attributes.items():
        if value is not None:
            span.set_attribute(key, value)
