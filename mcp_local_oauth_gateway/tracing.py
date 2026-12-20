"""OpenTelemetry API tracing adapter with optional OTLP HTTP export.

Core uses ``opentelemetry-api`` (zero-overhead no-op when no SDK is configured),
matching the FastMCP and FastAPI pattern. Install ``mcp-local-oauth-gateway[otel]``
and set ``OTEL_EXPORTER_OTLP_ENDPOINT`` to export spans over OTLP HTTP.
"""

from __future__ import annotations

import os
from typing import Any

from opentelemetry import propagate, trace
from opentelemetry.trace import StatusCode

__all__ = [
    "active_trace_fields",
    "configure_otel_tracing",
    "extract_parent_context",
    "populate_span",
    "tracer",
]

tracer = trace.get_tracer("mcp_local_oauth_gateway")


def configure_otel_tracing(service_name: str = "mcp-local-oauth-gateway") -> bool:
    """Configure OTLP HTTP tracing when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set."""
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError as exc:
        raise RuntimeError(
            "OTEL_EXPORTER_OTLP_ENDPOINT is set, but OpenTelemetry SDK packages are missing. "
            "Install the optional extra: mcp-local-oauth-gateway[otel]"
        ) from exc
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    return True


def active_trace_fields() -> dict[str, str]:
    """Return ``trace_id`` and ``span_id`` hex strings when a valid span is active."""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return {}
    return {"trace_id": f"{ctx.trace_id:032x}", "span_id": f"{ctx.span_id:016x}"}


def extract_parent_context(headers: list[tuple[bytes, bytes]] | tuple[tuple[bytes, bytes], ...]) -> Any:
    """Extract incoming W3C trace context from ASGI raw header pairs."""
    header_map = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in headers}
    return propagate.extract(header_map)


def populate_span(span: Any, attrs: dict[str, Any]) -> None:
    """Attach safe HTTP/MCP semantic attributes (never secrets or tokens) to a span."""
    span.set_attribute("http.request.method", attrs["method"])
    span.set_attribute("url.path", attrs["route"])
    span.set_attribute("http.response.status_code", attrs["status_code"])
    span.set_attribute("gateway.request_id", attrs["request_id"])
    for key in ("rpc_method", "tool", "backend"):
        value = attrs.get(key)
        if value is not None:
            otel_key = "mcp.method" if key == "rpc_method" else f"mcp.{key}"
            span.set_attribute(otel_key, value)
    if attrs["status_code"] >= 500:
        span.set_status(StatusCode.ERROR)
