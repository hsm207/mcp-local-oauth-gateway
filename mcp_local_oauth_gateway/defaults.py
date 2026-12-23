"""Shared, framework-free gateway defaults and security allowlist constants.

Clean Architecture leaf module: depends only on the Python standard library
and ``mcp_local_oauth_gateway.core`` so adapters never import concrete providers
just to read default values.
"""

from __future__ import annotations

from pathlib import Path

from mcp_local_oauth_gateway.core import RedirectUriRule

__all__ = [
    "DEFAULT_ALLOWED_REDIRECT_RULES",
    "DEFAULT_ARTIFACT_TTL_SECONDS",
    "DEFAULT_DCR_RATE_LIMIT_PER_MIN",
    "DEFAULT_DCR_RATE_WINDOW_SECONDS",
    "DEFAULT_MAX_ARTIFACTS",
    "DEFAULT_MAX_CLIENTS",
    "DEFAULT_MEDIA_THRESHOLD_BYTES",
    "DEFAULT_READINESS_TIMEOUT_SECONDS",
    "DEFAULT_STATE_PATH",
]

DEFAULT_STATE_PATH = Path.home() / ".local-mcp-gateway" / "state.json"
DEFAULT_MAX_CLIENTS = 20
DEFAULT_DCR_RATE_LIMIT_PER_MIN = 10
DEFAULT_DCR_RATE_WINDOW_SECONDS = 60.0
DEFAULT_MEDIA_THRESHOLD_BYTES = 250 * 1024  # 250 KB
DEFAULT_ARTIFACT_TTL_SECONDS = 300
DEFAULT_MAX_ARTIFACTS = 32
DEFAULT_READINESS_TIMEOUT_SECONDS = 10.0

DEFAULT_ALLOWED_REDIRECT_RULES: tuple[RedirectUriRule, ...] = (
    RedirectUriRule(scheme="http", host="localhost", min_port=1, max_port=65535),
    RedirectUriRule(scheme="http", host="127.0.0.1", min_port=1, max_port=65535),
    RedirectUriRule(scheme="https", host="oauth-redirect.googleusercontent.com"),
    RedirectUriRule(scheme="https", host="oauth-redirect-sandbox.googleusercontent.com"),
    RedirectUriRule(scheme="https", host="oauth-redirect-test.googleusercontent.com"),
    RedirectUriRule(scheme="https", host="agent.meta.ai"),
    RedirectUriRule(scheme="https", host="chatgpt.com"),
)
