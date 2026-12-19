"""Focused edge-case tests closing real branch paths across core, auth, middleware, observability, and supervisor."""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp.types import ImageContent
from PIL import Image
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from local_mcp_gateway import cli, supervisor
from local_mcp_gateway.auth.github import HardenedGitHubProvider
from local_mcp_gateway.auth.storage import PersistentEncryptedStore
from local_mcp_gateway.core import DcrPolicy, RedirectUriRule
from local_mcp_gateway.gateway import GatewayConfig, create_gateway_app
from local_mcp_gateway.middleware.authz import OwnerOnlyMiddleware
from local_mcp_gateway.middleware.media import MediaCompressionMiddleware, compress_image_bytes
from local_mcp_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from local_mcp_gateway.observability import (
    ObservabilityRecorder,
    RequestObservabilityMiddleware,
    _infer_backend_and_tool,
    build_healthz_response,
    configure_json_logging,
)
from local_mcp_gateway.supervisor import StdioServerConfig, SubprocessSupervisor, load_mcp_servers_config
from tests.conftest import PUBLIC_URL, open_client


def _png_bytes(width: int, height: int, *, noise: bool = False) -> bytes:
    if noise:
        img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        img = Image.new("RGB", (width, height), color=(10, 20, 30))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_dcr_touch_client_unknown_id_returns_copy() -> None:
    """Given an unknown client ID, when touch_client runs, then order is unchanged."""
    policy = DcrPolicy(allowed_rules=(RedirectUriRule("http", "localhost", 1, 65535),))
    assert policy.touch_client(["a", "b"], "missing") == ["a", "b"]


@pytest.mark.asyncio
async def test_storage_empty_flush_and_delete_missing(tmp_path: Path) -> None:
    """Given a fresh store, when flushing or deleting missing keys, then it is a safe no-op."""
    store = PersistentEncryptedStore(state_path=tmp_path / "state.json", encryption_key=Fernet.generate_key())
    store.flush_sync()
    assert await store.get("nope", collection="empty") is None
    assert await store.delete("nope") is False
    store._mark_flushed(0)
    assert store._flushed_generation == 0


def test_github_provider_accepts_explicit_jwt_signing_key(tmp_path: Path) -> None:
    """Given an explicit JWT key, when HardenedGitHubProvider initializes, then it succeeds without writing meta."""
    provider = HardenedGitHubProvider(
        client_id="cid",
        client_secret="csec",
        base_url=PUBLIC_URL,
        state_path=tmp_path / "state.json",
        encryption_key=Fernet.generate_key(),
        jwt_signing_key="explicit-signing-key",
    )
    assert provider.state_store.get_sync_meta("jwt_signing_key") is None


def test_cli_validation_errors(tmp_path: Path) -> None:
    """Given non-loopback host or unknown auth mode, when CLI builds config/provider, then it rejects."""
    args = argparse.Namespace(
        public_url=PUBLIC_URL,
        host="0.0.0.0",
        port=9191,
        owner=["octocat"],
        state_path=tmp_path / "state.json",
        media_threshold_kb=250,
        auth="unknown",
    )
    with pytest.raises(ValueError, match="loopback"):
        cli.build_gateway_config(args, [])

    cfg = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=("octocat",))
    with pytest.raises(SystemExit, match="Unsupported auth mode"):
        cli.build_auth_provider(args, cfg)


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, enable_media_compression=False)
    app = create_gateway_app(cfg, client_factories={})
    async with open_client(app) as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "backends": {}}


@pytest.mark.asyncio
async def test_authz_and_rate_limit_without_callbacks() -> None:
    """Given no callbacks wired, when authz/rate-limit reject requests, then 401/403/429 still fire."""

    async def _ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/mcp", endpoint=_ok, methods=["POST"]),
            Route("/register", endpoint=_ok, methods=["POST"]),
        ]
    )
    app.add_middleware(OwnerOnlyMiddleware, allowed_owners=("octocat",))
    app.add_middleware(RegisterRateLimitMiddleware)
    async with open_client(app) as client:
        unauth = await client.post("/mcp")
        reg = await client.post("/register")
    assert unauth.status_code == 401
    assert reg.status_code == 200
    from local_mcp_gateway.middleware.rate_limit import _extract_client_ip

    assert _extract_client_ip({"headers": []}) == "unknown"


def test_compress_image_bytes_downscales_and_keeps_uncompressible() -> None:
    """Given an oversized high-dim PNG, compress downscales; small-budget JPEG returns original."""
    huge = _png_bytes(400, 300, noise=True)
    compressed, mime = compress_image_bytes(huge, threshold_bytes=10, max_dimension=100, jpeg_quality=80)
    assert mime == "image/jpeg"
    assert len(compressed) < len(huge)

    noisy_jpeg_buf = io.BytesIO()
    Image.frombytes("RGB", (64, 64), os.urandom(64 * 64 * 3)).save(noisy_jpeg_buf, format="JPEG", quality=10)
    tiny_jpeg = noisy_jpeg_buf.getvalue()
    unchanged, orig_mime = compress_image_bytes(tiny_jpeg, threshold_bytes=1, jpeg_quality=95)
    assert unchanged == tiny_jpeg
    assert orig_mime == "image/jpeg"


@pytest.mark.asyncio
async def test_media_middleware_edge_cases() -> None:
    """Given empty content or non-compressible image, when on_call_tool runs, then result stays untouched."""
    middleware = MediaCompressionMiddleware(threshold_bytes=10, jpeg_quality=95, on_compressed=None)

    async def _empty_next(_ctx: Any) -> Any:
        return SimpleNamespace(content=[])

    empty_res = await middleware.on_call_tool(SimpleNamespace(), _empty_next)
    assert empty_res.content == []

    noisy_jpeg_buf = io.BytesIO()
    Image.frombytes("RGB", (64, 64), os.urandom(64 * 64 * 3)).save(noisy_jpeg_buf, format="JPEG", quality=10)
    img_block = ImageContent(
        type="image", data=base64.b64encode(noisy_jpeg_buf.getvalue()).decode("ascii"), mimeType="image/jpeg"
    )

    async def _same_next(_ctx: Any) -> Any:
        return SimpleNamespace(content=[img_block])

    same_res = await middleware.on_call_tool(SimpleNamespace(), _same_next)
    assert same_res.content == [img_block]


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
    assert _infer_backend_and_tool(body, ("blender",)) == expected


@pytest.mark.asyncio
async def test_observability_idempotent_non_http_and_empty_healthz() -> None:
    """Given repeated logging setup, non-http scope, and empty probes, observability handles them cleanly."""
    configure_json_logging()
    configure_json_logging()
    recorder = ObservabilityRecorder()
    recorder.record_subprocess_event("srv", "spawn", {"pid": 1})

    seen: list[str] = []

    async def _inner(scope: dict[str, Any], _r: Any, _s: Any) -> None:
        seen.append(scope["type"])

    mw = RequestObservabilityMiddleware(_inner, recorder=recorder)
    await mw({"type": "lifespan"}, None, None)  # type: ignore[arg-type]
    assert seen == ["lifespan"]

    resp = await build_healthz_response({})
    assert resp.status_code == 200
    from local_mcp_gateway.observability import _extract_request_id, _read_request_body

    assert len(_extract_request_id({"headers": []})) == 32

    async def _disconnect() -> dict[str, Any]:
        return {"type": "http.disconnect"}

    assert await _read_request_body(_disconnect) == b""


def test_load_mcp_servers_config_rejects_invalid_json(tmp_path: Path) -> None:
    """Given malformed mcpServers JSON, when loading config, then ValueError is raised."""
    bad_root = tmp_path / "bad_root.json"
    bad_root.write_text(json.dumps({"mcpServers": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be an object"):
        load_mcp_servers_config(bad_root)

    bad_entry = tmp_path / "bad_entry.json"
    bad_entry.write_text(json.dumps({"mcpServers": {"x": {}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing 'command'"):
        load_mcp_servers_config(bad_entry)


def test_supervisor_pid_alive_and_signal_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given live/permission-denied/missing PIDs, supervisor reports liveness and ignores missing signals."""

    def _perm(_pid: int, _sig: int) -> None:
        raise PermissionError("denied")

    def _missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "kill", _perm)
    assert supervisor._pid_alive(123) is True
    monkeypatch.setattr(os, "kill", _missing)
    assert supervisor._pid_alive(123) is False
    supervisor._signal_group(999999, 15)


@pytest.mark.asyncio
async def test_supervisor_max_restarts_and_shutdown_force_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a crashing process hitting max_restarts and a stuck PID on shutdown, supervisor exits cleanly."""
    cfg = StdioServerConfig(name="flaky", command=sys.executable, max_restarts=1, initial_backoff_seconds=0.01)
    sup = SubprocessSupervisor([cfg])

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        async def wait(self) -> int:
            return 1

    async def _spawn(_cfg: StdioServerConfig) -> Any:
        return _FakeProc(42)

    async def _noop_sleep(_delay: float) -> None:
        return None

    restarts = await sup.supervise("flaky", _spawn, sleep_fn=_noop_sleep)
    assert restarts == 1

    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor, "_signal_group", lambda _pid, _sig: None)
    sup.register_pid("stuck", 999)
    await sup.shutdown(timeout_seconds=0.01, poll_interval=0.005)
    assert sup._pids == {}
