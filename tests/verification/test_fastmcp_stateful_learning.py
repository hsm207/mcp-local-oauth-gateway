"""Learning tests for FastMCP's stateful proxy client behavior."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server.providers.proxy import ProxyProvider, StatefulProxyClient
from starlette.applications import Starlette

from tests.conftest import HTTP_OK, open_client, parse_mcp_response

COUNTER_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "stateful_counter_server.py"
RPC_TIMEOUT_SECONDS = 30.0
HTTP_ACCEPTED = 202
PROTOCOL_VERSION = "2025-03-26"


def test_stateful_proxy_client_new_stateful_raises_outside_mcp_session() -> None:
    """Given a StatefulProxyClient, when new_stateful runs outside an MCP session, then RuntimeError is raised."""
    client = _proxy_client()

    with pytest.raises(RuntimeError):
        client.new_stateful()


@pytest.mark.asyncio
async def test_stateful_proxy_client_keeps_state_inside_one_http_session() -> None:
    """Given a stateful proxy app, when one HTTP session increments twice, then results are 1 and 2."""
    async with open_client(_stateful_proxy_app(), timeout=RPC_TIMEOUT_SECONDS) as client:
        session_id = await _initialize_http_session(client)
        first = await _rpc_call(client, session_id, "tools/call", {"name": "counter_increment", "arguments": {}})
        second = await _rpc_call(client, session_id, "tools/call", {"name": "counter_increment", "arguments": {}})

    assert (_text(first), _text(second)) == ("1", "2")


def _proxy_client() -> StatefulProxyClient:
    transport = StdioTransport(command=sys.executable, args=[str(COUNTER_FIXTURE)])
    return StatefulProxyClient(transport)


def _stateful_proxy_app() -> Starlette:
    proxy = FastMCP("stateful-proxy-learning-test")
    proxy.add_provider(ProxyProvider(_proxy_client().new_stateful), namespace="counter")
    return proxy.http_app(path="/mcp", transport="streamable-http", stateless_http=False)


async def _initialize_http_session(client: httpx.AsyncClient) -> str:
    headers = {"Accept": "application/json, text/event-stream"}
    init = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "stateful-learning-test", "version": "1.0.0"},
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
        headers={**headers, "Mcp-Session-Id": session_id, "MCP-Protocol-Version": PROTOCOL_VERSION},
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
