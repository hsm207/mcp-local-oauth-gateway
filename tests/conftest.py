"""Shared pytest fixtures and test helpers for the Local-to-Remote MCP OAuth Gateway."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, AuthProvider

from local_mcp_gateway.auth.github import GitHubAuthConfig, HardenedGitHubProvider
from local_mcp_gateway.defaults import DEFAULT_MAX_CLIENTS

PUBLIC_URL = "https://gateway.example.test"

HTTP_OK = 200
HTTP_CREATED = 201
HTTP_FOUND = 302
HTTP_SEE_OTHER = 303
HTTP_TEMPORARY_REDIRECT = 307
HTTP_BAD_REQUEST = 400
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_UNPROCESSABLE = 422
HTTP_TOO_MANY_REQUESTS = 429
HTTP_SERVICE_UNAVAILABLE = 503
CLI_USAGE_EXIT_CODE = 2
CLI_OK_EXIT_CODE = 0


class StaticTokenAuthProvider(AuthProvider):
    """Fake AuthProvider serving a fixed mapping of bearer tokens to AccessToken objects."""

    def __init__(self, tokens: dict[str, AccessToken]) -> None:
        super().__init__(base_url=PUBLIC_URL)
        self._tokens = dict(tokens)

    async def verify_token(self, token: str) -> AccessToken | None:
        return self._tokens.get(token)


def make_owner_token(token: str = "tok-owner", *, login: str = "octocat", sub: str = "42") -> AccessToken:
    """Create an AccessToken carrying the given identity claims."""
    return AccessToken(
        token=token,
        client_id="test-client",
        scopes=["read:user"],
        claims={"sub": sub, "login": login},
    )


def make_provider(
    tmp_path: Path,
    *,
    max_clients: int = DEFAULT_MAX_CLIENTS,
    on_dcr_event: Any = None,
    jwt_signing_key: str | None = None,
) -> HardenedGitHubProvider:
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
            max_clients=max_clients,
            on_dcr_event=on_dcr_event,
            jwt_signing_key=jwt_signing_key,
        )
    )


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
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=PUBLIC_URL,
            timeout=timeout,
        ) as client:
            yield client


def pkce_pair(verifier: str = "pkce-verifier-0123456789abcdefghijklmnopqrstuvwxyz") -> tuple[str, str]:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def parse_mcp_response(resp: httpx.Response) -> dict[str, Any]:
    if "text/event-stream" in resp.headers.get("content-type", ""):
        for line in resp.text.splitlines():
            if line.startswith("data: "):
                return json.loads(line[6:])
        raise AssertionError(f"No SSE data line in response: {resp.text[:300]}")
    return resp.json()


async def perform_oauth_pkce(client: httpx.AsyncClient, redirect_uri: str) -> tuple[str, dict[str, Any]]:
    """Run public DCR + PKCE authorization_code flow; return (client_id, token_response_json)."""
    from urllib.parse import parse_qs, urlsplit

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
    verifier, challenge = pkce_pair()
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
    assert auth_resp.status_code in (HTTP_FOUND, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT)
    gh_state = parse_qs(urlsplit(auth_resp.headers["location"]).query)["state"][0]
    cb_resp = await client.get(
        "/auth/callback", params={"code": "gh-auth-code", "state": gh_state}, follow_redirects=False
    )
    assert cb_resp.status_code in (HTTP_FOUND, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT)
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
    return client_id, tok_resp.json()


def install_fake_github_http(*, prefix: str = "test", monkeypatch: pytest.MonkeyPatch | None = None) -> list[str]:
    """Intercept outbound httpx2 calls to GitHub OAuth endpoints only."""
    import httpx2

    original_send = httpx2.AsyncClient.send
    issued: list[str] = []

    async def fake_send(self: Any, request: Any, **kwargs: Any) -> Any:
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
        return await original_send(self, request, **kwargs)

    if monkeypatch is not None:
        monkeypatch.setattr(httpx2.AsyncClient, "send", fake_send)
    else:
        httpx2.AsyncClient.send = fake_send  # type: ignore[method-assign]
    return issued


@pytest.fixture
def provider(tmp_path: Path) -> HardenedGitHubProvider:
    """Given a temporary directory, when requested, then return a fresh HardenedGitHubProvider."""
    return make_provider(tmp_path)
