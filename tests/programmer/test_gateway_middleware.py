"""Programmer tests for gateway assembly and middleware without optional callbacks."""

from __future__ import annotations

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


@pytest.mark.asyncio
async def test_gateway_without_auth_or_compression_serves_healthz() -> None:
    """Given compression disabled and no auth, when GET /healthz runs, then it returns 200 ok."""
    cfg = GatewayConfig(public_url=PUBLIC_URL, enable_media_compression=False)
    app = create_gateway_app(cfg, GatewayRuntimeOptions(client_factories={}))
    async with open_client(app) as client:
        resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "backends": {}}


def _status_sender(statuses: list[int]) -> object:
    async def _send(msg: dict[str, object]) -> None:
        if msg["type"] == "http.response.start":
            statuses.append(int(msg["status"]))  # type: ignore[arg-type]

    return _send


@pytest.mark.asyncio
async def test_authz_and_rate_limit_without_callbacks() -> None:
    """Given no callbacks wired, when authz/rate-limit reject, then 401/403/429 still fire."""
    from types import SimpleNamespace

    async def _ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(
        routes=[
            Route("/mcp", endpoint=_ok, methods=["POST"]),
            Route("/register", endpoint=_ok, methods=["POST"]),
        ]
    )
    app.add_middleware(OwnerOnlyMiddleware, allowed_owners=("octocat",))
    app.add_middleware(RegisterRateLimitMiddleware, limiter=RateLimiter(RateLimitPolicy(max_requests=1)))

    async with open_client(app) as client:
        unauth = await client.post("/mcp")
        reg = await client.post("/register")
        reg_429 = await client.post("/register")
    statuses: list[int] = []
    user = SimpleNamespace(is_authenticated=True, access_token=SimpleNamespace(claims={"login": "stranger"}))
    await OwnerOnlyMiddleware(_ok, allowed_owners=("octocat",))(
        {"type": "http", "path": "/mcp", "user": user},
        None,
        _status_sender(statuses),  # type: ignore[arg-type]
    )

    assert (unauth.status_code, reg.status_code, reg_429.status_code) == (401, 200, 429)
    assert statuses == [403]
