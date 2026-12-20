"""Tests for per-IP DCR rate limiting (core.RateLimiter & RegisterRateLimitMiddleware)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mcp_local_oauth_gateway.core import RateLimiter, RateLimitPolicy
from mcp_local_oauth_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from tests.conftest import HTTP_NOT_FOUND, HTTP_OK, HTTP_TOO_MANY_REQUESTS, open_client

WINDOW_SECONDS = 60.0
BASE_BACKOFF_SECONDS = 2.0
RETRY_BACKOFF_SECONDS = 3.0


def test_rate_limiter_enforces_window_and_exponential_backoff() -> None:
    """Given a 2 req/60s policy, when exceeded, then backoff doubles and resets after window."""
    now = [100.0]
    policy = RateLimitPolicy(
        max_requests=2,
        window_seconds=WINDOW_SECONDS,
        base_backoff_seconds=BASE_BACKOFF_SECONDS,
        max_backoff_seconds=10.0,
    )
    limiter = RateLimiter(policy, clock=lambda: now[0])

    assert (limiter.check("1.2.3.4"), limiter.check("1.2.3.4")) == (None, None)
    assert (limiter.check("1.2.3.4"), limiter.check("1.2.3.4")) == (BASE_BACKOFF_SECONDS, BASE_BACKOFF_SECONDS * 2)
    assert limiter.check("5.6.7.8") is None

    now[0] += WINDOW_SECONDS + 1.0
    assert limiter.check("1.2.3.4") is None


@pytest.mark.asyncio
async def test_register_rate_limit_middleware_returns_429_with_retry_after() -> None:
    """Given POST /register hits limit, when next request arrives, then middleware returns 429."""
    events: list[tuple[str, int]] = []
    app = _rate_limited_app(events)
    headers = {"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}

    async with open_client(app) as client:
        first = await client.post("/register", headers=headers)
        second = await client.post("/register", headers=headers)

    assert first.status_code == HTTP_OK
    assert second.status_code == HTTP_TOO_MANY_REQUESTS
    assert second.headers["Retry-After"] == str(int(RETRY_BACKOFF_SECONDS))
    assert events == [("203.0.113.9", int(RETRY_BACKOFF_SECONDS))]


@pytest.mark.asyncio
async def test_rate_limit_middleware_ignores_non_register_routes() -> None:
    """Given a rate-limited /register route, when GET /healthz is called, then it is not throttled."""
    async with open_client(_rate_limited_app([])) as client:
        resp = await client.get("/healthz")

    assert resp.status_code == HTTP_NOT_FOUND


@pytest.mark.asyncio
async def test_rate_limit_middleware_defaults_client_ip_to_unknown() -> None:
    """Given no forwarded header and no client tuple, when rate-limited, then callback receives unknown."""
    seen: list[str] = []
    mw = RegisterRateLimitMiddleware(
        _ok_asgi, limiter=RateLimiter(RateLimitPolicy(max_requests=0)), on_rate_limited=lambda ip, _r: seen.append(ip)
    )

    scope = {"type": "http", "method": "POST", "path": "/register", "headers": []}
    await mw(scope, None, _noop_send)  # type: ignore[arg-type]

    assert seen == ["unknown"]


def _rate_limited_app(events: list[tuple[str, int]]) -> Starlette:
    app = Starlette(routes=[Route("/register", endpoint=_register_ok, methods=["POST"])])
    policy = RateLimitPolicy(max_requests=1, window_seconds=WINDOW_SECONDS, base_backoff_seconds=RETRY_BACKOFF_SECONDS)
    app.add_middleware(
        RegisterRateLimitMiddleware,
        limiter=RateLimiter(policy),
        on_rate_limited=lambda ip, retry: events.append((ip, retry)),
    )
    return app


async def _register_ok(_request: Request) -> JSONResponse:
    return JSONResponse({"ok": True}, status_code=HTTP_OK)


async def _ok_asgi(_scope: object, _r: object, send: object) -> None:
    await send({"type": "http.response.start", "status": HTTP_OK, "headers": []})  # type: ignore[operator]


async def _noop_send(_m: object) -> None:
    return None
