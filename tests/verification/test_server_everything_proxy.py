"""Tier 2 Spec-Compliant Integration Tests (ADR-06).

Spawns the official @modelcontextprotocol/server-everything via npx stdio and
a local image fixture stdio server, driving both through the gateway's real
Streamable HTTP proxy, middleware, observability, and supervisor layers.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import shutil
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from local_mcp_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from local_mcp_gateway.observability import ObservabilityRecorder
from local_mcp_gateway.supervisor import StdioServerConfig, SubprocessSupervisor
from tests.conftest import HTTP_OK
from tests.conftest import PUBLIC_URL, StaticTokenAuthProvider, make_owner_token, open_client
from tests.conftest import parse_mcp_response as _parse_mcp_response

IMAGE_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "image_server.py"
THRESHOLD_BYTES = 250 * 1024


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
    return StdioServerConfig(
        name="img",
        command=sys.executable,
        args=[str(IMAGE_FIXTURE)],
    )


async def _rpc_call(
    client: httpx.AsyncClient,
    method: str,
    params: dict[str, Any] | None = None,
    *,
    req_id: int = 1,
    token: str = "tier2-owner-token",
) -> dict[str, Any]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
        },
        timeout=60.0,
    )
    assert resp.status_code == HTTP_OK, f"{method} failed with {resp.status_code}: {resp.text[:300]}"
    assert resp.headers.get("X-Request-ID")
    data = _parse_mcp_response(resp)
    assert "error" not in data, f"JSON-RPC error for {method}: {data['error']}"
    return data["result"]


@asynccontextmanager
async def _open_gateway(
    servers: list[StdioServerConfig],
    *,
    recorder: ObservabilityRecorder | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    config = GatewayConfig(
        public_url=PUBLIC_URL,
        servers=servers,
        allowed_owners=["octocat"],
        media_threshold_bytes=THRESHOLD_BYTES,
    )
    auth = StaticTokenAuthProvider({"tier2-owner-token": make_owner_token("tier2-owner-token", login="octocat")})
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(auth_provider=auth, observability=recorder),
    )
    async with open_client(app, timeout=60.0) as client:
        yield client


def _find_tool(tools: list[dict[str, Any]], *, name_substring: str) -> dict[str, Any]:
    for tool in tools:
        if name_substring in tool["name"].lower():
            return tool
    names = [t["name"] for t in tools]
    raise AssertionError(f"No tool matching '{name_substring}' found in: {names}")


@pytest.mark.asyncio
async def test_server_everything_list_and_execute_via_streamable_http() -> None:
    """Given server-everything over stdio, when listing and calling tools via /mcp, then calls succeed and record metrics."""
    recorder = ObservabilityRecorder()
    async with _open_gateway([_everything_server_config()], recorder=recorder) as client:
        init_res = await _rpc_call(
            client,
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "tier2-pytest", "version": "1.0.0"},
            },
        )
        assert "serverInfo" in init_res

        tools_res = await _rpc_call(client, "tools/list", req_id=2)
        tools = tools_res["tools"]
        assert tools, "server-everything returned no tools"
        assert all(t["name"].startswith("everything_") for t in tools)

        # Discover tool names dynamically from tools/list (kebab-case in v2.4.1+).
        echo_tool = _find_tool(tools, name_substring="echo")
        echo_res = await _rpc_call(
            client,
            "tools/call",
            {"name": echo_tool["name"], "arguments": {"message": "tier2-ok"}},
            req_id=3,
        )
        echo_text = "".join(c.get("text", "") for c in echo_res["content"])
        assert "tier2-ok" in echo_text

        sum_tool = _find_tool(tools, name_substring="sum")
        sum_res = await _rpc_call(
            client,
            "tools/call",
            {"name": sum_tool["name"], "arguments": {"a": 19, "b": 23}},
            req_id=4,
        )
        sum_text = "".join(c.get("text", "") for c in sum_res["content"])
        assert "42" in sum_text

        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == HTTP_OK
        assert f'gateway_tool_calls_total{{backend="everything",tool="{echo_tool["name"]}"}} 1' in metrics_resp.text


@pytest.mark.asyncio
async def test_large_image_compressed_end_to_end_via_stdio_proxy() -> None:
    """Given an image exceeding 250 KB, when called via stdio proxy, then JPEG is returned and bytes saved recorded."""
    recorder = ObservabilityRecorder()
    async with _open_gateway([_image_fixture_config()], recorder=recorder) as client:
        large_res = await _rpc_call(client, "tools/call", {"name": "img_large_image", "arguments": {}}, req_id=1)

    large_block = next(c for c in large_res["content"] if c.get("type") == "image")
    large_bytes = base64.b64decode(large_block["data"])
    assert len(large_bytes) < THRESHOLD_BYTES
    assert large_block["mimeType"] == "image/jpeg"
    with Image.open(io.BytesIO(large_bytes)) as img:
        assert img.format == "JPEG"
    saved_line = next(
        line
        for line in recorder.metrics.render_prometheus().splitlines()
        if line.startswith("gateway_compression_bytes_saved_total ")
    )
    assert int(saved_line.split()[-1]) > 0


@pytest.mark.asyncio
async def test_small_image_preserved_end_to_end_via_stdio_proxy() -> None:
    """Given an image below 250 KB, when called via stdio proxy, then original PNG is preserved untouched."""
    async with _open_gateway([_image_fixture_config()]) as client:
        small_res = await _rpc_call(client, "tools/call", {"name": "img_small_image", "arguments": {}}, req_id=1)

    small_block = next(c for c in small_res["content"] if c.get("type") == "image")
    small_bytes = base64.b64decode(small_block["data"])
    assert len(small_bytes) < THRESHOLD_BYTES
    assert small_block["mimeType"] == "image/png"
    with Image.open(io.BytesIO(small_bytes)) as img:
        assert img.format == "PNG"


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
        proc = await asyncio.create_subprocess_exec(
            server_cfg.command,
            *server_cfg.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=sys.platform != "win32",
        )
        spawned.append(proc)
        return proc

    task = asyncio.create_task(sup.supervise(cfg.name, _spawn))
    try:
        yield events, spawned, spawn_ready
    finally:
        await sup.shutdown(timeout_seconds=2.0)
        await asyncio.wait_for(task, timeout=10.0)


@pytest.mark.asyncio
async def test_supervisor_crash_recovery_live_subprocess() -> None:
    """Given a live supervised server, when killed, then it respawns with backoff and stops cleanly."""
    cfg = _everything_server_config()

    async with _supervised_session(cfg) as (events, spawned, spawn_ready):
        await asyncio.wait_for(spawn_ready.wait(), timeout=30.0)
        first_pid = spawned[0].pid
        spawn_ready.clear()
        spawned[0].kill()
        await asyncio.wait_for(spawn_ready.wait(), timeout=30.0)
        second_pid = spawned[1].pid
        second_rc_alive = spawned[1].returncode

    assert second_pid != first_pid
    assert second_rc_alive is None
    assert [e for e, _ in events] == ["spawn", "crash", "restart", "spawn"]
    assert next(d for e, d in events if e == "restart")["backoff_seconds"] == cfg.initial_backoff_seconds
    assert spawned[1].returncode is not None
