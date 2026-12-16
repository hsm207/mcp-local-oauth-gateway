"""Observability adapter: structured JSON logging, request IDs, Prometheus metrics, and /healthz.

Clean Architecture: this module is an edge adapter. core.py and supervisor.py
remain standard-library-only and never import this module.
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
from datetime import datetime, timezone
from typing import Any

from starlette.responses import JSONResponse, PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("local_mcp_gateway.observability")

current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line structured JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        req_id = current_request_id.get()
        if req_id is not None:
            payload.setdefault("request_id", req_id)
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def configure_json_logging(level: int = logging.INFO) -> None:
    """Attach a JsonLogFormatter stream handler to the gateway logger hierarchy."""
    root = logging.getLogger("local_mcp_gateway")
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

    def add_compression_saved(self, bytes_before: int, bytes_after: int) -> int:
        saved = max(0, bytes_before - bytes_after)
        with self._lock:
            self._compression_bytes_saved += saved
        return saved

    def render_prometheus(self) -> str:
        lines: list[str] = [
            "# HELP gateway_http_requests_total Total HTTP requests by route and status code.",
            "# TYPE gateway_http_requests_total counter",
        ]
        with self._lock:
            for (route, status), count in sorted(self._requests.items()):
                lines.append(
                    f'gateway_http_requests_total{{route="{_escape_label(route)}",status="{_escape_label(status)}"}} {count}'
                )

            lines.extend(
                [
                    "# HELP gateway_tool_calls_total Total MCP tool calls by backend and tool name.",
                    "# TYPE gateway_tool_calls_total counter",
                ]
            )
            for (backend, tool), count in sorted(self._tool_calls.items()):
                lines.append(
                    f'gateway_tool_calls_total{{backend="{_escape_label(backend)}",tool="{_escape_label(tool)}"}} {count}'
                )

            lines.extend(
                [
                    "# HELP gateway_auth_failures_total Total authentication/authorization failures by reason.",
                    "# TYPE gateway_auth_failures_total counter",
                ]
            )
            for reason, count in sorted(self._auth_failures.items()):
                lines.append(f'gateway_auth_failures_total{{reason="{_escape_label(reason)}"}} {count}')

            lines.extend(
                [
                    "# HELP gateway_subprocess_restarts_total Total upstream subprocess restarts by backend.",
                    "# TYPE gateway_subprocess_restarts_total counter",
                ]
            )
            for backend, count in sorted(self._subprocess_restarts.items()):
                lines.append(f'gateway_subprocess_restarts_total{{backend="{_escape_label(backend)}"}} {count}')

            lines.extend(
                [
                    "# HELP gateway_compression_bytes_saved_total Total bytes saved by image compression.",
                    "# TYPE gateway_compression_bytes_saved_total counter",
                    f"gateway_compression_bytes_saved_total {self._compression_bytes_saved}",
                ]
            )
        return "\n".join(lines) + "\n"


class ObservabilityRecorder:
    """Emits structured JSON log events and updates GatewayMetrics counters."""

    def __init__(self, metrics: GatewayMetrics | None = None) -> None:
        self.metrics = metrics if metrics is not None else GatewayMetrics()

    def _log(self, level: int, event: str, **fields: Any) -> None:
        req_id = current_request_id.get()
        if req_id is not None:
            fields.setdefault("request_id", req_id)
        logger.log(level, event, extra={"fields": fields})

    def record_mcp_request(
        self,
        *,
        route: str,
        method: str | None,
        tool: str | None,
        backend: str | None,
        status: int,
        duration_ms: float,
    ) -> None:
        self.metrics.inc_request(route, status)
        if tool:
            self.metrics.inc_tool_call(backend or "unknown", tool)
        self._log(
            logging.INFO,
            "mcp_request",
            route=route,
            method=method,
            tool=tool,
            backend=backend,
            status=status,
            duration_ms=round(duration_ms, 2),
        )

    def record_auth_failure(self, status: int, reason: str) -> None:
        self.metrics.inc_auth_failure(reason)
        self._log(logging.WARNING, "auth_decision", status=status, reason=reason)

    def record_subprocess_event(self, backend: str, event: str, details: dict[str, Any] | None = None) -> None:
        if event == "restart":
            self.metrics.inc_subprocess_restart(backend)
        self._log(logging.INFO, f"subprocess_{event}", backend=backend, **(details or {}))

    def record_dcr_event(self, event: str, *, client_id: str) -> None:
        self._log(logging.INFO, f"dcr_{event}", client_id=client_id)

    def record_compression(self, bytes_before: int, bytes_after: int) -> None:
        saved = self.metrics.add_compression_saved(bytes_before, bytes_after)
        self._log(
            logging.INFO,
            "media_compressed",
            bytes_before=bytes_before,
            bytes_after=bytes_after,
            bytes_saved=saved,
        )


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
    tool: str | None = None
    backend: str | None = None
    if rpc_method == "tools/call" and isinstance(params, dict):
        raw_name = params.get("name")
        if isinstance(raw_name, str):
            tool = raw_name
            for name in backend_names:
                if tool.startswith(f"{name}_"):
                    backend = name
                    break
    return rpc_method, tool, backend


def _extract_request_id(scope: Scope) -> str:
    for raw_k, raw_v in scope.get("headers", ()):
        if raw_k.lower() == b"x-request-id" and raw_v:
            return raw_v.decode("latin-1").strip()
    return uuid.uuid4().hex


class RequestObservabilityMiddleware:
    """ASGI middleware adding X-Request-ID, structured /mcp logs, and request metrics."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        recorder: ObservabilityRecorder,
        backend_names: tuple[str, ...] = (),
        observed_paths: tuple[str, ...] = ("/mcp",),
    ) -> None:
        self.app = app
        self.recorder = recorder
        self.backend_names = backend_names
        self.observed_paths = observed_paths

    def _is_observed(self, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in self.observed_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        request_id = _extract_request_id(scope)
        token = current_request_id.set(request_id)
        start = time.perf_counter()
        status_code = 500

        rpc_method: str | None = None
        tool: str | None = None
        backend: str | None = None
        replay_receive = receive

        try:
            if self._is_observed(path) and scope.get("method") == "POST":
                chunks: list[bytes] = []
                while True:
                    message = await receive()
                    if message["type"] != "http.request":
                        break
                    chunks.append(message.get("body", b""))
                    if not message.get("more_body", False):
                        break
                body = b"".join(chunks)
                rpc_method, tool, backend = _infer_backend_and_tool(body, self.backend_names)
                sent = False

                async def _replay() -> Message:
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return await receive()

                replay_receive = _replay

            async def _send_wrapper(message: Message) -> None:
                nonlocal status_code
                if message["type"] == "http.response.start":
                    status_code = int(message["status"])
                    headers = list(message.get("headers", ()))
                    headers.append((b"x-request-id", request_id.encode("latin-1")))
                    message = {**message, "headers": headers}
                await send(message)

            await self.app(scope, replay_receive, _send_wrapper)
        finally:
            if self._is_observed(path):
                duration_ms = (time.perf_counter() - start) * 1000.0
                self.recorder.record_mcp_request(
                    route=path,
                    method=rpc_method,
                    tool=tool,
                    backend=backend,
                    status=status_code,
                    duration_ms=duration_ms,
                )
            current_request_id.reset(token)


def build_metrics_response(metrics: GatewayMetrics) -> PlainTextResponse:
    return PlainTextResponse(
        metrics.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


async def build_healthz_response(
    probes: dict[str, Callable[[], Awaitable[Any]]],
    *,
    timeout_seconds: float = 2.0,
) -> JSONResponse:
    """Run backend readiness probes concurrently with a short timeout."""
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
        except Exception as exc:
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
