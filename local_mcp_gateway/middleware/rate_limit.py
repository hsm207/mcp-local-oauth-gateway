"""Per-IP rate-limiting ASGI middleware for unauthenticated DCR (POST /register)."""

from __future__ import annotations

import math
from collections.abc import Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from local_mcp_gateway.core import RateLimiter, RateLimitPolicy

__all__ = ["RegisterRateLimitMiddleware"]


class RegisterRateLimitMiddleware:
    """ASGI adapter delegating POST /register throttling to core.RateLimiter."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        limiter: RateLimiter | None = None,
        policy: RateLimitPolicy | None = None,
        on_rate_limited: Callable[[str, int], None] | None = None,
    ) -> None:
        self.app = app
        self.limiter = limiter if limiter is not None else RateLimiter(policy)
        self._on_rate_limited = on_rate_limited

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope.get("method") != "POST" or scope.get("path") != "/register":
            await self.app(scope, receive, send)
            return

        client_ip = _extract_client_ip(scope)
        retry_after = self.limiter.check(client_ip)
        if retry_after is None:
            await self.app(scope, receive, send)
            return

        retry_seconds = max(1, math.ceil(retry_after))
        if self._on_rate_limited is not None:
            self._on_rate_limited(client_ip, retry_seconds)
        response = JSONResponse(
            {
                "error": "rate_limited",
                "error_description": "Too many client registration requests. Retry later.",
            },
            status_code=429,
            headers={"Retry-After": str(retry_seconds)},
        )
        await response(scope, receive, send)


def _extract_client_ip(scope: Scope) -> str:
    for raw_k, raw_v in scope.get("headers", ()):
        if raw_k.lower() == b"x-forwarded-for" and raw_v:
            return raw_v.decode("latin-1").split(",")[0].strip()
    client = scope.get("client")
    if client:
        return str(client[0])
    return "unknown"
