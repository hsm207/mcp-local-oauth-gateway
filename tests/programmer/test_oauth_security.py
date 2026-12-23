"""Programmer tests for OAuth 2.1 discovery, DCR security, PKCE/refresh rotation, and media/store contracts."""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.middleware import MiddlewareContext
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from mcp_local_oauth_gateway.auth.github import HardenedGitHubProvider
from mcp_local_oauth_gateway.auth.storage import FernetCodec, InMemoryStore, normalize_fernet_key
from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.middleware.media import (
    MediaCompressionMiddleware,
    MediaCompressionPolicy,
    compress_image_bytes,
)
from tests.conftest import (
    HTTP_BAD_REQUEST,
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_UNAUTHORIZED,
    HTTP_UNPROCESSABLE,
    PUBLIC_URL,
    ProviderOptions,
    StaticTokenAuthProvider,
    install_fake_github_http,
    make_owner_token,
    make_provider,
    make_test_server_config,
    make_upstream_mcp,
    open_client,
    perform_oauth_pkce,
)

GEMINI_REDIRECT_URI = "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-test"
SMALL_MAX_CLIENTS = 3
TTL_SECONDS = 10.0


@pytest.fixture
def gateway_app(tmp_path: Path, provider: HardenedGitHubProvider) -> Any:
    """Given a temporary state path and provider, when requested, then return a configured gateway ASGI app."""
    config = GatewayConfig(
        public_url=PUBLIC_URL,
        server=make_test_server_config(),
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    return create_gateway_app(
        config,
        GatewayRuntimeOptions(
            auth_provider=provider, client_factories={"blender": lambda: Client(make_upstream_mcp())}
        ),
    )


@pytest.mark.asyncio
async def test_well_known_oauth_discovery(gateway_app: Any) -> None:
    """Given the gateway app, when requesting OAuth metadata discovery, then endpoints are advertised."""
    async with open_client(gateway_app) as client:
        resp = await client.get("/.well-known/oauth-authorization-server")
    data = resp.json()

    assert resp.status_code == HTTP_OK
    assert all(
        data[k].startswith(PUBLIC_URL)
        for k in ("issuer", "authorization_endpoint", "token_endpoint", "registration_endpoint")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_uri",
    [
        "https://evil.attacker.example/steal",
        "http://localhost:8080@evil.com/callback",
        "http://localhost:8080.evil.com/callback",
    ],
)
async def test_dcr_disallowed_redirect_uri_rejected(gateway_app: Any, bad_uri: str) -> None:
    """Given a disallowed or spoofed redirect URI, when POST /register runs, then registration is rejected."""
    async with open_client(gateway_app) as client:
        resp = await _post_registration(client, bad_uri)

    assert resp.status_code in (HTTP_BAD_REQUEST, HTTP_UNPROCESSABLE)


@pytest.mark.asyncio
async def test_dcr_max_clients_lru_eviction_and_callback(tmp_path: Path) -> None:
    """Given max_clients=3, when registering 4 clients, then oldest client is evicted and evict event emitted."""
    events: list[tuple[str, str]] = []
    opts = ProviderOptions(
        max_clients=SMALL_MAX_CLIENTS, on_dcr_event=lambda ev, *, client_id: events.append((ev, client_id))
    )
    small_provider = make_provider(tmp_path, opts)

    await _register_clients(small_provider, SMALL_MAX_CLIENTS + 1)

    assert await small_provider.get_client("client-0") is None
    assert await small_provider.get_client("client-1") is not None
    assert {("evict", "client-0"), ("register", "client-3")} <= set(events)


@pytest.mark.asyncio
async def test_dcr_rejection_emits_reject_event_with_reason(tmp_path: Path) -> None:
    """Given a disallowed redirect URI, when register_client fails, then reject event includes reason."""
    events: list[tuple[str, str, str | None]] = []
    opts = ProviderOptions(on_dcr_event=lambda ev, *, client_id, reason=None: events.append((ev, client_id, reason)))
    client = OAuthClientInformationFull(client_id="bad-1", redirect_uris=["https://evil.example/cb"])

    with pytest.raises(RegistrationError):
        await make_provider(tmp_path, opts).register_client(client)

    assert events[0][:2] == ("reject", "bad-1")
    assert "not in the gateway allowlist" in (events[0][2] or "")


@pytest.mark.asyncio
async def test_refresh_token_rotates_and_rejects_reuse(gateway_app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a valid refresh token, when rotated, then a new token is issued and the old one is rejected."""
    install_fake_github_http(monkeypatch=monkeypatch)
    async with open_client(gateway_app) as client:
        client_id, tokens = await perform_oauth_pkce(client, GEMINI_REDIRECT_URI)
        rt1 = tokens["refresh_token"]
        rotated = await _refresh_token(client, client_id, rt1)
        reused = await _refresh_token(client, client_id, rt1)

    assert rotated.status_code == HTTP_OK
    assert rotated.json()["refresh_token"] != rt1
    assert reused.status_code in (HTTP_BAD_REQUEST, HTTP_UNAUTHORIZED)


@pytest.mark.asyncio
async def test_rotated_refresh_token_survives_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a rotated refresh token, when restarting the gateway with state.json, then the token stays valid."""
    install_fake_github_http(monkeypatch=monkeypatch)
    state_path = tmp_path / "state.json"
    async with open_client(_fresh_gateway_app(tmp_path)) as c1:
        client_id, tokens = await perform_oauth_pkce(c1, GEMINI_REDIRECT_URI)
    async with open_client(_fresh_gateway_app(tmp_path)) as c2:
        rt2 = (await _refresh_token(c2, client_id, tokens["refresh_token"])).json()["refresh_token"]
    async with open_client(_fresh_gateway_app(tmp_path)) as c3:
        res = await _refresh_token(c3, client_id, rt2)

    assert b"ghr_test_refresh_1" not in state_path.read_bytes()
    assert res.status_code == HTTP_OK


@pytest.mark.asyncio
@pytest.mark.parametrize("token,expected_status", [("tok-non-owner", HTTP_FORBIDDEN), ("tok-owner", HTTP_OK)])
async def test_mcp_enforces_single_owner_authorization(tmp_path: Path, token: str, expected_status: int) -> None:
    """Given an authenticated token, when calling /mcp, then only the configured Owner receives 200."""
    app = _owner_auth_app(tmp_path)
    async with open_client(app) as client:
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == expected_status


def test_fernet_codec_normalizes_short_passphrase_round_trip() -> None:
    """Given a short passphrase, when encrypting and decrypting, then the original snapshot returns."""
    codec = FernetCodec(normalize_fernet_key("short-passphrase"))

    assert codec.decode(codec.encode({"a": {"k": {"value": {"v": 1}}}}))["a"]["k"]["value"]["v"] == 1


@pytest.mark.asyncio
async def test_in_memory_store_expires_entries_via_injected_clock() -> None:
    """Given an injected clock, when advancing past TTL, then stored entries expire cleanly."""
    now = [100.0]
    store = InMemoryStore(clock=lambda: now[0])
    await store.put("k1", {"v": 1}, ttl=TTL_SECONDS)
    now[0] += TTL_SECONDS + 1.0

    assert await store.get("k1") is None
    assert await store.ttl("k1") == (None, None)


def test_compress_image_bytes_returns_honest_mime_type() -> None:
    """Given small JPEG or non-image bytes, when checking compression, then honest MIME type is returned."""
    jpeg = _small_jpeg_bytes()
    policy = MediaCompressionPolicy(threshold_bytes=100_000)

    assert compress_image_bytes(jpeg, policy) == (jpeg, "image/jpeg")
    assert compress_image_bytes(b"not-an-image", policy) == (b"not-an-image", None)


@pytest.mark.asyncio
async def test_media_middleware_logs_warning_on_invalid_base64(caplog: pytest.LogCaptureFixture) -> None:
    """Given invalid base64 image data, when on_call_tool runs, then a warning is logged and payload passes through."""
    middleware = MediaCompressionMiddleware(policy=MediaCompressionPolicy(threshold_bytes=10))
    bad_result = CallToolResult(content=[ImageContent(type="image", data="!!!not-base64!!!", mimeType="image/png")])

    async def _next(_ctx: Any) -> CallToolResult:
        return bad_result

    with caplog.at_level(logging.WARNING, logger="mcp_local_oauth_gateway.middleware.media"):
        out = await middleware.on_call_tool(MiddlewareContext(message=object()), _next)

    assert out is bad_result
    assert any("invalid base64" in r.getMessage().lower() for r in caplog.records)


async def _post_registration(client: httpx.AsyncClient, redirect_uri: str) -> httpx.Response:
    return await client.post(
        "/register",
        json={
            "client_name": "Evil Client",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
    )


async def _register_clients(provider: HardenedGitHubProvider, count: int) -> None:
    for idx in range(count):
        await provider.register_client(
            OAuthClientInformationFull(
                client_id=f"client-{idx}",
                client_secret=f"secret-{idx}",
                redirect_uris=["http://localhost:8080/callback"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            )
        )


async def _refresh_token(client: httpx.AsyncClient, client_id: str, refresh_token: str) -> httpx.Response:
    return await client.post(
        "/token", data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id}
    )


def _fresh_gateway_app(tmp_path: Path) -> Any:
    cfg = GatewayConfig(
        public_url=PUBLIC_URL,
        server=make_test_server_config(),
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    return create_gateway_app(cfg, GatewayRuntimeOptions(auth_provider=make_provider(tmp_path), client_factories={}))


def _owner_auth_app(tmp_path: Path) -> Any:
    auth = StaticTokenAuthProvider(
        {
            "tok-non-owner": make_owner_token("tok-non-owner", login="intruder", sub="999"),
            "tok-owner": make_owner_token("tok-owner", login="octocat", sub="42"),
        }
    )
    cfg = GatewayConfig(
        public_url=PUBLIC_URL,
        server=make_test_server_config(),
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    return create_gateway_app(
        cfg,
        GatewayRuntimeOptions(auth_provider=auth, client_factories={"blender": lambda: Client(make_upstream_mcp())}),
    )


def _small_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(255, 0, 0)).save(buf, format="JPEG")
    return buf.getvalue()
