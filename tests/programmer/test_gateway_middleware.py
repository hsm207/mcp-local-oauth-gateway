"""Programmer tests for gateway assembly and middleware without optional callbacks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastmcp.client.transports import StreamableHttpTransport
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_local_oauth_gateway.core import RateLimiter, RateLimitPolicy
from mcp_local_oauth_gateway.gateway import (
    GatewayConfig,
    GatewayRuntimeOptions,
    create_gateway_app,
    make_http_client_factory,
    make_stateful_client_factory,
)
from mcp_local_oauth_gateway.middleware.authz import OwnerOnlyMiddleware
from mcp_local_oauth_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from mcp_local_oauth_gateway.supervisor import StreamableHttpServerConfig
from tests.conftest import (
    HTTP_FORBIDDEN,
    HTTP_OK,
    HTTP_SERVICE_UNAVAILABLE,
    HTTP_TOO_MANY_REQUESTS,
    HTTP_UNAUTHORIZED,
    PUBLIC_URL,
    make_test_server_config,
    open_client,
)


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, server=make_test_server_config(), enable_media_compression=False)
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


def test_make_http_client_factory_builds_streamable_http_transport() -> None:
    """Given an HTTP server config, when factory runs, then StreamableHttpTransport carries url and headers."""
    http_cfg = StreamableHttpServerConfig(
        name="web", url="http://127.0.0.1:8931/mcp", stateful=False, headers={"Authorization": "t"}
    )

    client = make_http_client_factory(http_cfg)()

    assert isinstance(client.transport, StreamableHttpTransport)
    assert (str(client.transport.url), client.transport.headers) == (http_cfg.url, http_cfg.headers)


@pytest.mark.asyncio
async def test_gateway_healthz_reports_unreachable_http_upstream() -> None:
    """Given an unreachable loopback HTTP upstream, when GET /healthz runs, then 503 reports backend error."""
    cfg = GatewayConfig(
        public_url=PUBLIC_URL,
        server=StreamableHttpServerConfig(name="web", url="http://127.0.0.1:1/mcp", stateful=False),
    )
    app = create_gateway_app(cfg, GatewayRuntimeOptions(readiness_timeout_seconds=0.5))

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_SERVICE_UNAVAILABLE
    assert resp.json()["backends"]["web"]["status"] == "error"


@pytest.mark.parametrize("stateful", [True, False])
def test_gateway_config_derives_stateless_http_from_server(stateful: bool) -> None:
    """Given a server stateful setting, when config is built, then stateless_http is its inverse."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, server=make_test_server_config(stateful=stateful))

    assert cfg.stateless_http is (not stateful)


def test_make_stateful_client_factory_builds_for_both_transports() -> None:
    """Given stdio and HTTP server configs, when building stateful factories, then both are callable."""
    stdio = make_test_server_config(name="s", stateful=True)
    http = StreamableHttpServerConfig(name="h", url="http://127.0.0.1:8931/mcp", stateful=True)

    assert all(callable(make_stateful_client_factory(cfg)) for cfg in (stdio, http))


async def _ok(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


def _status_sender(statuses: list[int]) -> object:
    async def _send(msg: dict[str, object]) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(int(msg["status"]))  # type: ignore[arg-type]

    return _send
