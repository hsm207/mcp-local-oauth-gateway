"""State-loss probe for stateful stdio upstream servers behind the gateway."""

from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.supervisor import StdioServerConfig
from tests.conftest import (
    HTTP_OK,
    PUBLIC_URL,
    StaticTokenAuthProvider,
    make_owner_token,
    open_client,
    parse_mcp_response,
)

COUNTER_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "stateful_counter_server.py"
OWNER_TOKEN = "stateful-owner-token"
RPC_TIMEOUT_SECONDS = 30.0
HTTP_ACCEPTED = 202
PROTOCOL_VERSION = "2025-03-26"


@pytest.mark.asyncio
async def test_stateful_stdio_server_preserves_state_across_calls() -> None:
    """Given a stateful stdio server, when increment is called twice, then the second result is 2."""
    async with _open_gateway(_counter_server_config()) as client:
        session_id = await _initialize_http_session(client)
        first = await _rpc_call(client, session_id, "tools/call", {"name": "counter_increment", "arguments": {}})
        second = await _rpc_call(client, session_id, "tools/call", {"name": "counter_increment", "arguments": {}})

    assert _text(first) == "1"
    assert _text(second) == "2"


@pytest.mark.asyncio
async def test_stateful_gateway_healthz_returns_ok() -> None:
    """Given a stateful gateway, when GET /healthz runs, then the backend probe reports ok."""
    async with _open_gateway(_counter_server_config()) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_OK
    assert resp.json()["backends"]["counter"]["status"] == "ok"


@asynccontextmanager
async def _open_gateway(server: StdioServerConfig) -> AsyncIterator[httpx.AsyncClient]:
    config = GatewayConfig(public_url=PUBLIC_URL, servers=[server], allowed_owners=["octocat"])
    auth = StaticTokenAuthProvider({OWNER_TOKEN: make_owner_token(OWNER_TOKEN, login="octocat")})
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(auth_provider=auth, stateless_http=False, readiness_timeout_seconds=RPC_TIMEOUT_SECONDS),
    )
    async with open_client(app, timeout=RPC_TIMEOUT_SECONDS) as client:
        yield client


async def _initialize_http_session(client: httpx.AsyncClient) -> str:
    headers = {"Authorization": f"Bearer {OWNER_TOKEN}", "Accept": "application/json, text/event-stream"}
    init = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "stateful-stdio-probe", "version": "1.0.0"},
            },
        },
        headers=headers,
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert init.status_code == HTTP_OK, init.text[:300]
    session_id = init.headers["mcp-session-id"]
    initialized = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={
            "Authorization": f"Bearer {OWNER_TOKEN}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        },
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert initialized.status_code in (HTTP_OK, HTTP_ACCEPTED), initialized.text[:300]
    return session_id


async def _rpc_call(
    client: httpx.AsyncClient, session_id: str, method: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={
            "Authorization": f"Bearer {OWNER_TOKEN}",
            "Accept": "application/json, text/event-stream",
            "Mcp-Session-Id": session_id,
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        },
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert resp.status_code == HTTP_OK, f"{method} failed with {resp.status_code}: {resp.text[:300]}"
    data = parse_mcp_response(resp)
    assert "error" not in data, f"JSON-RPC error for {method}: {data['error']}"
    return data["result"]


def _text(result: dict[str, Any]) -> str:
    return "".join(block.get("text", "") for block in result["content"])


def _counter_server_config() -> StdioServerConfig:
    return StdioServerConfig(name="counter", command=sys.executable, args=[str(COUNTER_FIXTURE)])
