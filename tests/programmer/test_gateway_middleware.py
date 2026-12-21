"""Programmer tests for gateway assembly and middleware without optional callbacks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from fastmcp.client.transports import StdioTransport, StreamableHttpTransport

from mcp_local_oauth_gateway.core import RateLimiter, RateLimitPolicy
from mcp_local_oauth_gateway.gateway import (
    GatewayConfig,
    GatewayRuntimeOptions,
    create_gateway_app,
    make_http_client_factory,
    make_stdio_client_factory,
)
from mcp_local_oauth_gateway.middleware.authz import OwnerOnlyMiddleware
from mcp_local_oauth_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from mcp_local_oauth_gateway.supervisor import StdioServerConfig, StreamableHttpServerConfig
from tests.conftest import (
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    PUBLIC_URL,
    open_client,
)


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, enable_media_compression=False)
    app = create_gateway_app(cfg, GatewayRuntimeOptions(client_factories={}))

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_OK
    assert resp.json() == {"status": "ok", "backends": {}}


@pytest.mark.asyncio
async def test_authz_middleware_returns_401_without_callback() -> None:
    """Given no callback wired, when an unauthenticated request hits /mcp, then 401 is returned."""
    app = Starlette(routes=[Route("/mcp", endpoint=_ok, methods=["POST"])])
    app.add_middleware(OwnerOnlyMiddleware, allowed_owners=("octocat",))

    async with open_client(app) as client:
        resp = await client.post("/mcp")

    assert resp.status_code == HTTP_UNAUTHORIZED


@pytest.mark.asyncio
async def test_authz_middleware_returns_403_for_non_owner_without_callback() -> None:
    """Given no callback wired, when a non-Owner hits /mcp, then 403 is returned."""
    statuses: list[int] = []
    user = SimpleNamespace(is_authenticated=True, access_token=SimpleNamespace(claims={"login": "stranger"}))

    await OwnerOnlyMiddleware(_ok, allowed_owners=("octocat",))(
        {"type": "http", "path": "/mcp", "user": user},
        None,
        _status_sender(statuses),  # type: ignore[arg-type]
    )

    assert statuses == [HTTP_FORBIDDEN]


@pytest.mark.asyncio
async def test_rate_limit_middleware_returns_429_without_callback() -> None:
    """Given no callback wired, when POST /register exceeds limit, then 429 is returned."""
    app = Starlette(routes=[Route("/register", endpoint=_ok, methods=["POST"])])
    app.add_middleware(RegisterRateLimitMiddleware, limiter=RateLimiter(RateLimitPolicy(max_requests=1)))

    async with open_client(app) as client:
        await client.post("/register")
        resp = await client.post("/register")

    assert resp.status_code == HTTP_TOO_MANY_REQUESTS


def test_make_stdio_client_factory_builds_stdio_transport() -> None:
    """Given a stdio server config, when factory runs, then a StdioTransport client is built."""
    client = make_stdio_client_factory(StdioServerConfig(name="local", command="echo"))()

    assert isinstance(client.transport, StdioTransport)


def test_make_http_client_factory_builds_streamable_http_transport() -> None:
    """Given an HTTP server config, when factory runs, then StreamableHttpTransport carries url and headers."""
    http_cfg = StreamableHttpServerConfig(name="web", url="http://127.0.0.1:8931/mcp", headers={"Authorization": "t"})

    client = make_http_client_factory(http_cfg)()

    assert isinstance(client.transport, StreamableHttpTransport)
    assert (str(client.transport.url), client.transport.headers) == (http_cfg.url, http_cfg.headers)


@pytest.mark.asyncio
async def test_gateway_healthz_reports_unreachable_http_upstream() -> None:
    """Given an unreachable loopback HTTP upstream, when GET /healthz runs, then 503 reports backend error."""
    cfg = GatewayConfig(
        public_url=PUBLIC_URL,
        servers=(StreamableHttpServerConfig(name="web", url="http://127.0.0.1:1/mcp"),),
    )
    app = create_gateway_app(cfg, GatewayRuntimeOptions(readiness_timeout_seconds=0.5))

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_SERVICE_UNAVAILABLE
    assert resp.json()["backends"]["web"]["status"] == "error"


async def _ok(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def _status_sender(statuses: list[int]) -> object:
    async def _send(msg: dict[str, object]) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(int(msg["status"]))  # type: ignore[arg-type]

    return _send
