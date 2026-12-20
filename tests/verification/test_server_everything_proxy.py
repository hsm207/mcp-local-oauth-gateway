"""Spec-compliant stdio proxy integration tests.

Spawns the official @modelcontextprotocol/server-everything via npx stdio and
a local image fixture stdio server, driving both through the gateway's real
Streamable HTTP proxy, middleware, observability, and supervisor layers.
"""

from __future__ import annotations

import asyncio
import base64
import io
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.observability import ObservabilityRecorder
from mcp_local_oauth_gateway.supervisor import StdioServerConfig, SubprocessSupervisor
from tests.conftest import (
    HTTP_OK,
    PUBLIC_URL,
    StaticTokenAuthProvider,
    make_owner_token,
    open_client,
    parse_mcp_response,
)

IMAGE_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "image_server.py"
THRESHOLD_BYTES = 250 * 1024
OWNER_TOKEN = "integration-owner-token"
RPC_TIMEOUT_SECONDS = 60.0
SPAWN_TIMEOUT_SECONDS = 30.0
SENTINEL_CLIENT_SECRET = "sentinel-gh-secret-must-not-leak"
SENTINEL_GATEWAY_KEY = "sentinel-fernet-key-must-not-leak"


@pytest.mark.asyncio
async def test_server_everything_list_and_execute_via_streamable_http() -> None:
    """Given server-everything over stdio, when calling tools via /mcp, then calls succeed and record metrics."""
    async with _open_gateway([_everything_server_config()], recorder=ObservabilityRecorder()) as client:
        init_res = await _rpc_call(client, "initialize", _initialize_params())
        tools = (await _rpc_call(client, "tools/list"))["tools"]
        echo_tool = _find_tool(tools, "echo")
        echo_res = await _rpc_call(client, "tools/call", {"name": echo_tool["name"], "arguments": {"message": "ok"}})
        metrics_resp = await client.get("/metrics")

    assert "serverInfo" in init_res
    assert tools and all(t["name"].startswith("everything_") for t in tools)
    assert "ok" in "".join(c.get("text", "") for c in echo_res["content"])
    assert metrics_resp.status_code == HTTP_OK
    assert f'gateway_tool_calls_total{{backend="everything",tool="{echo_tool["name"]}"}} 1' in metrics_resp.text


@pytest.mark.asyncio
async def test_large_image_compressed_end_to_end_via_stdio_proxy() -> None:
    """Given an image exceeding 250 KB, when called via stdio proxy, then JPEG is returned and bytes saved recorded."""
    recorder = ObservabilityRecorder()
    async with _open_gateway([_image_fixture_config()], recorder=recorder) as client:
        large_res = await _rpc_call(client, "tools/call", {"name": "img_large_image", "arguments": {}})

    large_block, raw = _extract_image_block(large_res)
    assert len(raw) < THRESHOLD_BYTES
    assert large_block["mimeType"] == "image/jpeg"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "JPEG"
    assert _saved_compression_bytes(recorder) > 0


@pytest.mark.asyncio
async def test_small_image_preserved_end_to_end_via_stdio_proxy() -> None:
    """Given an image below 250 KB, when called via stdio proxy, then original PNG is preserved untouched."""
    async with _open_gateway([_image_fixture_config()]) as client:
        small_res = await _rpc_call(client, "tools/call", {"name": "img_small_image", "arguments": {}})

    small_block, raw = _extract_image_block(small_res)
    assert len(raw) < THRESHOLD_BYTES
    assert small_block["mimeType"] == "image/png"
    with Image.open(io.BytesIO(raw)) as img:
        assert img.format == "PNG"


@pytest.mark.asyncio
async def test_supervisor_crash_recovery_live_subprocess() -> None:
    """Given a live supervised server, when killed, then it respawns with backoff and stops cleanly."""
    cfg = _everything_server_config()

    async with _supervised_session(cfg) as (events, spawned, spawn_ready):
        await asyncio.wait_for(spawn_ready.wait(), timeout=SPAWN_TIMEOUT_SECONDS)
        first_pid = spawned[0].pid
        spawn_ready.clear()
        spawned[0].kill()
        await asyncio.wait_for(spawn_ready.wait(), timeout=SPAWN_TIMEOUT_SECONDS)
        second_pid = spawned[1].pid
        second_rc_alive = spawned[1].returncode

    assert second_pid != first_pid
    assert second_rc_alive is None
    assert spawned[1].returncode is not None
    assert [e for e, _ in events] == ["spawn", "crash", "restart", "spawn"]
    assert next(d for e, d in events if e == "restart")["backoff_seconds"] == cfg.initial_backoff_seconds


@pytest.mark.asyncio
async def test_stdio_child_process_does_not_inherit_gateway_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given gateway secrets in env, when calling everything_get-env, then no secrets leak to the child."""
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", SENTINEL_CLIENT_SECRET)
    monkeypatch.setenv("LOCAL_MCP_GATEWAY_KEY", SENTINEL_GATEWAY_KEY)

    async with _open_gateway([_everything_server_config()]) as client:
        env_res = await _rpc_call(client, "tools/call", {"name": "everything_get-env", "arguments": {}})

    payload = "".join(c.get("text", "") for c in env_res["content"])
    assert SENTINEL_CLIENT_SECRET not in payload, "GITHUB_CLIENT_SECRET leaked to child stdio process"
    assert SENTINEL_GATEWAY_KEY not in payload, "LOCAL_MCP_GATEWAY_KEY leaked to child stdio process"


@asynccontextmanager
async def _open_gateway(
    servers: list[StdioServerConfig], recorder: ObservabilityRecorder | None = None
) -> AsyncIterator[httpx.AsyncClient]:
    config = GatewayConfig(
        public_url=PUBLIC_URL, servers=servers, allowed_owners=["octocat"], media_threshold_bytes=THRESHOLD_BYTES
    )
    auth = StaticTokenAuthProvider({OWNER_TOKEN: make_owner_token(OWNER_TOKEN, login="octocat")})
    app = create_gateway_app(config, GatewayRuntimeOptions(auth_provider=auth, observability=recorder))
    async with open_client(app, timeout=RPC_TIMEOUT_SECONDS) as client:
        yield client


async def _rpc_call(client: httpx.AsyncClient, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {OWNER_TOKEN}", "Accept": "application/json, text/event-stream"},
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert resp.status_code == HTTP_OK, f"{method} failed with {resp.status_code}: {resp.text[:300]}"
    assert resp.headers.get("X-Request-ID")
    data = parse_mcp_response(resp)
    assert "error" not in data, f"JSON-RPC error for {method}: {data['error']}"
    return data["result"]


def _initialize_params() -> dict[str, Any]:
    return {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "integration-pytest", "version": "1.0.0"},
    }


def _find_tool(tools: list[dict[str, Any]], name_substring: str) -> dict[str, Any]:
    for tool in tools:
        if name_substring in tool["name"].lower():
            return tool
    raise AssertionError(f"No tool matching '{name_substring}' found in: {[t['name'] for t in tools]}")


def _extract_image_block(result: dict[str, Any]) -> tuple[dict[str, Any], bytes]:
    block = next(c for c in result["content"] if c.get("type") == "image")
    return block, base64.b64decode(block["data"])


def _saved_compression_bytes(recorder: ObservabilityRecorder) -> int:
    line = next(
        row
        for row in recorder.metrics.render_prometheus().splitlines()
        if row.startswith("gateway_compression_bytes_saved_total ")
    )
    return int(line.split()[-1])


@asynccontextmanager
async def _supervised_session(
    cfg: StdioServerConfig,
) -> AsyncIterator[tuple[list[tuple[str, dict[str, Any]]], list[asyncio.subprocess.Process], asyncio.Event]]:
    events: list[tuple[str, dict[str, Any]]] = []
    spawned: list[asyncio.subprocess.Process] = []
    spawn_ready = asyncio.Event()

    def _on_event(_name: str, event: str, details: dict[str, Any]) -> None:
        events.append((event, details))
        if event == "spawn":
            spawn_ready.set()

    sup = SubprocessSupervisor([cfg], on_event=_on_event)

    async def _spawn(server_cfg: StdioServerConfig) -> asyncio.subprocess.Process:
        proc = await _spawn_stdio_process(server_cfg)
        spawned.append(proc)
        return proc

    task = asyncio.create_task(sup.supervise(cfg.name, _spawn))
    try:
        yield events, spawned, spawn_ready
    finally:
        await sup.shutdown(timeout_seconds=2.0)
        await asyncio.wait_for(task, timeout=10.0)


async def _spawn_stdio_process(server_cfg: StdioServerConfig) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(
        server_cfg.command,
        *server_cfg.args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=sys.platform != "win32",
    )


def _everything_server_config() -> StdioServerConfig:
    return StdioServerConfig(
        name="everything",
        command=shutil.which("npx") or "npx",
        args=["-y", "@modelcontextprotocol/server-everything", "stdio"],
        max_restarts=2,
        initial_backoff_seconds=0.05,
        max_backoff_seconds=0.5,
    )


def _image_fixture_config() -> StdioServerConfig:
    return StdioServerConfig(name="img", command=sys.executable, args=[str(IMAGE_FIXTURE)])
