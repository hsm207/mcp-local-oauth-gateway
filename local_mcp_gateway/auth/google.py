"""Pluggable Google OAuth 2.1 provider (stub).

Planned for a follow-up session per ADR-02.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from local_mcp_gateway.auth.github import DEFAULT_STATE_PATH


@dataclass(slots=True)
class GoogleOAuthConfig:
    """Configuration for the optional Google OAuth 2.1 provider."""

    client_id: str
    client_secret: str
    base_url: str
    allowed_owner_email: str
    state_path: Path = DEFAULT_STATE_PATH


def build_google_oauth_provider(config: GoogleOAuthConfig) -> object:
    """Build the Google OAuth provider (not yet implemented)."""
    raise NotImplementedError("Google OAuth provider is planned for a follow-up slice.")
