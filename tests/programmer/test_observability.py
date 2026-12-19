"""TDD tests for the observability adapter (JSON logs, request IDs, /metrics, /healthz)."""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from local_mcp_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from local_mcp_gateway.observability import GatewayMetrics, JsonLogFormatter, ObservabilityRecorder
from tests.conftest import (
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_UNAUTHORIZED,
    PUBLIC_URL,
    StaticTokenAuthProvider,
    make_owner_token,
    make_upstream_mcp,
    open_client,
)


def _make_observed_app(tmp_path: Path, recorder: ObservabilityRecorder) -> Any:
    auth = StaticTokenAuthProvider(
        {
            "tok-owner": make_owner_token("tok-owner", login="octocat", sub="42"),
            "tok-other": make_owner_token("tok-other", login="other", sub="99"),
        }
    )
    config = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=["octocat"], state_path=tmp_path / "state.json")
    return create_gateway_app(
        config,
        GatewayRuntimeOptions(
            auth_provider=auth,
            client_factories={"blender": lambda: Client(make_upstream_mcp())},
            observability=recorder,
        ),
    )


def test_metrics_prometheus_text_format() -> None:
    """Given recorded counters, when rendering Prometheus text, then all metric lines are formatted."""
    metrics = GatewayMetrics()
    metrics.inc_request("/mcp", 200)
    metrics.inc_request("/mcp", 401)
    metrics.inc_tool_call("blender", "ping")
    metrics.inc_auth_failure("missing_token")
    metrics.inc_subprocess_restart("blender")
    metrics.add_compression_saved(500_000, 120_000)

    text = metrics.render_prometheus()
    assert 'gateway_http_requests_total{route="/mcp",status="200"} 1' in text
    assert 'gateway_http_requests_total{route="/mcp",status="401"} 1' in text
    assert 'gateway_tool_calls_total{backend="blender",tool="ping"} 1' in text
    assert 'gateway_auth_failures_total{reason="missing_token"} 1' in text
    assert 'gateway_subprocess_restarts_total{backend="blender"} 1' in text
    assert "gateway_compression_bytes_saved_total 380000" in text


def test_json_log_formatter_emits_structured_json_with_request_id() -> None:
    """Given an active request ID, when formatting a log record, then valid JSON includes request_id."""
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="local_mcp_gateway",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="mcp_request",
        args=(),
        exc_info=None,
    )
    record.fields = {"request_id": "req-123", "status": 200, "duration_ms": 4.2}
    parsed = json.loads(formatter.format(record))
    assert parsed["event"] == "mcp_request"
    assert parsed["request_id"] == "req-123"
    assert parsed["status"] == 200
    assert "ts" in parsed


def test_recorder_handles_lifecycle_dcr_and_compression_events(caplog: pytest.LogCaptureFixture) -> None:
    """Given subprocess, DCR, and compression events, when recorded, then structured logs and metrics update."""
    metrics = GatewayMetrics()
    recorder = ObservabilityRecorder(metrics=metrics)
    with caplog.at_level(logging.INFO, logger="local_mcp_gateway.observability"):
        recorder.record_subprocess_event("blender", "restart", {"attempt": 1, "backoff_seconds": 0.5})
        recorder.record_dcr_event("register", client_id="c1")
        recorder.record_dcr_event("evict", client_id="c0")
        recorder.record_compression(400_000, 100_000)

    prom = metrics.render_prometheus()
    assert 'gateway_subprocess_restarts_total{backend="blender"} 1' in prom
    assert "gateway_compression_bytes_saved_total 300000" in prom
    assert len(caplog.records) == 4


@pytest.mark.asyncio
async def test_unauthenticated_request_logs_401_and_sets_request_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Given no auth header, when calling /mcp, then 401 is logged and X-Request-ID is echoed."""
    app = _make_observed_app(tmp_path, ObservabilityRecorder())
    with caplog.at_level(logging.INFO, logger="local_mcp_gateway.observability"):
        async with open_client(app) as client:
            resp = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert resp.status_code == HTTP_UNAUTHORIZED
            assert resp.headers.get("X-Request-ID")

            body = (await client.get("/metrics")).text
            assert 'gateway_http_requests_total{route="/mcp",status="401"} 1' in body
            assert 'gateway_auth_failures_total{reason="unauthenticated"} 1' in body


@pytest.mark.asyncio
async def test_non_owner_request_logs_403_without_secrets(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Given a non-Owner token, when calling /mcp, then 403 is logged without leaking the bearer token."""
    app = _make_observed_app(tmp_path, ObservabilityRecorder())
    with caplog.at_level(logging.INFO, logger="local_mcp_gateway.observability"):
        async with open_client(app) as client:
            resp = await client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                headers={"Authorization": "Bearer tok-other"},
            )
            assert resp.status_code == HTTP_FORBIDDEN
            assert resp.headers.get("X-Request-ID")

            body = (await client.get("/metrics")).text
            assert 'gateway_http_requests_total{route="/mcp",status="403"} 1' in body
            assert 'gateway_auth_failures_total{reason="owner_mismatch"} 1' in body

            all_logs = " ".join(str(getattr(r, "fields", "")) + r.getMessage() for r in caplog.records)
            assert "tok-other" not in all_logs


@pytest.mark.asyncio
async def test_authorized_tool_call_sets_request_id_and_records_metrics_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Given an Owner token, when calling a tool via /mcp, then request ID, logs, and metrics record cleanly."""
    app = _make_observed_app(tmp_path, ObservabilityRecorder())
    with caplog.at_level(logging.INFO, logger="local_mcp_gateway.observability"):
        async with open_client(app) as client:
            resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "blender_ping", "arguments": {"message": "hi"}},
                },
                headers={"Authorization": "Bearer tok-owner", "Accept": "application/json, text/event-stream"},
            )
            assert resp.status_code == HTTP_OK
            assert resp.headers.get("X-Request-ID")

            body = (await client.get("/metrics")).text
            assert 'gateway_http_requests_total{route="/mcp",status="200"} 1' in body
            assert 'gateway_tool_calls_total{backend="blender",tool="blender_ping"} 1' in body

            all_logs = " ".join(str(getattr(r, "fields", "")) + r.getMessage() for r in caplog.records)
            assert "tok-owner" not in all_logs


@pytest.mark.asyncio
async def test_healthz_returns_200_when_backends_healthy(tmp_path: Path) -> None:
    """Given healthy upstream probe, when GET /healthz is called, then it returns 200 ok."""
    upstream = make_upstream_mcp()
    config = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=["octocat"], state_path=tmp_path / "state.json")
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(client_factories={"blender": lambda: Client(upstream)}, readiness_timeout_seconds=1.0),
    )

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_OK
    assert resp.json()["backends"]["blender"]["status"] == "ok"


@pytest.mark.asyncio
async def test_healthz_returns_503_when_backend_probe_times_out(tmp_path: Path) -> None:
    """Given a slow upstream probe, when GET /healthz times out, then it returns 503 error."""
    upstream = make_upstream_mcp()
    config = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=["octocat"], state_path=tmp_path / "state.json")

    async def failing_probe() -> None:
        await asyncio.sleep(5)

    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(
            client_factories={"blender": lambda: Client(upstream)},
            readiness_probes={"blender": failing_probe},
            readiness_timeout_seconds=0.05,
        ),
    )

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_SERVICE_UNAVAILABLE
    assert resp.json()["backends"]["blender"]["status"] == "error"


@pytest.mark.parametrize(
    "body,expected",
    [
        (b"", (None, None, None)),
        (b"{bad-json", (None, None, None)),
        (b"[]", (None, None, None)),
        (json.dumps({"method": 123}).encode(), (None, None, None)),
        (json.dumps({"method": "tools/list"}).encode(), ("tools/list", None, None)),
        (json.dumps({"method": "tools/call", "params": {"name": 42}}).encode(), ("tools/call", None, None)),
        (
            json.dumps({"method": "tools/call", "params": {"name": "other_tool"}}).encode(),
            ("tools/call", "other_tool", None),
        ),
    ],
)
def test_infer_backend_and_tool_edge_cases(body: bytes, expected: tuple[str | None, str | None, str | None]) -> None:
    """Given malformed or unmatched JSON-RPC payloads, then backend inference returns safe defaults."""
    from local_mcp_gateway.observability import _infer_backend_and_tool

    assert _infer_backend_and_tool(body, ("blender",)) == expected


def test_configure_json_logging_is_idempotent() -> None:
    """Given logging is configured twice, when recording a spawn event, then no error occurs."""
    from local_mcp_gateway.observability import configure_json_logging

    configure_json_logging()
    configure_json_logging()
    ObservabilityRecorder().record_subprocess_event("srv", "spawn", {"pid": 1})


@pytest.mark.asyncio
async def test_observability_middleware_passes_through_non_http_scope() -> None:
    """Given a lifespan scope, when middleware runs, then it delegates directly to the inner app."""
    from typing import Any

    from local_mcp_gateway.observability import RequestObservabilityMiddleware

    seen: list[str] = []

    async def _inner(scope: dict[str, Any], _r: Any, _s: Any) -> None:
        seen.append(scope["type"])

    await RequestObservabilityMiddleware(_inner, recorder=ObservabilityRecorder())({"type": "lifespan"}, None, None)  # type: ignore[arg-type]

    assert seen == ["lifespan"]


@pytest.mark.asyncio
async def test_healthz_returns_200_with_no_probes() -> None:
    """Given an empty probe map, when build_healthz_response runs, then 200 ok is returned."""
    from local_mcp_gateway.observability import build_healthz_response

    resp = await build_healthz_response({})

    assert resp.status_code == HTTP_OK


@pytest.mark.parametrize(
    "headers,expected_len",
    [
        ([(b"accept", b"application/json")], 32),
        ([(b"x-request-id", b"req-1")], 5),
    ],
)
def test_extract_request_id_propagates_or_generates(headers: list[tuple[bytes, bytes]], expected_len: int) -> None:
    """Given headers with or without X-Request-ID, when extracting ID, then length matches expected."""
    from local_mcp_gateway.observability import _extract_request_id

    assert len(_extract_request_id({"headers": headers})) == expected_len


@pytest.mark.asyncio
async def test_read_request_body_stops_on_disconnect() -> None:
    """Given an http.disconnect message, when reading request body, then empty bytes return."""
    from typing import Any

    from local_mcp_gateway.observability import _read_request_body

    async def _disconnect() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    assert await _read_request_body(_disconnect) == b""
