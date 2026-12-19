"""Programmer tests for gateway assembly and middleware without optional callbacks."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from local_mcp_gateway.core import RateLimiter, RateLimitPolicy
from local_mcp_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from local_mcp_gateway.middleware.authz import OwnerOnlyMiddleware
from local_mcp_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from tests.conftest import PUBLIC_URL, open_client

HTTP_OK = 200
HTTP_UNAUTHORIZED = 401
HTTP_FORBIDDEN = 403
HTTP_TOO_MANY_REQUESTS = 429


async def _ok(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, enable_media_compression=False)
    app = create_gateway_app(cfg, GatewayRuntimeOptions(client_factories={}))

    async with open_client(app) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_OK
    assert resp.json() == {"status": "ok", "backends": {}}


def _status_sender(statuses: list[int]) -> object:
    async def _send(msg: dict[str, object]) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(int(msg["status"]))  # type: ignore[arg-type]

    return _send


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
