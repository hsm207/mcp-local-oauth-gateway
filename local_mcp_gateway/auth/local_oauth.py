"""Pluggable self-contained Local Password OAuth 2.1 provider (stub).

Planned for a follow-up session per ADR-02 and ADR-03:
- Username/password login UI with CSRF-bound session cookies.
- Per-IP rate limiting and exponential backoff on /authorize and /register.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from local_mcp_gateway.auth.github import DEFAULT_STATE_PATH


@dataclass(slots=True)
class LocalOAuthConfig:
    """Configuration for the optional local-password OAuth 2.1 provider."""

    base_url: str
    username: str
    password_hash: str
    state_path: Path = DEFAULT_STATE_PATH


def build_local_oauth_provider(config: LocalOAuthConfig) -> object:
    """Build the self-contained local password OAuth provider (not yet implemented)."""
    raise NotImplementedError("Local password OAuth provider is planned for a follow-up slice.")
