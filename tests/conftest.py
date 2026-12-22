"""Shared pytest fixtures and test helpers for the Local-to-Remote MCP OAuth Gateway."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthProvider

from mcp_local_oauth_gateway.auth.github import GitHubAuthConfig, HardenedGitHubProvider
from mcp_local_oauth_gateway.defaults import DEFAULT_MAX_CLIENTS
from mcp_local_oauth_gateway.supervisor import StdioServerConfig

PUBLIC_URL = "https://gateway.example.test"

HTTP_OK = 200
HTTP_CREATED = 201
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503
CLI_USAGE_EXIT_CODE = 2
CLI_OK_EXIT_CODE = 0
REDIRECT_STATUSES = (302, 303, 307)


@dataclass(frozen=True)
class ProviderOptions:
    """Optional configuration overrides for building a test HardenedGitHubProvider."""

    max_clients: int = DEFAULT_MAX_CLIENTS
    on_dcr_event: Any = None
    jwt_signing_key: str | None = None


class StaticTokenAuthProvider(AuthProvider):
    """Fake AuthProvider serving a fixed mapping of bearer tokens to AccessToken objects."""

    def __init__(self, tokens: dict[str, AccessToken]) -> None:
        super().__init__(base_url=PUBLIC_URL)
        self._tokens = dict(tokens)

    async def verify_token(self, token: str) -> AccessToken | None:
        return self._tokens.get(token)


@pytest.fixture
def provider(tmp_path: Path) -> HardenedGitHubProvider:
    """Given a temporary directory, when requested, then return a fresh HardenedGitHubProvider."""
    return make_provider(tmp_path)


def make_provider(tmp_path: Path, options: ProviderOptions = ProviderOptions()) -> HardenedGitHubProvider:
    """Create a HardenedGitHubProvider backed by a temporary encrypted state file."""
    key_file = tmp_path / "test.key"
    if not key_file.exists():
        key_file.write_bytes(Fernet.generate_key())
    return HardenedGitHubProvider(
        GitHubAuthConfig(
            client_id="gh-client-id",
            client_secret="gh-client-secret",
            base_url=PUBLIC_URL,
            state_path=tmp_path / "state.json",
            encryption_key=key_file.read_bytes(),
            max_clients=options.max_clients,
            on_dcr_event=options.on_dcr_event,
            jwt_signing_key=options.jwt_signing_key,
        )
    )


def make_owner_token(token: str = "tok-owner", *, login: str = "octocat", sub: str = "42") -> AccessToken:
    """Create an AccessToken carrying the given identity claims."""
    return AccessToken(
        token=token,
        client_id="test-client",
        scopes=["read:user"],
        claims={"sub": sub, "login": login},
    )


def make_test_server_config(*, name: str = "blender", stateful: bool = False) -> StdioServerConfig:
    """Create a minimal stdio server config for tests."""
    return StdioServerConfig(name=name, command="echo", stateful=stateful)


def make_upstream_mcp(name: str = "upstream-blender") -> FastMCP:
    """Create a minimal in-memory FastMCP server with a ping tool."""
    upstream = FastMCP(name)

    @upstream.tool()
    def ping(message: str) -> str:
        """Echo message back."""
        return f"pong:{message}"

    return upstream


@asynccontextmanager
async def open_client(app: Any, *, timeout: float = 10.0) -> AsyncIterator[httpx.AsyncClient]:
    """Open an ASGI httpx client inside the app lifespan in the same asyncio task."""
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=PUBLIC_URL,
            timeout=timeout,
        ) as client,
    ):
        yield client


def parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    """Decode a JSON or SSE Streamable HTTP MCP response body."""
    if "text/event-stream" in resp.headers.get("content-type", ""):
        return _first_sse_payload(resp.text)
    return resp.json()


async def perform_oauth_pkce(client: httpx.AsyncClient, redirect_uri: str) -> tuple[str, dict[str, Any]]:
    """Run public DCR + PKCE authorization_code flow; return (client_id, token_response_json)."""
    verifier, challenge = pkce_pair()
    client_id, gh_state = await _register_and_authorize(client, redirect_uri, challenge)
    return client_id, await _exchange_callback_for_tokens(client, (client_id, redirect_uri, gh_state), verifier)


def pkce_pair(verifier: str = "pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz") -> tuple[str, str]:
    """Return a (code_verifier, S256 code_challenge) pair for PKCE flows."""
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def install_fake_github_http(*, prefix: str = "test", monkeypatch: pytest.MonkeyPatch | None = None) -> list[str]:
    """Intercept outbound httpx2 calls to GitHub OAuth endpoints only."""
    original_send = httpx2.AsyncClient.send
    issued: list[str] = []

    async def fake_send(self: Any, request: Any, **kwargs: Any) -> Any:
        reply = _fake_github_response(request, prefix, issued)
        if reply is not None:
            return reply
        return await original_send(self, request, **kwargs)

    if monkeypatch is not None:
        monkeypatch.setattr(httpx2.AsyncClient, "send", fake_send)
    else:
        httpx2.AsyncClient.send = fake_send  # type: ignore[method-assign]
    return issued


def _first_sse_payload(text: str) -> dict[str, Any]:
    for line in text.splitlines():
        if line.startswith("data: "):
            return json.loads(line[6:])
    raise AssertionError(f"No SSE data line in response: {text[:300]}")


async def _register_and_authorize(client: httpx.AsyncClient, redirect_uri: str, challenge: str) -> tuple[str, str]:
    reg = await client.post(
        "/register",
        json={
            "client_name": "Test Client",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "read:user",
        },
    )
    assert reg.status_code in (HTTP_OK, HTTP_CREATED), reg.text
    client_id = str(reg.json()["client_id"])
    auth_resp = await client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "read:user",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "pkce-state",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code in REDIRECT_STATUSES
    return client_id, parse_qs(urlsplit(auth_resp.headers["location"]).query)["state"][0]


async def _exchange_callback_for_tokens(
    client: httpx.AsyncClient, flow: tuple[str, str, str], verifier: str
) -> dict[str, Any]:
    client_id, redirect_uri, gh_state = flow
    cb_resp = await client.get(
        "/auth/callback", params={"code": "gh-auth-code", "state": gh_state}, follow_redirects=False
    )
    assert cb_resp.status_code in REDIRECT_STATUSES
    gateway_code = parse_qs(urlsplit(cb_resp.headers["location"]).query)["code"][0]
    tok_resp = await client.post(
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
    return tok_resp.json()


def _fake_github_response(request: Any, prefix: str, issued: list[str]) -> httpx2.Response | None:
    host, path = request.url.host, request.url.path
    if host == "github.com" and path == "/login/oauth/access_token":
        n = len(issued) + 1
        issued.append(f"ghr_{prefix}_refresh_{n}")
        return httpx2.Response(
            HTTP_OK,
            json={
                "access_token": f"ghu_{prefix}_access_{n}",
                "refresh_token": issued[-1],
                "expires_in": 3600,
                "refresh_token_expires_in": 7200,
                "token_type": "bearer",
                "scope": "read:user",
            },
        )
    if host == "api.github.com" and path == "/user":
        return httpx2.Response(HTTP_OK, json={"id": 42, "login": "octocat", "name": "Octo Cat"})
    if host == "api.github.com" and path == "/user/repos":
        return httpx2.Response(HTTP_OK, json=[], headers={"X-OAuth-Scopes": "read:user"})
    return None
