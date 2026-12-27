"""Observability adapter: structured JSON logging, request IDs, Prometheus metrics, and /healthz.

Clean Architecture: this module is an edge adapter. ``core.py`` and
``supervisor.py`` remain standard-library-only and never import this module.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import threading
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from opentelemetry.trace import SpanKind
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mcp_local_oauth_gateway.defaults import DEFAULT_READINESS_TIMEOUT_SECONDS
from mcp_local_oauth_gateway.tracing import (
    active_trace_fields,
    configure_otel_tracing,
    extract_parent_context,
    populate_span,
    tracer,
)

__all__ = [
    "GatewayMetrics",
    "JsonLogFormatter",
    "McpRequestEvent",
    "ObservabilityRecorder",
    "ObservedRouteOptions",
    "RequestObservabilityMiddleware",
    "build_healthz_response",
    "build_metrics_response",
    "configure_json_logging",
    "configure_otel_tracing",
    "current_request_id",
]


@dataclass(frozen=True, slots=True)
class ObservedRouteOptions:
    """Optional route-matching configuration for ``RequestObservabilityMiddleware``."""

    backend_names: tuple[str, ...] = ()
    observed_paths: tuple[str, ...] = ("/mcp",)


@dataclass(frozen=True, slots=True)
class McpRequestEvent:
    """Immutable telemetry record for a single observed HTTP/MCP request."""

    route: str
    method: str | None
    tool: str | None
    backend: str | None
    status: int
    duration_ms: float


logger = logging.getLogger("mcp_local_oauth_gateway.observability")

current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        req_id = current_request_id.get()
        if req_id is not None:
            payload.setdefault("request_id", req_id)
        payload.update(active_trace_fields())
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Attach a JsonLogFormatter stream handler to the gateway logger hierarchy."""
    root = logging.getLogger("mcp_local_oauth_gateway")
    root.setLevel(level)
    if not any(isinstance(h.formatter, JsonLogFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        root.addHandler(handler)


class GatewayMetrics:
    """Thread-safe in-process counters rendered in Prometheus text exposition format."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: Counter[tuple[str, str]] = Counter()
        self._tool_calls: Counter[tuple[str, str]] = Counter()
        self._auth_failures: Counter[str] = Counter()
        self._subprocess_restarts: Counter[str] = Counter()
        self._artifact_events: Counter[tuple[str, str]] = Counter()
        self._compression_bytes_saved: int = 0

    def inc_request(self, route: str, status: int) -> None:
        with self._lock:
            self._requests[(route, str(status))] += 1

    def inc_tool_call(self, backend: str, tool: str) -> None:
        with self._lock:
            self._tool_calls[(backend, tool)] += 1

    def inc_auth_failure(self, reason: str) -> None:
        with self._lock:
            self._auth_failures[reason] += 1

    def inc_subprocess_restart(self, backend: str) -> None:
        with self._lock:
            self._subprocess_restarts[backend] += 1

    def inc_artifact_event(self, event: str, reason: str = "ok") -> None:
        with self._lock:
            self._artifact_events[(event, reason)] += 1

    def add_compression_saved(self, bytes_before: int, bytes_after: int) -> int:
        saved = max(0, bytes_before - bytes_after)
        with self._lock:
            self._compression_bytes_saved += saved
        return saved

    def render_prometheus(self) -> str:
        with self._lock:
            sections = [
                _render_counter_section(
                    "gateway_http_requests_total",
                    "Total HTTP requests by route and status code.",
                    [({"route": r, "status": s}, c) for (r, s), c in sorted(self._requests.items())],
                ),
                _render_counter_section(
                    "gateway_tool_calls_total",
                    "Total MCP tool calls by backend and tool name.",
                    [({"backend": b, "tool": t}, c) for (b, t), c in sorted(self._tool_calls.items())],
                ),
                _render_counter_section(
                    "gateway_auth_failures_total",
                    "Total authentication/authorization failures by reason.",
                    [({"reason": r}, c) for r, c in sorted(self._auth_failures.items())],
                ),
                _render_counter_section(
                    "gateway_subprocess_restarts_total",
                    "Total upstream subprocess restarts by backend.",
                    [({"backend": b}, c) for b, c in sorted(self._subprocess_restarts.items())],
                ),
                _render_counter_section(
                    "gateway_compression_bytes_saved_total",
                    "Total bytes saved by image compression.",
                    [({}, self._compression_bytes_saved)],
                ),
                _render_counter_section(
                    "gateway_artifact_events_total",
                    "Total ephemeral image artifact lifecycle events.",
                    [({"event": ev, "reason": r}, c) for (ev, r), c in sorted(self._artifact_events.items())],
                ),
            ]
        return "\n".join(line for section in sections for line in section) + "\n"


class ObservabilityRecorder:
    """Emits structured JSON log events and updates GatewayMetrics counters."""

    def __init__(self, metrics: GatewayMetrics | None = None) -> None:
        self.metrics = metrics if metrics is not None else GatewayMetrics()

    def record_mcp_request(self, event: McpRequestEvent) -> None:
        self.metrics.inc_request(event.route, event.status)
        if event.tool:
            self.metrics.inc_tool_call(event.backend or "unknown", event.tool)
        self._log(
            logging.INFO,
            "mcp_request",
            route=event.route,
            method=event.method,
            tool=event.tool,
            backend=event.backend,
            status=event.status,
            duration_ms=round(event.duration_ms, 2),
        )

    def record_auth_failure(self, status: int, reason: str) -> None:
        self.metrics.inc_auth_failure(reason)
        self._log(logging.WARNING, "auth_decision", status=status, reason=reason)

    def record_subprocess_event(self, backend: str, event: str, details: dict[str, Any] | None = None) -> None:
        if event == "restart":
            self.metrics.inc_subprocess_restart(backend)
        self._log(logging.INFO, f"subprocess_{event}", backend=backend, **(details or {}))

    def record_dcr_event(self, event: str, *, client_id: str, reason: str | None = None) -> None:
        level = logging.INFO if reason is None else logging.WARNING
        extra = {"reason": reason} if reason is not None else {}
        self._log(level, f"dcr_{event}", client_id=client_id, **extra)

    def record_compression(self, bytes_before: int, bytes_after: int) -> None:
        saved = self.metrics.add_compression_saved(bytes_before, bytes_after)
        self._log(
            logging.INFO,
            "media_compressed",
            bytes_before=bytes_before,
            bytes_after=bytes_after,
            bytes_saved=saved,
        )

    def record_artifact_event(
        self,
        event: str,
        *,
        reason: str = "ok",
        details: dict[str, Any] | None = None,
    ) -> None:
        self.metrics.inc_artifact_event(event, reason)
        level = logging.WARNING if event == "miss" else logging.INFO
        self._log(level, f"artifact_{event}", reason=reason, **(details or {}))

    def _log(self, level: int, event: str, **fields: Any) -> None:
        req_id = current_request_id.get()
        if req_id is not None:
            fields.setdefault("request_id", req_id)
        logger.log(level, event, extra={"fields": fields})


@dataclass(frozen=True, slots=True)
class _TraceRequest:
    scope: Scope
    receive: Receive
    send: Send
    request_id: str
    path: str
    rpc_method: str | None
    tool: str | None
    backend: str | None
    parent_ctx: Any


class RequestObservabilityMiddleware:
    """ASGI middleware adding X-Request-ID, structured /mcp logs, and request metrics."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        recorder: ObservabilityRecorder,
        options: ObservedRouteOptions | None = None,
    ) -> None:
        opts = options if options is not None else ObservedRouteOptions()
        self.app = app
        self.recorder = recorder
        self.backend_names = opts.backend_names
        self.observed_paths = opts.observed_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _extract_request_id(scope)
        token = current_request_id.set(request_id)
        try:
            await self._dispatch(scope, receive, _make_id_sender(send, request_id))
        finally:
            current_request_id.reset(token)

    async def _dispatch(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        observed = self._is_observed(path)
        start = time.perf_counter()
        status_box = [500]
        rpc_method = tool = backend = None
        replay_receive = receive
        if observed and scope.get("method") == "POST":
            body = await _read_request_body(receive)
            rpc_method, tool, backend = _infer_backend_and_tool(body, self.backend_names)
            replay_receive = _make_replay_receive(body, receive)

        async def _send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_box[0] = int(message["status"])
            await send(message)

        try:
            if observed:
                req = _TraceRequest(
                    scope=scope,
                    receive=replay_receive,
                    send=_send_wrapper,
                    request_id=current_request_id.get() or "",
                    path=path,
                    rpc_method=rpc_method,
                    tool=tool,
                    backend=backend,
                    parent_ctx=extract_parent_context(scope.get("headers", ())),
                )
                await self._call_traced(req, lambda: status_box[0])
            else:
                await self.app(scope, replay_receive, _send_wrapper)
        finally:
            if observed:
                duration_ms = (time.perf_counter() - start) * 1000.0
                self.recorder.record_mcp_request(
                    McpRequestEvent(path, rpc_method, tool, backend, status_box[0], duration_ms)
                )

    async def _call_traced(self, req: _TraceRequest, get_status: Callable[[], int]) -> None:
        span_name = "mcp.tools.call" if req.tool else "mcp.request"
        with tracer.start_as_current_span(span_name, context=req.parent_ctx, kind=SpanKind.SERVER) as span:
            await self.app(req.scope, req.receive, req.send)
            populate_span(
                span,
                {
                    "route": req.path,
                    "method": req.scope.get("method", ""),
                    "status_code": get_status(),
                    "rpc_method": req.rpc_method,
                    "tool": req.tool,
                    "backend": req.backend,
                    "request_id": req.request_id,
                },
            )

    def _is_observed(self, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in self.observed_paths)


def build_metrics_response(metrics: GatewayMetrics) -> PlainTextResponse:
    return PlainTextResponse(
        metrics.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


async def build_healthz_response(
    probes: dict[str, Callable[[], Awaitable[Any]]],
    *,
    timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS,
) -> JSONResponse:
    """Run backend readiness probes concurrently with a bounded timeout."""
    results: dict[str, dict[str, Any]] = {}
    all_ok = True

    async def _check(name: str, probe: Callable[[], Awaitable[Any]]) -> None:
        nonlocal all_ok
        started = time.perf_counter()
        try:
            await asyncio.wait_for(probe(), timeout=timeout_seconds)
            results[name] = {
                "status": "ok",
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }
        except Exception as exc:  # noqa: BLE001 — readiness probe must map any backend error to 503
            all_ok = False
            results[name] = {
                "status": "error",
                "error": type(exc).__name__,
                "duration_ms": round((time.perf_counter() - started) * 1000.0, 2),
            }

    if probes:
        await asyncio.gather(*(_check(n, p) for n, p in probes.items()))

    status_code = 200 if all_ok else 503
    return JSONResponse(
        {"status": "ok" if all_ok else "degraded", "backends": results},
        status_code=status_code,
    )


def _render_counter_section(name: str, help_text: str, samples: list[tuple[dict[str, str], int]]) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} counter"]
    for labels, count in samples:
        if labels:
            rendered = ",".join(f'{k}="{_escape_label(v)}"' for k, v in labels.items())
            lines.append(f"{name}{{{rendered}}} {count}")
        else:
            lines.append(f"{name} {count}")
    return lines


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _infer_backend_and_tool(body: bytes, backend_names: tuple[str, ...]) -> tuple[str | None, str | None, str | None]:
    """Extract (rpc_method, tool_name, backend_name) from a JSON-RPC request body."""
    if not body:
        return None, None, None
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None, None, None
    if not isinstance(payload, dict):
        return None, None, None
    rpc_method = payload.get("method")
    if not isinstance(rpc_method, str):
        return None, None, None
    params = payload.get("params")
    if rpc_method != "tools/call" or not isinstance(params, dict):
        return rpc_method, None, None
    raw_name = params.get("name")
    if not isinstance(raw_name, str):
        return rpc_method, None, None
    return rpc_method, raw_name, _match_backend(raw_name, backend_names)


def _match_backend(tool_name: str, backend_names: tuple[str, ...]) -> str | None:
    for name in backend_names:
        if tool_name.startswith(f"{name}_"):
            return name
    return None


def _make_id_sender(send: Send, request_id: str) -> Send:
    async def _send(message: Message) -> None:
        if message["type"] == "http.response.start":
            message = _inject_request_id_header(message, request_id)
        await send(message)

    return _send


def _extract_request_id(scope: Scope) -> str:
    for raw_k, raw_v in scope.get("headers", ()):
        if raw_k.lower() == b"x-request-id" and raw_v:
            return raw_v.decode("latin-1").strip()
    return uuid.uuid4().hex


async def _read_request_body(receive: Receive) -> bytes:
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] != "http.request":
            break
        chunks.append(message.get("body", b""))
        if not message.get("more_body", False):
            break
    return b"".join(chunks)


def _make_replay_receive(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def _replay() -> Message:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return _replay


def _inject_request_id_header(message: Message, request_id: str) -> Message:
    headers = list(message.get("headers", ()))
    headers.append((b"x-request-id", request_id.encode("latin-1")))
    return {**message, "headers": headers}
