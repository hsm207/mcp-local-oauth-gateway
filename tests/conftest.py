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


def make_provider(tmp_path: Path, *, max_clients: int = DEFAULT_MAX_CLIENTS) -> HardenedGitHubProvider:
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


@pytest.fixture
def provider(tmp_path: Path) -> HardenedGitHubProvider:
    """Given a temporary directory, when requested, then return a fresh HardenedGitHubProvider."""
    return make_provider(tmp_path)
