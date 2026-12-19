"""Tests for per-IP DCR rate limiting (core.RateLimiter & RegisterRateLimitMiddleware)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from local_mcp_gateway.core import RateLimiter, RateLimitPolicy
from local_mcp_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from tests.conftest import HTTP_NOT_FOUND, HTTP_OK, HTTP_TOO_MANY_REQUESTS, open_client


def test_rate_limiter_enforces_window_and_exponential_backoff() -> None:
    """Given a 2 req/60s policy, when exceeded, then backoff doubles and resets after window."""
    now = [100.0]
    limiter = RateLimiter(
        RateLimitPolicy(max_requests=2, window_seconds=60.0, base_backoff_seconds=2.0, max_backoff_seconds=10.0),
        clock=lambda: now[0],
    )

    assert limiter.check("1.2.3.4") is None
    assert limiter.check("1.2.3.4") is None
    assert limiter.check("1.2.3.4") == 2.0
    assert limiter.check("1.2.3.4") == 4.0
    assert limiter.check("5.6.7.8") is None

    now[0] = 161.0
    assert limiter.check("1.2.3.4") is None


@pytest.mark.asyncio
async def test_register_rate_limit_middleware_returns_429_with_retry_after() -> None:
    """Given POST /register hits limit, when next request arrives, then middleware returns 429."""
    events: list[tuple[str, int]] = []

    async def _register(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True}, status_code=HTTP_OK)

    app = Starlette(routes=[Route("/register", endpoint=_register, methods=["POST"])])
    app.add_middleware(
        RegisterRateLimitMiddleware,
        limiter=RateLimiter(RateLimitPolicy(max_requests=1, window_seconds=60.0, base_backoff_seconds=3.0)),
        on_rate_limited=lambda ip, retry: events.append((ip, retry)),
    )

    async with open_client(app) as client:
        first = await client.post("/register", headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
        second = await client.post("/register", headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"})
        ignored = await client.get("/healthz")

    assert first.status_code == HTTP_OK
    assert second.status_code == HTTP_TOO_MANY_REQUESTS
    assert second.headers["Retry-After"] == "3"
    assert events == [("203.0.113.9", 3)]
    assert ignored.status_code == HTTP_NOT_FOUND


@pytest.mark.asyncio
async def test_rate_limit_middleware_defaults_client_ip_to_unknown() -> None:
    """Given no forwarded header and no client tuple, when rate-limited, then callback receives unknown."""
    seen: list[str] = []

    async def _ok(_scope: object, _r: object, send: object) -> None:
        await send({"type": "http.response.start", "status": HTTP_OK, "headers": []})  # type: ignore[operator]

    async def _noop_send(_m: object) -> None:
        return None

    mw = RegisterRateLimitMiddleware(
        _ok, limiter=RateLimiter(RateLimitPolicy(max_requests=0)), on_rate_limited=lambda ip, _r: seen.append(ip)
    )
    await mw({"type": "http", "method": "POST", "path": "/register", "headers": []}, None, _noop_send)  # type: ignore[arg-type]

    assert seen == ["unknown"]
