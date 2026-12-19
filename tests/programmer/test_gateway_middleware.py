"""Programmer tests for gateway assembly and middleware without optional callbacks."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from local_mcp_gateway.gateway import GatewayConfig, create_gateway_app
from local_mcp_gateway.middleware.authz import OwnerOnlyMiddleware
from local_mcp_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from tests.conftest import PUBLIC_URL, open_client


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, enable_media_compression=False)
    app = create_gateway_app(cfg, client_factories={})
    async with open_client(app) as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "backends": {}}


@pytest.mark.asyncio
async def test_authz_and_rate_limit_without_callbacks() -> None:
    """Given no callbacks wired, when authz/rate-limit run, then unauthenticated /mcp returns 401."""

    async def _ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/mcp", endpoint=_ok, methods=["POST"]),
            Route("/register", endpoint=_ok, methods=["POST"]),
        ]
    )
    app.add_middleware(OwnerOnlyMiddleware, allowed_owners=("octocat",))
    app.add_middleware(RegisterRateLimitMiddleware)
    async with open_client(app) as client:
        unauth = await client.post("/mcp")
        reg = await client.post("/register")
    assert unauth.status_code == 401
    assert reg.status_code == 200
