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

import httpx
import pytest
from cryptography.fernet import Fernet

from tests.conftest import HTTP_OK, parse_mcp_response as _parse_mcp_body, perform_oauth_pkce

LAUNCHER = Path(__file__).resolve().parent / "fixtures" / "fake_github_launcher.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_healthz(base_url: str, proc: subprocess.Popen[str], timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"Gateway subprocess exited early with code {proc.returncode}")
        try:
            resp = httpx.get(f"{base_url}/healthz", timeout=8.0)
            if resp.status_code == HTTP_OK:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1.5)
    raise AssertionError("Timed out waiting for gateway /healthz to become ready")


@contextmanager
def _running_gateway(port: int, cfg_path: Path, state_path: Path) -> Iterator[subprocess.Popen[str]]:
    base_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "GITHUB_CLIENT_ID": "e2e-cid",
        "GITHUB_CLIENT_SECRET": "e2e-csec",
        "LOCAL_MCP_GATEWAY_KEY": Fernet.generate_key().decode("ascii"),
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            str(LAUNCHER),
            "--public-url",
            base_url,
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
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        _wait_for_healthz(base_url, proc)
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


@pytest.mark.asyncio
async def test_real_cli_subprocess_oauth_pkce_and_tool_call(tmp_path: Path) -> None:
    """Given a running gateway CLI and server-everything, when completing OAuth+PKCE, then echo succeeds."""
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "everything": {
                        "command": shutil.which("npx") or "npx",
                        "args": ["-y", "@modelcontextprotocol/server-everything", "stdio"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with _running_gateway(port, cfg_path, tmp_path / "state.json"):
        async with httpx.AsyncClient(base_url=base_url, timeout=30.0) as client:
            _, tokens = await perform_oauth_pkce(client, f"http://localhost:{port}/callback")
            headers = {
                "Authorization": f"Bearer {tokens['access_token']}",
                "Accept": "application/json, text/event-stream",
            }
            list_resp = await client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=headers
            )
            tools = _parse_mcp_body(list_resp)["result"]["tools"]
            echo_tool = next(t for t in tools if "echo" in t["name"].lower())
            call_resp = await client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": echo_tool["name"], "arguments": {"message": "e2e-hello"}},
                },
                headers=headers,
            )

    assert call_resp.status_code == HTTP_OK
    assert call_resp.headers.get("X-Request-ID")
    assert "e2e-hello" in "".join(c.get("text", "") for c in _parse_mcp_body(call_resp)["result"]["content"])
