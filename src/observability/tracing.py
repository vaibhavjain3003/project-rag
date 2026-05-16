"""
OpenTelemetry tracing setup.

Initialises a TracerProvider and injects trace context into structlog records.

Exporters (controlled by environment):
  OTLP_ENDPOINT set → send spans to that gRPC endpoint (Jaeger / Grafana Tempo).
  Otherwise         → ConsoleSpanExporter (stdout, useful for dev debugging).

Auto-instrumentation:
  FastAPIInstrumentor patches all routes automatically.
  AsyncPGInstrumentor adds database spans.

Usage:
  from src.observability.tracing import setup_tracing
  setup_tracing(app)   # call once at startup

Accessing the tracer in application code:
  from opentelemetry import trace
  tracer = trace.get_tracer(__name__)
  with tracer.start_as_current_span("my_operation") as span:
      span.set_attribute("tenant_id", str(tenant_id))
      ...
"""

from __future__ import annotations

import os
import structlog

logger = structlog.get_logger()


def setup_tracing(app=None) -> None:
    """
    Configure OpenTelemetry tracing.

    Args:
        app: FastAPI application instance (for auto-instrumentation).
             Pass None to skip HTTP instrumentation (e.g. in workers).
    """
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        resource = Resource.create({
            "service.name":    "rag-platform",
            "service.version": "0.1.0",
            "deployment.env":  os.getenv("APP_ENV", "development"),
        })

        provider = TracerProvider(resource=resource)

        otlp_endpoint = os.getenv("OTLP_ENDPOINT")
        if otlp_endpoint:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
            exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
            logger.info("otel_exporter", type="otlp", endpoint=otlp_endpoint)
        else:
            from opentelemetry.sdk.trace.export import ConsoleSpanExporter
            exporter = ConsoleSpanExporter()
            logger.info("otel_exporter", type="console")

        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)

        # Auto-instrument FastAPI
        if app is not None:
            try:
                from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
                FastAPIInstrumentor.instrument_app(app)
                logger.info("otel_fastapi_instrumented")
            except ImportError:
                logger.warning("otel_fastapi_missing", hint="pip install opentelemetry-instrumentation-fastapi")

        # Inject trace/span IDs into every structlog record
        _patch_structlog()

        logger.info("otel_tracing_initialized")

    except ImportError as exc:
        logger.warning(
            "otel_not_installed",
            error=str(exc),
            hint="pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-grpc",
        )


def _patch_structlog() -> None:
    """
    Add a structlog processor that injects the current OTel trace/span IDs.
    This correlates logs with traces in Grafana / Kibana.
    """
    try:
        from opentelemetry import trace as otel_trace

        def add_trace_context(logger, method_name, event_dict):  # noqa: ARG001
            span = otel_trace.get_current_span()
            ctx  = span.get_span_context()
            if ctx.is_valid:
                event_dict["trace_id"] = format(ctx.trace_id, "032x")
                event_dict["span_id"]  = format(ctx.span_id, "016x")
            return event_dict

        # Prepend the processor to the existing structlog chain
        existing = structlog.get_config().get("processors", [])
        if add_trace_context not in existing:
            structlog.configure(processors=[add_trace_context] + existing)
    except ImportError:
        pass
