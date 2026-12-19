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
from urllib.parse import parse_qs, urlsplit

import httpx
from cryptography.fernet import Fernet

from tests.conftest import HTTP_CREATED, HTTP_FOUND, HTTP_OK, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT
from tests.conftest import parse_mcp_response as _parse_mcp_body
from tests.conftest import pkce_pair as _pkce_pair

LAUNCHER = Path(__file__).resolve().parent / "fixtures" / "fake_github_launcher.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_healthz(base_url: str, proc: subprocess.Popen[str], timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"Gateway subprocess exited early with code {proc.returncode}")
        try:
            resp = httpx.get(f"{base_url}/healthz", timeout=6.0)
            if resp.status_code == HTTP_OK:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.25)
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
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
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


def _perform_oauth_pkce(client: httpx.Client, redirect_uri: str) -> str:
    reg = client.post(
        "/register",
        json={
            "client_name": "E2E App Client",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "read:user",
        },
    )
    assert reg.status_code in (HTTP_OK, HTTP_CREATED), reg.text
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce_pair()
    auth_resp = client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "read:user",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "e2e-state",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code in (HTTP_FOUND, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT)
    gh_state = parse_qs(urlsplit(auth_resp.headers["location"]).query)["state"][0]
    cb_resp = client.get("/auth/callback", params={"code": "e2e-gh-code", "state": gh_state}, follow_redirects=False)
    assert cb_resp.status_code in (HTTP_FOUND, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT)
    gateway_code = parse_qs(urlsplit(cb_resp.headers["location"]).query)["code"][0]
    tok_resp = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": gateway_code,
            "redirect_uri": redirect_uri,
            "client_id": client_id,
            "code_verifier": verifier,
        },
    )
    assert tok_resp.status_code == HTTP_OK, tok_resp.text
    return str(tok_resp.json()["access_token"])


def test_real_cli_subprocess_oauth_pkce_and_tool_call(tmp_path: Path) -> None:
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
        with httpx.Client(base_url=base_url, timeout=30.0) as client:
            token = _perform_oauth_pkce(client, f"http://localhost:{port}/callback")
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
            list_resp = client.post(
                "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, headers=headers
            )
            tools = _parse_mcp_body(list_resp)["result"]["tools"]
            echo_tool = next(t for t in tools if "echo" in t["name"].lower())
            call_resp = client.post(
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
