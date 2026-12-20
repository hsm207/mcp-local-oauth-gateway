"""Single-owner ASGI middleware adapter delegating decisions to core.OwnerPolicy.

Enforces strict single-owner isolation on protected MCP endpoints (/mcp):
- Missing or invalid Bearer token -> 401 Unauthorized.
- Valid token whose identity does not match the allowed owner -> 403 Forbidden.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp_local_oauth_gateway.core import OwnerPolicy


@dataclass(frozen=True, slots=True)
class OwnerAuthzOptions:
    """Optional configuration for ``OwnerOnlyMiddleware``."""

    protected_paths: tuple[str, ...] = ("/mcp",)
    on_auth_failure: Callable[[int, str], None] | None = None


class OwnerOnlyMiddleware:
    """ASGI adapter enforcing OwnerPolicy on protected MCP routes."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_owners: Iterable[str],
        options: OwnerAuthzOptions | None = None,
    ) -> None:
        opts = options if options is not None else OwnerAuthzOptions()
        self.app = app
        self.policy = OwnerPolicy.from_iterable(allowed_owners)
        self.protected_paths = opts.protected_paths
        self._on_auth_failure = opts.on_auth_failure

    def _is_protected(self, path: str) -> bool:
        return any(path == p or path.startswith(p + "/") for p in self.protected_paths)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._is_protected(scope.get("path", "")):
            await self.app(scope, receive, send)
            return

        user = scope.get("user")
        access_token = getattr(user, "access_token", None) if user is not None else None
        is_authenticated = bool(getattr(user, "is_authenticated", False)) if user is not None else False

        if not is_authenticated or access_token is None:
            if self._on_auth_failure is not None:
                self._on_auth_failure(401, "unauthenticated")
            response = JSONResponse(
                {"error": "unauthorized", "error_description": "Authentication required."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
            )
            await response(scope, receive, send)
            return

        claims = getattr(access_token, "claims", None)
        if not self.policy.is_allowed(claims if isinstance(claims, dict) else {}):
            if self._on_auth_failure is not None:
                self._on_auth_failure(403, "owner_mismatch")
            response = JSONResponse(
                {
                    "error": "forbidden",
                    "error_description": "Authenticated identity is not authorized for this gateway.",
                },
                status_code=403,
            )
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)
