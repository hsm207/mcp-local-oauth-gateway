"""Subprocess launcher for the Tier 3-local application test.

Stubs ONLY external outbound GitHub OAuth endpoints (github.com / api.github.com)
so no live network or GitHub credentials are needed, then executes the real
local_mcp_gateway.cli.main() entrypoint completely unmodified.
"""

from __future__ import annotations

import sys
from typing import Any

import httpx2

from local_mcp_gateway import cli


def _install_external_github_boundary() -> None:
    original_send = httpx2.AsyncClient.send
    counter = {"n": 0}

    async def fake_send(self: Any, request: Any, **kwargs: Any) -> Any:
        host = request.url.host
        if host == "github.com" and request.url.path == "/login/oauth/access_token":
            counter["n"] += 1
            n = counter["n"]
            return httpx2.Response(
                200,
                json={
                    "access_token": f"ghu_e2e_access_{n}",
                    "refresh_token": f"ghr_e2e_refresh_{n}",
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

    httpx2.AsyncClient.send = fake_send  # type: ignore[method-assign]


if __name__ == "__main__":
    _install_external_github_boundary()
    cli.main(sys.argv[1:])
