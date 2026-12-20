"""Programmer tests for OpenTelemetry API tracing and optional OTLP setup."""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from types import ModuleType
from typing import Any

import pytest
from opentelemetry.trace import SpanContext, StatusCode, TraceFlags

from mcp_local_oauth_gateway import observability, tracing
from mcp_local_oauth_gateway.observability import (
    JsonLogFormatter,
    ObservabilityRecorder,
    ObservedRouteOptions,
    RequestObservabilityMiddleware,
    configure_otel_tracing,
)

TRACE_ID = 0x1234567890ABCDEF1234567890ABCDEF
SPAN_ID = 0x1122334455667788
HTTP_OK = 200
HTTP_SERVER_ERROR = 500


def test_configure_otel_tracing_noop_without_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given no OTLP endpoint env var, When configuring OTel, Then it returns False."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    enabled = configure_otel_tracing()

    assert enabled is False


def test_configure_otel_tracing_raises_helpful_error_without_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given OTLP endpoint without [otel] extra, When configuring OTel, Then RuntimeError advises install."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")

    with pytest.raises(RuntimeError, match=r"mcp-local-oauth-gateway\[otel\]"):
        configure_otel_tracing()


def test_configure_otel_tracing_registers_provider_with_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given OTLP endpoint and SDK modules, When configuring OTel, Then TracerProvider is installed."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    captured = _install_fake_otel_sdk(monkeypatch)

    enabled = configure_otel_tracing("test-svc")

    assert enabled is True
    assert captured["service"] == {"service.name": "test-svc"}
    assert captured["provider"] is not None


def test_json_log_formatter_includes_active_trace_and_span_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a valid active span context, When formatting a log record, Then trace_id and span_id appear."""
    span = _FakeSpan(SpanContext(trace_id=TRACE_ID, span_id=SPAN_ID, is_remote=False, trace_flags=TraceFlags.SAMPLED))
    monkeypatch.setattr(tracing.trace, "get_current_span", lambda: span)
    record = logging.LogRecord("test", logging.INFO, __file__, 1, "mcp_request", (), None)

    parsed = json.loads(JsonLogFormatter().format(record))

    assert parsed["trace_id"] == f"{TRACE_ID:032x}"
    assert parsed["span_id"] == f"{SPAN_ID:016x}"


@pytest.mark.asyncio
async def test_middleware_records_mcp_tool_span_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a POST /mcp tools/call request, When handled, Then a span records safe MCP attributes."""
    app, fake_tracer = _observed_mcp_app(monkeypatch, status=HTTP_OK)
    body = json.dumps({"method": "tools/call", "params": {"name": "blender_echo"}}).encode("utf-8")

    await app(_http_scope("/mcp", "POST"), _body_receive(body), _noop_send)

    span = fake_tracer.spans[0]
    assert span.name == "mcp.tools.call"
    assert span.attrs["mcp.tool"] == "blender_echo"
    assert span.attrs["mcp.backend"] == "blender"


@pytest.mark.asyncio
async def test_middleware_marks_span_error_on_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a 500 response on /mcp, When handled, Then the span status is set to ERROR."""
    app, fake_tracer = _observed_mcp_app(monkeypatch, status=HTTP_SERVER_ERROR)

    await app(_http_scope("/mcp", "GET"), _body_receive(b""), _noop_send)

    assert fake_tracer.spans[0].status is StatusCode.ERROR


class _FakeSpan:
    def __init__(self, ctx: SpanContext | None = None, name: str = "") -> None:
        self.name = name
        self.attrs: dict[str, Any] = {}
        self.status: StatusCode | None = None
        self._ctx = ctx

    def get_span_context(self) -> SpanContext:
        assert self._ctx is not None
        return self._ctx

    def set_attribute(self, key: str, value: Any) -> None:
        self.attrs[key] = value

    def set_status(self, status: StatusCode) -> None:
        self.status = status


class _FakeTracer:
    def __init__(self) -> None:
        self.spans: list[_FakeSpan] = []

    @contextmanager
    def start_as_current_span(self, name: str, context: Any = None, kind: Any = None) -> Any:
        span = _FakeSpan(name=name)
        self.spans.append(span)
        yield span


def _observed_mcp_app(
    monkeypatch: pytest.MonkeyPatch, *, status: int
) -> tuple[RequestObservabilityMiddleware, _FakeTracer]:
    fake_tracer = _FakeTracer()
    monkeypatch.setattr(observability, "tracer", fake_tracer)
    app = RequestObservabilityMiddleware(
        _asgi_response(status),
        recorder=ObservabilityRecorder(),
        options=ObservedRouteOptions(backend_names=("blender",), observed_paths=("/mcp",)),
    )
    return app, fake_tracer


def _http_scope(path: str, method: str) -> dict[str, Any]:
    return {"type": "http", "path": path, "method": method, "headers": []}


def _body_receive(body: bytes) -> Any:
    sent = False

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return _receive


def _asgi_response(status: int) -> Any:
    async def _app(_scope: Any, _receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return _app


def _install_fake_otel_sdk(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    exporter_mod = ModuleType("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    exporter_mod.OTLPSpanExporter = lambda: "exporter"  # type: ignore[attr-defined]
    resources_mod = ModuleType("opentelemetry.sdk.resources")
    resources_mod.Resource = type(  # type: ignore[attr-defined]
        "Resource", (), {"create": staticmethod(lambda attrs: captured.setdefault("service", attrs))}
    )
    trace_mod = ModuleType("opentelemetry.sdk.trace")
    trace_mod.TracerProvider = _FakeProvider  # type: ignore[attr-defined]
    export_mod = ModuleType("opentelemetry.sdk.trace.export")
    export_mod.BatchSpanProcessor = lambda exp: exp  # type: ignore[attr-defined]
    for name, mod in {
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": exporter_mod,
        "opentelemetry.sdk.resources": resources_mod,
        "opentelemetry.sdk.trace": trace_mod,
        "opentelemetry.sdk.trace.export": export_mod,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(tracing.trace, "set_tracer_provider", lambda p: captured.setdefault("provider", p))
    return captured


class _FakeProvider:
    def __init__(self, resource: Any = None) -> None:
        self.processors: list[Any] = []

    def add_span_processor(self, processor: Any) -> None:
        self.processors.append(processor)


async def _noop_send(_message: Any) -> None:
    return None
