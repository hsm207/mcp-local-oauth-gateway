"""Tier 1 Unit & Security Test Suite (pytest + httpx ASGI, no live network).

Verifies spec-v1.4.txt Tier 1 exit criteria and regression tests using only
public FastMCP/gateway endpoints (zero private FastMCP imports or attributes).
"""

from __future__ import annotations

import asyncio
import io
import logging
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import Client
from fastmcp.server.middleware import MiddlewareContext
from mcp.shared.auth import OAuthClientInformationFull
from mcp.types import CallToolResult, ImageContent
from PIL import Image

from local_mcp_gateway import cli
from local_mcp_gateway.auth.github import HardenedGitHubProvider
from local_mcp_gateway.auth.storage import FernetCodec, InMemoryStore, normalize_fernet_key
from local_mcp_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app, create_gateway_server
from local_mcp_gateway.middleware.media import MediaCompressionMiddleware, MediaCompressionPolicy, compress_image_bytes
from local_mcp_gateway.supervisor import StdioServerConfig, SubprocessSupervisor, load_mcp_servers_config
from tests.conftest import (
    HTTP_BAD_REQUEST,
    HTTP_CREATED,
    HTTP_FORBIDDEN,
    HTTP_FOUND,
    HTTP_OK,
    HTTP_SEE_OTHER,
    HTTP_TEMPORARY_REDIRECT,
    HTTP_UNAUTHORIZED,
    HTTP_UNPROCESSABLE,
)
from tests.conftest import (
    PUBLIC_URL,
    StaticTokenAuthProvider,
    make_owner_token,
    make_provider,
    make_upstream_mcp,
    open_client,
)
from tests.conftest import pkce_pair as _pkce_pair


@pytest.fixture
def gateway_app(tmp_path: Path, provider: HardenedGitHubProvider) -> Any:
    """Given a temporary state path and provider, when requested, then return a configured gateway ASGI app."""
    config = GatewayConfig(
        public_url=PUBLIC_URL,
        allowed_owners=["octocat"],
        state_path=tmp_path / "state.json",
    )
    return create_gateway_app(
        config,
        GatewayRuntimeOptions(
            auth_provider=provider,
            client_factories={"blender": lambda: Client(make_upstream_mcp())},
        ),
    )


def _patch_github_http(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Intercept outbound HTTP requests to GitHub OAuth endpoints only (no FastMCP internals)."""
    import httpx2

    original_send = httpx2.AsyncClient.send
    issued_refresh_tokens: list[str] = []

    async def fake_send(self: Any, request: Any, **kwargs: Any) -> Any:
        host = request.url.host
        if host == "github.com" and request.url.path == "/login/oauth/access_token":
            n = len(issued_refresh_tokens) + 1
            refresh = f"ghr_test_refresh_{n}"
            issued_refresh_tokens.append(refresh)
            return httpx2.Response(
                200,
                json={
                    "access_token": f"ghu_test_access_{n}",
                    "refresh_token": refresh,
                    "expires_in": 3600,
                    "refresh_token_expires_in": 7200,
                    "token_type": "bearer",
                    "scope": "read:user",
                },
            )
        if host == "api.github.com" and request.url.path == "/user":
            return httpx2.Response(200, json={"id": 42, "login": "octocat", "name": "Octo Cat"})
        if host == "api.github.com" and request.url.path == "/user/repos":
            return httpx2.Response(200, json=[], headers={"X-OAuth-Scopes": "read:user"})
        return await original_send(self, request, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "send", fake_send)
    return issued_refresh_tokens


async def _register_and_login(
    client: httpx.AsyncClient,
    redirect_uri: str = "https://gemini.google.com/oauth/callback",
) -> tuple[str, str]:
    """Run public DCR + PKCE authorization_code flow; return (client_id, refresh_token)."""
    reg = await client.post(
        "/register",
        json={
            "client_name": "PKCE Test Client",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "read:user",
        },
    )
    assert reg.status_code in (HTTP_OK, HTTP_CREATED)
    client_id = reg.json()["client_id"]
    verifier, challenge = _pkce_pair()

    auth_resp = await client.get(
        "/authorize",
        params={
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "read:user",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "client-state-1",
        },
        follow_redirects=False,
    )
    assert auth_resp.status_code in (HTTP_FOUND, HTTP_SEE_OTHER, HTTP_TEMPORARY_REDIRECT)
    gh_state = parse_qs(urlsplit(auth_resp.headers["location"]).query)["state"][0]

    cb_resp = await client.get(
        "/auth/callback",
        params={"code": "gh-auth-code", "state": gh_state},
        follow_redirects=False,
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
    tokens = tok_resp.json()
    assert tokens.get("refresh_token")
    return client_id, tokens["refresh_token"]


@pytest.mark.asyncio
async def test_well_known_oauth_discovery(gateway_app: Any) -> None:
    """Given the gateway app, when requesting OAuth metadata discovery, then endpoints are advertised."""
    async with open_client(gateway_app) as client:
        resp = await client.get("/.well-known/oauth-authorization-server")
        assert resp.status_code == HTTP_OK
        data = resp.json()
        assert data["issuer"].startswith(PUBLIC_URL)
        assert data["authorization_endpoint"].startswith(PUBLIC_URL)
        assert data["token_endpoint"].startswith(PUBLIC_URL)
        assert data["registration_endpoint"].startswith(PUBLIC_URL)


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
        resp = await client.post(
            "/register",
            json={
                "client_name": "Evil Client",
                "redirect_uris": [bad_uri],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert resp.status_code in (HTTP_BAD_REQUEST, HTTP_UNPROCESSABLE)


@pytest.mark.asyncio
async def test_dcr_allowed_redirect_uri_succeeds(gateway_app: Any) -> None:
    """Given an allowlisted loopback redirect URI, when POST /register runs, then a client_id is issued."""
    async with open_client(gateway_app) as client:
        resp = await client.post(
            "/register",
            json={
                "client_name": "Gemini Connector",
                "redirect_uris": ["https://gemini.google.com/oauth/callback"],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert resp.status_code in (HTTP_OK, HTTP_CREATED)
        assert resp.json()["client_id"]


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


@pytest.mark.asyncio
async def test_dcr_max_clients_lru_eviction(tmp_path: Path) -> None:
    """Given max_clients=3, when registering 4 clients, then oldest client is evicted."""
    small_provider = make_provider(tmp_path, max_clients=3)

    await _register_clients(small_provider, 4)

    assert await small_provider.get_client("client-0") is None
    assert await small_provider.get_client("client-1") is not None
    assert await small_provider.get_client("client-2") is not None
    assert await small_provider.get_client("client-3") is not None


@pytest.mark.asyncio
async def test_refresh_token_rotates_and_rejects_reuse(gateway_app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a valid refresh token, when rotated, then a new token is issued and the old one is rejected."""
    _patch_github_http(monkeypatch)
    async with open_client(gateway_app) as client:
        client_id, rt1 = await _register_and_login(client)

        rotated = await client.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id},
        )
        assert rotated.status_code == HTTP_OK, rotated.text
        rt2 = rotated.json()["refresh_token"]
        assert rt2 and rt2 != rt1

        reused = await client.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id},
        )
        assert reused.status_code in (HTTP_BAD_REQUEST, HTTP_UNAUTHORIZED)


@pytest.mark.asyncio
async def test_rotated_refresh_token_survives_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a rotated refresh token, when restarting the gateway with state.json, then the token stays valid."""
    _patch_github_http(monkeypatch)
    state_path = tmp_path / "state.json"

    def _new_app() -> Any:
        cfg = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=["octocat"], state_path=state_path)
        return create_gateway_app(
            cfg,
            GatewayRuntimeOptions(auth_provider=make_provider(tmp_path), client_factories={}),
        )

    async with open_client(_new_app()) as client1:
        client_id, rt1 = await _register_and_login(client1)
    assert b"ghr_test_refresh_1" not in state_path.read_bytes()

    async with open_client(_new_app()) as client2:
        resp = await client2.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": rt1, "client_id": client_id},
        )
        assert resp.status_code == HTTP_OK, resp.text
        rt2 = resp.json()["refresh_token"]
        assert rt2 and rt2 != rt1

    async with open_client(_new_app()) as client3:
        resp2 = await client3.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": rt2, "client_id": client_id},
        )
        assert resp2.status_code == HTTP_OK, resp2.text


@pytest.mark.asyncio
@pytest.mark.parametrize("token,expected_status", [("tok-non-owner", HTTP_FORBIDDEN), ("tok-owner", HTTP_OK)])
async def test_mcp_enforces_single_owner_authorization(tmp_path: Path, token: str, expected_status: int) -> None:
    """Given an authenticated token, when calling /mcp, then only the configured Owner receives 200."""
    auth = StaticTokenAuthProvider(
        {
            "tok-non-owner": make_owner_token("tok-non-owner", login="intruder", sub="999"),
            "tok-owner": make_owner_token("tok-owner", login="octocat", sub="42"),
        }
    )
    config = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=["octocat"], state_path=tmp_path / "state.json")
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(auth_provider=auth, client_factories={"blender": lambda: Client(make_upstream_mcp())}),
    )

    async with open_client(app) as client:
        resp = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"},
        )

    assert resp.status_code == expected_status


@pytest.mark.asyncio
async def test_proxy_aggregates_namespaced_tools_and_forwards_calls(tmp_path: Path) -> None:
    """Given a namespaced upstream server, when listing and calling a tool, then the proxy forwards it."""
    config = GatewayConfig(public_url=PUBLIC_URL, state_path=tmp_path / "state.json")
    gateway = create_gateway_server(
        config,
        GatewayRuntimeOptions(client_factories={"blender": lambda: Client(make_upstream_mcp())}),
    )
    async with Client(gateway) as client:
        assert "blender_ping" in [t.name for t in await client.list_tools()]
        result = await client.call_tool("blender_ping", {"message": "hello"})
        assert "".join(getattr(c, "text", "") for c in result.content) == "pong:hello"


def test_fernet_codec_normalizes_short_passphrase_round_trip() -> None:
    """Given a short passphrase, when encrypting and decrypting, then the original snapshot returns."""
    codec = FernetCodec(normalize_fernet_key("short-passphrase"))

    blob = codec.encode({"a": {"k": {"value": {"v": 1}}}})

    assert codec.decode(blob)["a"]["k"]["value"]["v"] == 1


@pytest.mark.asyncio
async def test_in_memory_store_expires_entries_via_injected_clock() -> None:
    """Given an injected clock, when advancing past TTL, then stored entries expire cleanly."""
    now = [100.0]
    store = InMemoryStore(clock=lambda: now[0])
    await store.put("k1", {"v": 1}, ttl=10.0)

    now[0] = 111.0

    assert await store.get("k1") is None
    assert await store.ttl("k1") == (None, None)


def test_compress_image_bytes_returns_honest_mime_type() -> None:
    """Given small JPEG or non-image bytes, when checking compression, then honest MIME type is returned."""
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color=(255, 0, 0)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()
    assert compress_image_bytes(jpeg_bytes, MediaCompressionPolicy(threshold_bytes=100_000)) == (
        jpeg_bytes,
        "image/jpeg",
    )
    assert compress_image_bytes(b"not-an-image", MediaCompressionPolicy(threshold_bytes=100_000)) == (
        b"not-an-image",
        None,
    )


@pytest.mark.asyncio
async def test_media_middleware_logs_warning_on_invalid_base64(caplog: pytest.LogCaptureFixture) -> None:
    """Given invalid base64 image data, when on_call_tool runs, then a warning is logged and payload passes through."""
    middleware = MediaCompressionMiddleware(policy=MediaCompressionPolicy(threshold_bytes=10))
    bad_result = CallToolResult(content=[ImageContent(type="image", data="!!!not-base64!!!", mimeType="image/png")])

    async def _next(_ctx: Any) -> CallToolResult:
        return bad_result

    with caplog.at_level(logging.WARNING, logger="local_mcp_gateway.middleware.media"):
        out = await middleware.on_call_tool(MiddlewareContext(message=object()), _next)

    assert out is bad_result
    assert any("invalid base64" in r.getMessage().lower() for r in caplog.records)


@pytest.mark.parametrize("auth_mode", ["local"])
def test_cli_fails_fast_for_unsupported_auth_mode(auth_mode: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Given an unsupported --auth value, when parsing CLI arguments, then CLI exits immediately."""
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(
            ["--public-url", PUBLIC_URL, "--config", "mcp.json", "--owner", "octocat", "--auth", auth_mode]
        )
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_pyproject_drops_pyjwt_and_keeps_httpx_dev_only() -> None:
    """Given pyproject.toml, when inspecting dependencies, then pyjwt is absent and httpx is dev-only."""
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    deps = " ".join(data["project"]["dependencies"]).lower()
    dev_deps = " ".join(data["project"]["optional-dependencies"]["dev"]).lower()
    assert "pyjwt" not in deps
    assert "httpx" not in deps
    assert "httpx" in dev_deps


def test_load_mcp_servers_config_parses_backoff_settings(tmp_path: Path) -> None:
    """Given a valid mcpServers JSON file, when loaded, then restart and backoff settings match."""
    cfg_path = tmp_path / "mcp.json"
    cfg_path.write_text(
        '{"mcpServers":{"demo":{"command":"echo","args":["hi"],"max_restarts":2,"initial_backoff_seconds":0.1,"max_backoff_seconds":1.0}}}',
        encoding="utf-8",
    )

    servers = load_mcp_servers_config(cfg_path)

    assert (servers[0].max_restarts, servers[0].initial_backoff_seconds, servers[0].max_backoff_seconds) == (
        2,
        0.1,
        1.0,
    )


@pytest.mark.asyncio
async def test_supervisor_restarts_with_bounded_exponential_backoff() -> None:
    """Given a crashing process with max_restarts=2, when supervised, then backoff doubles and stops."""
    cfg = StdioServerConfig(
        name="demo", command="echo", args=("hi",), max_restarts=2, initial_backoff_seconds=0.1, max_backoff_seconds=1.0
    )
    events: list[tuple[str, str]] = []
    supervisor = SubprocessSupervisor([cfg], on_event=lambda name, ev, _d: events.append((name, ev)))

    class FakeProc:
        def __init__(self, pid: int, code: int) -> None:
            self.pid, self._code = pid, code

        async def wait(self) -> int:
            return self._code

    pids, sleeps = iter([101, 102, 103]), []

    async def fake_spawn(_cfg: StdioServerConfig) -> Any:
        return FakeProc(next(pids), 1)

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    restarts = await supervisor.supervise("demo", fake_spawn, sleep_fn=fake_sleep)

    assert restarts == 2
    assert sleeps == [0.1, 0.2]
    assert [e for _, e in events] == ["spawn", "crash", "restart", "spawn", "crash", "restart", "spawn", "crash"]
