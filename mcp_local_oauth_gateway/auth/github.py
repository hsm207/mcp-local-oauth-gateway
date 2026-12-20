"""GitHub OAuth 2.1 + PKCE provider with encrypted persistence and DCR guardrails.

Implements single-owner GitHub OAuth 2.1 + PKCE and hardened Dynamic Client Registration:
- Default v1 identity provider via FastMCP GitHubProvider.
- Strict URI-parsed redirect_uri allowlisting on POST /register (DCR).
- Max registered DCR clients cap (default 20) with LRU eviction.
"""

from __future__ import annotations

import asyncio
import base64
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from fastmcp.server.auth.providers.github import GitHubProvider
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from mcp_local_oauth_gateway.auth.storage import (
    DCR_LRU_ENTRY,
    JWT_SIGNING_KEY_ENTRY,
    PersistentEncryptedStore,
)
from mcp_local_oauth_gateway.core import DcrPolicy, RedirectUriRule
from mcp_local_oauth_gateway.defaults import (
    DEFAULT_ALLOWED_REDIRECT_RULES,
    DEFAULT_MAX_CLIENTS,
    DEFAULT_STATE_PATH,
)

__all__ = [
    "DEFAULT_ALLOWED_REDIRECT_RULES",
    "DEFAULT_MAX_CLIENTS",
    "DEFAULT_STATE_PATH",
    "GitHubAuthConfig",
    "HardenedGitHubProvider",
]

MAX_LOGGED_URI_LENGTH = 200


@dataclass(frozen=True, slots=True)
class GitHubAuthConfig:
    """Immutable configuration bundle for ``HardenedGitHubProvider``."""

    client_id: str
    client_secret: str
    base_url: str
    state_path: Path | str = DEFAULT_STATE_PATH
    encryption_key: str | bytes | None = None
    state_store: PersistentEncryptedStore | None = None
    allowed_rules: Sequence[RedirectUriRule] | None = None
    max_clients: int = DEFAULT_MAX_CLIENTS
    jwt_signing_key: str | bytes | None = None
    required_scopes: tuple[str, ...] = ("read:user",)
    require_authorization_consent: bool = False
    on_dcr_event: Callable[..., None] | None = None


class HardenedGitHubProvider(GitHubProvider):
    """GitHubProvider hardened with encrypted persistence, strict DCR rules, and LRU cap."""

    def __init__(self, config: GitHubAuthConfig) -> None:
        self.state_store = (
            config.state_store
            if config.state_store is not None
            else PersistentEncryptedStore(state_path=config.state_path, encryption_key=config.encryption_key)
        )
        rules = tuple(config.allowed_rules) if config.allowed_rules is not None else DEFAULT_ALLOWED_REDIRECT_RULES
        self.dcr_policy = DcrPolicy(allowed_rules=rules, max_clients=config.max_clients)
        self._on_dcr_event = config.on_dcr_event
        self._lru_lock = asyncio.Lock()
        signing_key = _load_or_create_jwt_signing_key(self.state_store, config.jwt_signing_key)

        super().__init__(
            client_id=config.client_id,
            client_secret=config.client_secret,
            base_url=config.base_url,
            allowed_client_redirect_uris=[_to_fastmcp_pattern(rule) for rule in rules],
            client_storage=self.state_store,
            jwt_signing_key=signing_key,
            required_scopes=list(config.required_scopes),
            require_authorization_consent=config.require_authorization_consent,
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Validate redirect URIs strictly via DcrPolicy and enforce max_clients LRU."""
        try:
            self._validate_redirect_uris(client_info)
        except RegistrationError as exc:
            self._emit_dcr("reject", client_info.client_id, reason=exc.error_description)
            raise
        await super().register_client(client_info)
        await self._record_and_evict_client(client_info.client_id)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = await super().get_client(client_id)
        if client is not None:
            await self._touch_lru_async(client_id)
        return client

    def _validate_redirect_uris(self, client_info: OAuthClientInformationFull) -> None:
        redirect_uris = client_info.redirect_uris or []
        if not redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="At least one redirect_uri is required.",
            )
        for uri in redirect_uris:
            raw_uri = str(uri)
            if not self.dcr_policy.is_redirect_uri_allowed(raw_uri):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=(
                        f"redirect_uri '{raw_uri[:MAX_LOGGED_URI_LENGTH]}' is not in the gateway allowlist."
                    ),
                )

    async def _record_and_evict_client(self, client_id: str) -> None:
        async with self._lru_lock:
            self._emit_dcr("register", client_id)
            new_order, evicted_ids = self.dcr_policy.record_client(self._load_lru(), client_id)
            for evicted_id in evicted_ids:
                await self._delete_registered_client(evicted_id)
                self._emit_dcr("evict", evicted_id)
            await self.state_store.put_meta(DCR_LRU_ENTRY, {"order": new_order})

    async def _delete_registered_client(self, client_id: str) -> None:
        # FastMCP's OAuthProxy stores clients under a private PydanticAdapter collection;
        # isolate that single upstream internal call here (covered by LRU eviction contract test).
        await self._client_store.delete(key=client_id)

    async def _touch_lru_async(self, client_id: str) -> None:
        async with self._lru_lock:
            current_order = self._load_lru()
            new_order = self.dcr_policy.touch_client(current_order, client_id)
            if new_order != current_order:
                await self.state_store.put_meta(DCR_LRU_ENTRY, {"order": new_order})

    def _emit_dcr(self, event: str, client_id: str, reason: str | None = None) -> None:
        if self._on_dcr_event is not None:
            extra = {"reason": reason} if reason is not None else {}
            self._on_dcr_event(event, client_id=client_id, **extra)

    def _load_lru(self) -> list[str]:
        meta = self.state_store.get_sync_meta(DCR_LRU_ENTRY) or {}
        ids = meta.get("order", [])
        return [cid for cid in ids if isinstance(cid, str)]


def _to_fastmcp_pattern(rule: RedirectUriRule) -> str:
    """Format a RedirectUriRule as an allowlist pattern for FastMCP's OAuthProxy."""
    if rule.min_port is not None:
        return f"{rule.scheme}://{rule.host}:*"
    return f"{rule.scheme}://{rule.host}/*"


def _load_or_create_jwt_signing_key(state_store: PersistentEncryptedStore, explicit_key: str | bytes | None) -> bytes:
    """Return a persistent JWT signing key stored inside the encrypted state file."""
    if explicit_key is not None:
        return explicit_key.encode("utf-8") if isinstance(explicit_key, str) else explicit_key

    existing = state_store.get_sync_meta(JWT_SIGNING_KEY_ENTRY)
    if existing and "key_b64" in existing:
        return base64.urlsafe_b64decode(existing["key_b64"].encode("ascii"))

    new_key = secrets.token_bytes(32)
    state_store.put_sync_meta(
        JWT_SIGNING_KEY_ENTRY,
        {"key_b64": base64.urlsafe_b64encode(new_key).decode("ascii")},
    )
    return new_key
