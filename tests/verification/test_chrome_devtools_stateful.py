"""Live verification of chrome-devtools-mcp browser state across gateway calls."""

from __future__ import annotations

import os
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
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

OWNER_TOKEN = "chrome-devtools-owner-token"
RPC_TIMEOUT_SECONDS = 120.0
HTTP_ACCEPTED = 202
PROTOCOL_VERSION = "2025-03-26"
SERVER_NAME = "chrome"
NPX_COMMAND = "npx.cmd" if os.name == "nt" else "npx"
CHROME_DEVTOOLS_ARGS = (
    "--yes",
    "chrome-devtools-mcp@latest",
    "--headless",
    "--isolated",
    "--no-usage-statistics",
)
NEW_PAGE_TOOL = "chrome_new_page"
EVALUATE_SCRIPT_TOOL = "chrome_evaluate_script"
READ_BODY_SCRIPT = "() => document.body.innerText"
MARKER_TEXT = "GATEWAY_STATEFUL_BROWSER_MARKER_7f3a"
PAGE_URL = f"data:text/html,<h1>{MARKER_TEXT}</h1>"
SELECTED_PAGE_ID_PATTERN = re.compile(r"(\d+): [^\n]*\[selected\]")


@pytest.mark.asyncio
async def test_stateless_chrome_devtools_loses_browser_state_between_calls() -> None:
    """Given stateful: false, when one call opens the marker page and another reads it, then marker is absent."""
    async with _open_chrome_gateway(stateful=False) as client:
        session_id = await _initialize_http_session(client)
        first_result = await _call_tool(client, session_id, NEW_PAGE_TOOL, {"url": PAGE_URL})
        page_id = _selected_page_id(first_result)
        second_result = await _call_tool(
            client, session_id, EVALUATE_SCRIPT_TOOL, {"pageId": page_id, "function": READ_BODY_SCRIPT}
        )

    assert first_result["isError"] is False
    assert MARKER_TEXT not in _tool_text(second_result)


@pytest.mark.asyncio
async def test_stateful_chrome_devtools_preserves_browser_state_across_calls() -> None:
    """Given stateful: true, when one MCP session opens the marker page and reads it, then marker is present."""
    async with _open_chrome_gateway(stateful=True) as client:
        session_id = await _initialize_http_session(client)
        assert session_id is not None
        first_result = await _call_tool(client, session_id, NEW_PAGE_TOOL, {"url": PAGE_URL})
        page_id = _selected_page_id(first_result)
        second_result = await _call_tool(
            client, session_id, EVALUATE_SCRIPT_TOOL, {"pageId": page_id, "function": READ_BODY_SCRIPT}
        )

    assert first_result["isError"] is False
    assert second_result["isError"] is False
    assert MARKER_TEXT in _tool_text(second_result)


@asynccontextmanager
async def _open_chrome_gateway(*, stateful: bool) -> AsyncIterator[httpx.AsyncClient]:
    server = StdioServerConfig(
        name=SERVER_NAME,
        command=NPX_COMMAND,
        stateful=stateful,
        args=list(CHROME_DEVTOOLS_ARGS),
    )
    config = GatewayConfig(public_url=PUBLIC_URL, server=server, allowed_owners=["octocat"])
    auth = StaticTokenAuthProvider({OWNER_TOKEN: make_owner_token(OWNER_TOKEN, login="octocat")})
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(auth_provider=auth, readiness_timeout_seconds=RPC_TIMEOUT_SECONDS),
    )
    async with open_client(app, timeout=RPC_TIMEOUT_SECONDS) as client:
        yield client


async def _initialize_http_session(client: httpx.AsyncClient) -> str | None:
    init = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "chrome-devtools-stateful-probe", "version": "1.0.0"},
            },
        },
        headers=_base_headers(),
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert init.status_code == HTTP_OK, init.text[:300]
    session_id = init.headers.get("mcp-session-id")
    initialized = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=_request_headers(session_id),
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert initialized.status_code in (HTTP_OK, HTTP_ACCEPTED), initialized.text[:300]
    return session_id


async def _call_tool(
    client: httpx.AsyncClient,
    session_id: str | None,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        headers=_request_headers(session_id),
        timeout=RPC_TIMEOUT_SECONDS,
    )
    assert resp.status_code == HTTP_OK, f"{name} failed with {resp.status_code}: {resp.text[:300]}"
    data = parse_mcp_response(resp)
    assert "error" not in data, f"JSON-RPC error for {name}: {data['error']}"
    return data["result"]


def _base_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {OWNER_TOKEN}", "Accept": "application/json, text/event-stream"}


def _request_headers(session_id: str | None) -> dict[str, str]:
    headers = _base_headers()
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
        headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
    return headers


def _tool_text(result: dict[str, Any]) -> str:
    return "".join(block.get("text", "") for block in result["content"])


def _selected_page_id(result: dict[str, Any]) -> int:
    text = _tool_text(result)
    match = SELECTED_PAGE_ID_PATTERN.search(text)
    assert match is not None, f"No selected page id in result: {text[:300]}"
    return int(match.group(1))
