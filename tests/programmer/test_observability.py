"""TDD tests for the observability adapter (JSON logs, request IDs, /metrics, /healthz)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.observability import (
    GatewayMetrics,
    JsonLogFormatter,
    ObservabilityRecorder,
    ObservedRouteOptions,
    RequestObservabilityMiddleware,
    build_healthz_response,
    configure_json_logging,
)
from tests.conftest import (
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_UNAUTHORIZED,
    PUBLIC_URL,
    StaticTokenAuthProvider,
    make_owner_token,
    make_test_server_config,
    make_upstream_mcp,
    open_client,
)

UUID4_HEX_LENGTH = 32
CUSTOM_REQUEST_ID_LENGTH = 5


@dataclass(frozen=True)
class ProbeRequest:
    """HTTP JSON-RPC request bundle for observability middleware tests."""

    payload: dict[str, Any]
    headers: dict[str, str]


def test_metrics_prometheus_text_format() -> None:
    """Given recorded counters, when rendering Prometheus text, then all metric lines are formatted."""
    metrics = _populated_metrics()

    lines = set(metrics.render_prometheus().splitlines())

    assert {
        'gateway_http_requests_total{route="/mcp",status="200"} 1',
        'gateway_http_requests_total{route="/mcp",status="401"} 1',
        'gateway_tool_calls_total{backend="blender",tool="ping"} 1',
        'gateway_auth_failures_total{reason="missing_token"} 1',
        'gateway_subprocess_restarts_total{backend="blender"} 1',
        "gateway_compression_bytes_saved_total 380000",
    } <= lines


def test_json_log_formatter_emits_structured_json_with_request_id() -> None:
    """Given an active request ID, when formatting a log record, then valid JSON includes request_id."""
    record = logging.LogRecord("mcp_local_oauth_gateway", logging.INFO, __file__, 1, "mcp_request", (), None)
    record.fields = {"request_id": "req-123", "status": HTTP_OK, "duration_ms": 4.2}

    parsed = json.loads(JsonLogFormatter().format(record))

    assert parsed["event"] == "mcp_request"
    assert parsed["request_id"] == "req-123"
    assert parsed["status"] == HTTP_OK
    assert "ts" in parsed


def test_recorder_tracks_subprocess_lifecycle_events(caplog: pytest.LogCaptureFixture) -> None:
    """Given subprocess spawn and restart events, when recorded, then restarts metric and logs update."""
    metrics = GatewayMetrics()
    recorder = ObservabilityRecorder(metrics=metrics)

    with caplog.at_level(logging.INFO, logger="mcp_local_oauth_gateway.observability"):
        recorder.record_subprocess_event("blender", "spawn", {"pid": 1})
        recorder.record_subprocess_event("blender", "restart", {"attempt": 1, "backoff_seconds": 0.5})

    assert 'gateway_subprocess_restarts_total{backend="blender"} 1' in metrics.render_prometheus().splitlines()
    assert len(caplog.records) == 2


def test_recorder_logs_dcr_events(caplog: pytest.LogCaptureFixture) -> None:
    """Given DCR lifecycle events, when recorded, then each event is logged."""
    recorder = ObservabilityRecorder(metrics=GatewayMetrics())

    with caplog.at_level(logging.INFO, logger="mcp_local_oauth_gateway.observability"):
        recorder.record_dcr_event("register", client_id="c1")
        recorder.record_dcr_event("evict", client_id="c0")
        recorder.record_dcr_event("reject", client_id="c2", reason="invalid_redirect_uri")

    assert len(caplog.records) == 3


def test_recorder_tracks_compression_savings(caplog: pytest.LogCaptureFixture) -> None:
    """Given a compression event, when recorded, then saved bytes metric and log update."""
    original_bytes = 400_000
    compressed_bytes = 100_000
    expected_saved_bytes = original_bytes - compressed_bytes
    metrics = GatewayMetrics()
    recorder = ObservabilityRecorder(metrics=metrics)

    with caplog.at_level(logging.INFO, logger="mcp_local_oauth_gateway.observability"):
        recorder.record_compression(original_bytes, compressed_bytes)

    assert f"gateway_compression_bytes_saved_total {expected_saved_bytes}" in metrics.render_prometheus().splitlines()
    assert len(caplog.records) == 1


@pytest.mark.asyncio
async def test_unauthenticated_request_logs_401_and_sets_request_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Given no auth header, when calling /mcp, then 401 is logged and X-Request-ID is echoed."""
    req = ProbeRequest({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {})

    resp, body, _ = await _post_mcp_and_metrics(tmp_path, req, caplog)

    assert resp.status_code == HTTP_UNAUTHORIZED
    assert resp.headers.get("X-Request-ID")
    assert 'gateway_auth_failures_total{reason="unauthenticated"} 1' in body


@pytest.mark.asyncio
async def test_non_owner_request_logs_403_without_secrets(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Given a non-Owner token, when calling /mcp, then 403 is logged without leaking the bearer token."""
    req = ProbeRequest({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, {"Authorization": "Bearer tok-other"})

    resp, body, logs = await _post_mcp_and_metrics(tmp_path, req, caplog)

    assert resp.status_code == HTTP_FORBIDDEN
    assert resp.headers.get("X-Request-ID")
    assert 'gateway_auth_failures_total{reason="owner_mismatch"} 1' in body
    assert "tok-other" not in logs


@pytest.mark.asyncio
async def test_authorized_tool_call_sets_request_id_and_records_metrics_without_secrets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Given an Owner token, when calling a tool via /mcp, then request ID, logs, and metrics record cleanly."""
    payload = {
        "jsonrpc": "2.0",
        "id": 3,
        "method": "tools/call",
        "params": {"name": "blender_ping", "arguments": {"message": "hi"}},
    }
    req = ProbeRequest(payload, {"Authorization": "Bearer tok-owner", "Accept": "application/json, text/event-stream"})

    resp, body, logs = await _post_mcp_and_metrics(tmp_path, req, caplog)

    assert resp.status_code == HTTP_OK
    assert resp.headers.get("X-Request-ID")
    assert 'gateway_tool_calls_total{backend="blender",tool="blender_ping"} 1' in body
    assert "tok-owner" not in logs


@pytest.mark.asyncio
async def test_healthz_returns_200_when_backends_healthy(tmp_path: Path) -> None:
    """Given healthy upstream probe, when GET /healthz is called, then it returns 200 ok."""
    async with open_client(_make_healthz_app(tmp_path)) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_OK
    assert resp.json()["backends"]["blender"]["status"] == "ok"


@pytest.mark.asyncio
async def test_healthz_returns_503_when_backend_probe_times_out(tmp_path: Path) -> None:
    """Given a slow upstream probe, when GET /healthz times out, then it returns 503 error."""
    async with open_client(_make_healthz_app(tmp_path, probe=_slow_probe, timeout=0.05)) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_SERVICE_UNAVAILABLE
    assert resp.json()["backends"]["blender"]["status"] == "error"


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"{bad-json",
        b"[]",
        json.dumps({"method": 123}).encode(),
        json.dumps({"method": "tools/list"}).encode(),
        json.dumps({"method": "tools/call", "params": {"name": 42}}).encode(),
        json.dumps({"method": "tools/call", "params": {"name": "other_tool"}}).encode(),
    ],
)
@pytest.mark.asyncio
async def test_observability_middleware_handles_malformed_or_unmatched_bodies(body: bytes) -> None:
    """Given malformed or unmatched JSON-RPC payloads, when POST /mcp runs, then middleware completes cleanly."""
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}

    messages = await _invoke_obs_mw(scope, _single_body_receive(body), ObservedRouteOptions(backend_names=("blender",)))

    assert messages[0]["status"] == HTTP_OK


def test_configure_json_logging_is_idempotent() -> None:
    """Given logging is configured twice, when inspecting handlers, then only one JSON handler is attached."""
    configure_json_logging()
    configure_json_logging()

    handlers = [
        h for h in logging.getLogger("mcp_local_oauth_gateway").handlers if isinstance(h.formatter, JsonLogFormatter)
    ]

    assert len(handlers) == 1


@pytest.mark.asyncio
async def test_observability_middleware_passes_through_non_http_scope() -> None:
    """Given a lifespan scope, when middleware runs, then it delegates directly to the inner app."""
    seen: list[str] = []

    async def _inner(scope: dict[str, Any], _r: Any, _s: Any) -> None:
        seen.append(scope["type"])

    middleware = RequestObservabilityMiddleware(_inner, recorder=ObservabilityRecorder())
    await middleware({"type": "lifespan"}, None, None)  # type: ignore[arg-type]

    assert seen == ["lifespan"]


@pytest.mark.asyncio
async def test_healthz_returns_200_with_no_probes() -> None:
    """Given an empty probe map, when build_healthz_response runs, then 200 ok is returned."""
    assert (await build_healthz_response({})).status_code == HTTP_OK


@pytest.mark.parametrize(
    "headers,expected_len",
    [
        ([(b"accept", b"application/json")], UUID4_HEX_LENGTH),
        ([(b"x-request-id", b"req-1")], CUSTOM_REQUEST_ID_LENGTH),
    ],
)
@pytest.mark.asyncio
async def test_observability_middleware_propagates_or_generates_request_id(
    headers: list[tuple[bytes, bytes]], expected_len: int
) -> None:
    """Given headers with or without X-Request-ID, when calling /mcp, then response echoes expected ID length."""
    messages = await _invoke_obs_mw({"type": "http", "method": "GET", "path": "/mcp", "headers": headers}, None)

    assert len(dict(messages[0]["headers"])[b"x-request-id"].decode("latin-1")) == expected_len


@pytest.mark.asyncio
async def test_observability_middleware_handles_http_disconnect_body() -> None:
    """Given an http.disconnect message, when POST /mcp reads body, then middleware handles it cleanly."""

    async def _disconnect() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    messages = await _invoke_obs_mw({"type": "http", "method": "POST", "path": "/mcp", "headers": []}, _disconnect)

    assert messages[0]["status"] == HTTP_OK


def _populated_metrics() -> GatewayMetrics:
    metrics = GatewayMetrics()
    metrics.inc_request("/mcp", HTTP_OK)
    metrics.inc_request("/mcp", HTTP_UNAUTHORIZED)
    metrics.inc_tool_call("blender", "ping")
    metrics.inc_auth_failure("missing_token")
    metrics.inc_subprocess_restart("blender")
    metrics.add_compression_saved(500_000, 120_000)
    return metrics


def _make_observed_app(tmp_path: Path, recorder: ObservabilityRecorder) -> Any:
    auth = StaticTokenAuthProvider(
        {
            "tok-owner": make_owner_token("tok-owner", login="octocat", sub="42"),
            "tok-other": make_owner_token("tok-other", login="other", sub="99"),
        }
    )
    config = GatewayConfig(
        public_url=PUBLIC_URL,
        server=make_test_server_config(),
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    return create_gateway_app(
        config,
        GatewayRuntimeOptions(
            auth_provider=auth,
            client_factories={"blender": lambda: Client(make_upstream_mcp())},
            observability=recorder,
        ),
    )


def _make_healthz_app(tmp_path: Path, probe: Any = None, timeout: float = 1.0) -> Any:
    config = GatewayConfig(
        public_url=PUBLIC_URL,
        server=make_test_server_config(),
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    probes = {"blender": probe} if probe is not None else None
    return create_gateway_app(
        config,
        GatewayRuntimeOptions(
            client_factories={"blender": lambda: Client(make_upstream_mcp())},
            readiness_probes=probes,
            readiness_timeout_seconds=timeout,
        ),
    )


async def _slow_probe() -> None:
    await asyncio.sleep(5)


async def _post_mcp_and_metrics(
    tmp_path: Path, req: ProbeRequest, caplog: pytest.LogCaptureFixture
) -> tuple[Any, str, str]:
    app = _make_observed_app(tmp_path, ObservabilityRecorder())
    with caplog.at_level(logging.INFO, logger="mcp_local_oauth_gateway.observability"):
        async with open_client(app) as client:
            resp = await client.post("/mcp", json=req.payload, headers=req.headers)
            metrics = (await client.get("/metrics")).text
    logs = " ".join(str(getattr(r, "fields", "")) + r.getMessage() for r in caplog.records)
    return resp, metrics, logs


def _single_body_receive(body: bytes) -> Any:
    sent = False

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return _receive


async def _invoke_obs_mw(
    scope: dict[str, Any], receive: Any, options: ObservedRouteOptions | None = None
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    async def _inner(_s: dict[str, Any], _r: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": HTTP_OK, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    async def _send(msg: dict[str, Any]) -> None:
        messages.append(msg)

    await RequestObservabilityMiddleware(_inner, recorder=ObservabilityRecorder(), options=options)(
        scope,
        receive,
        _send,  # type: ignore[arg-type]
    )
    return messages
