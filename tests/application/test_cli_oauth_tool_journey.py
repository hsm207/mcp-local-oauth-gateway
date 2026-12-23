"""Application-level end-to-end test (Kent Beck's application layer / user story).

Spawns the real gateway CLI as a subprocess bound to 127.0.0.1:<port>, backed
by the real official @modelcontextprotocol/server-everything over stdio, drives
the full OAuth 2.1 + PKCE dance over real HTTP, and executes a real tool call.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet

from tests.conftest import HTTP_OK, parse_mcp_response, perform_oauth_pkce

LAUNCHER = Path(__file__).resolve().parent / "fixtures" / "fake_github_launcher.py"
STARTUP_TIMEOUT_SECONDS = 30.0
STARTUP_PROBE_TIMEOUT_SECONDS = 5.0
STARTUP_POLL_INTERVAL_SECONDS = 0.5
SHUTDOWN_WAIT_SECONDS = 5.0


@pytest.mark.asyncio
async def test_real_cli_subprocess_oauth_pkce_and_tool_call(tmp_path: Path) -> None:
    """Given a running gateway CLI and server-everything, when completing OAuth+PKCE, then echo succeeds."""
    port = _free_port()
    cfg_path = _write_everything_config(tmp_path)

    with _running_gateway(port, cfg_path, tmp_path / "state.json"):
        call_resp = await _login_and_call_echo(port)

    assert call_resp.status_code == HTTP_OK
    assert call_resp.headers.get("X-Request-ID")
    assert "e2e-hello" in "".join(c.get("text", "") for c in parse_mcp_response(call_resp)["result"]["content"])


def _write_everything_config(tmp_path: Path) -> Path:
    cfg_path = tmp_path / "mcp.json"
    server = {
        "command": shutil.which("npx") or "npx",
        "stateful": False,
        "args": ["-y", "@modelcontextprotocol/server-everything", "stdio"],
    }
    cfg_path.write_text(json.dumps({"mcpServers": {"everything": server}}), encoding="utf-8")
    return cfg_path


async def _login_and_call_echo(port: int) -> httpx.Response:
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30.0) as client:
        _, tokens = await perform_oauth_pkce(client, f"http://localhost:{port}/callback")
        headers = {"Authorization": f"Bearer {tokens['access_token']}", "Accept": "application/json, text/event-stream"}
        list_resp = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=headers
        )
        echo_tool = next(t for t in parse_mcp_response(list_resp)["result"]["tools"] if "echo" in t["name"].lower())
        return await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": echo_tool["name"], "arguments": {"message": "e2e-hello"}},
            },
            headers=headers,
        )


@contextmanager
def _running_gateway(port: int, cfg_path: Path, state_path: Path) -> Iterator[subprocess.Popen[str]]:
    base_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        _gateway_command(port, cfg_path, state_path),
        env=_gateway_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_for_gateway(base_url, proc)
        yield proc
    finally:
        _stop_process(proc)


def _gateway_command(port: int, cfg_path: Path, state_path: Path) -> list[str]:
    return [
        sys.executable,
        str(LAUNCHER),
        "--public-url",
        f"http://127.0.0.1:{port}",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--config",
        str(cfg_path),
        "--owner",
        "octocat",
        "--state-path",
        str(state_path),
    ]


def _gateway_env() -> dict[str, Any]:
    return {
        **os.environ,
        "GITHUB_CLIENT_ID": "e2e-cid",
        "GITHUB_CLIENT_SECRET": "e2e-csec",
        "LOCAL_MCP_GATEWAY_KEY": Fernet.generate_key().decode("ascii"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }


def _wait_for_gateway(base_url: str, proc: subprocess.Popen[str]) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"Gateway subprocess exited early with code {proc.returncode}")
        if _probe_discovery(base_url):
            return
        time.sleep(STARTUP_POLL_INTERVAL_SECONDS)
    raise AssertionError("Timed out waiting for gateway OAuth discovery endpoint to become ready")


def _probe_discovery(base_url: str) -> bool:
    try:
        url = f"{base_url}/.well-known/oauth-authorization-server"
        return httpx.get(url, timeout=STARTUP_PROBE_TIMEOUT_SECONDS).status_code == HTTP_OK
    except httpx.HTTPError:
        return False


def _stop_process(proc: subprocess.Popen[str]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=SHUTDOWN_WAIT_SECONDS)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])
