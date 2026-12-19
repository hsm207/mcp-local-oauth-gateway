"""GitHub OAuth 2.1 + PKCE provider with encrypted state persistence and DCR guardrails.

Implements ADR-02 and ADR-03 from spec-v1.4.txt:
- Default v1 identity provider via FastMCP GitHubProvider.
- Strict URI-parsed redirect_uri allowlisting on POST /register (DCR).
- Max registered DCR clients cap (default 20) with LRU eviction.
- Split storage layers: InMemoryStore + FernetCodec + PersistentEncryptedStore
  (async disk I/O offloaded with asyncio.to_thread).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from fastmcp.server.auth.providers.github import GitHubProvider
from key_value.aio.stores.base import BaseStore
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from local_mcp_gateway.core import DcrPolicy, RedirectUriRule

DEFAULT_STATE_PATH = Path.home() / ".local-mcp-gateway" / "state.json"
DEFAULT_MAX_CLIENTS = 20

# Strict default redirect URI allowlist (exact scheme/host + explicit loopback port range).
DEFAULT_ALLOWED_REDIRECT_RULES: tuple[RedirectUriRule, ...] = (
    RedirectUriRule(scheme="http", host="localhost", min_port=1, max_port=65535),
    RedirectUriRule(scheme="http", host="127.0.0.1", min_port=1, max_port=65535),
    RedirectUriRule(scheme="https", host="gemini.google.com"),
    RedirectUriRule(scheme="https", host="oauth.google.com"),
    RedirectUriRule(scheme="https", host="accounts.google.com"),
    RedirectUriRule(scheme="https", host="vertexaisearch.cloud.google.com"),
)

META_COLLECTION = "__gateway_meta__"
JWT_SIGNING_KEY_ENTRY = "jwt_signing_key"
DCR_LRU_ENTRY = "dcr_client_lru"


def _normalize_fernet_key(raw_key: str | bytes) -> bytes:
    """Normalize a string or bytes key into a valid 44-byte URL-safe base64 Fernet key."""
    raw = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
    if len(raw) == 44:
        return raw
    return base64.urlsafe_b64encode(raw.ljust(32, b"\0")[:32])


def _derive_or_load_fernet_key(state_path: Path, encryption_key: str | bytes | None = None) -> bytes:
    """Return a Fernet key from explicit input, env var, or a 0600 sibling key file."""
    if encryption_key is not None:
        return _normalize_fernet_key(encryption_key)

    env_key = os.environ.get("LOCAL_MCP_GATEWAY_KEY")
    if env_key:
        return _normalize_fernet_key(env_key)

    key_path = state_path.with_suffix(state_path.suffix + ".key")
    if key_path.exists():
        return _normalize_fernet_key(key_path.read_bytes().strip())

    state_path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


class FernetCodec:
    """Encryption/decryption wrapper for JSON state snapshots."""

    def __init__(self, key: bytes) -> None:
        self._fernet = Fernet(key)

    @classmethod
    def from_path(cls, state_path: Path, encryption_key: str | bytes | None = None) -> FernetCodec:
        return cls(_derive_or_load_fernet_key(state_path, encryption_key))

    def encode(self, data: dict[str, Any]) -> bytes:
        payload = json.dumps(data, separators=(",", ":"), sort_keys=True).encode("utf-8")
        return self._fernet.encrypt(payload)

    def decode(self, blob: bytes, *, source: Path | None = None) -> dict[str, Any]:
        if not blob:
            return {}
        try:
            decrypted = self._fernet.decrypt(blob)
        except InvalidToken as exc:
            where = f" at {source}" if source else ""
            raise RuntimeError(f"Failed to decrypt state file{where}: invalid key or corrupted file") from exc
        return json.loads(decrypted.decode("utf-8"))


class InMemoryStore(BaseStore):
    """Pure in-memory AsyncKeyValue store with centralized TTL expiry handling."""

    def __init__(self, initial_data: dict[str, dict[str, dict[str, Any]]] | None = None) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._data: dict[str, dict[str, dict[str, Any]]] = initial_data if initial_data is not None else {}

    def _col(self, collection: str | None) -> str:
        return collection or self.default_collection

    def _expire_if_needed(self, collection: str, key: str) -> dict[str, Any] | None:
        """Return the live entry or delete and return None if expired."""
        col = self._data.get(collection)
        if not col:
            return None
        entry = col.get(key)
        if entry is None:
            return None
        expires_at = entry.get("expires_at")
        if expires_at is not None and time.time() >= float(expires_at):
            del col[key]
            return None
        return entry

    def snapshot(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return a deep-enough JSON-serializable snapshot of all stored collections."""
        with self._lock:
            return json.loads(json.dumps(self._data))

    def get_meta(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._expire_if_needed(META_COLLECTION, key)
            val = entry.get("value") if entry else None
            return dict(val) if isinstance(val, Mapping) else None

    def put_meta(self, key: str, value: dict[str, Any]) -> None:
        with self._lock:
            col = self._data.setdefault(META_COLLECTION, {})
            col[key] = {"value": dict(value)}

    async def _get_managed_entry(self, *, key: str, collection: str) -> Any | None:
        with self._lock:
            entry = self._expire_if_needed(collection, key)
            return entry.get("value") if entry is not None else None

    async def _put_managed_entry(
        self,
        *,
        key: str,
        value: dict[str, Any],
        collection: str,
        ttl: float | None = None,
    ) -> None:
        with self._lock:
            col = self._data.setdefault(collection, {})
            record: dict[str, Any] = {"value": dict(value)}
            if ttl is not None:
                record["expires_at"] = time.time() + float(ttl)
            col[key] = record

    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        with self._lock:
            col = self._data.get(collection)
            if not col or key not in col:
                return False
            del col[key]
            return True

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        val = await self._get_managed_entry(key=key, collection=self._col(collection))
        return dict(val) if isinstance(val, Mapping) else val

    async def ttl(self, key: str, *, collection: str | None = None) -> tuple[dict[str, Any] | None, float | None]:
        with self._lock:
            entry = self._expire_if_needed(self._col(collection), key)
            if entry is None:
                return (None, None)
            expires_at = entry.get("expires_at")
            remaining = max(0.0, float(expires_at) - time.time()) if expires_at is not None else None
            val = entry.get("value")
            return (dict(val) if isinstance(val, Mapping) else val, remaining)

    async def put(
        self,
        key: str,
        value: Mapping[str, Any],
        *,
        collection: str | None = None,
        ttl: float | None = None,
    ) -> None:
        await self._put_managed_entry(
            key=key,
            value=dict(value),
            collection=self._col(collection),
            ttl=float(ttl) if ttl is not None else None,
        )

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        return await self._delete_managed_entry(key=key, collection=self._col(collection))


class PersistentEncryptedStore(BaseStore):
    """Persistence wrapper combining InMemoryStore and FernetCodec.

    Disk writes run atomically via a temp file + os.replace and are offloaded
    to a worker thread inside async methods so the event loop never blocks.
    """

    def __init__(
        self,
        state_path: Path | str = DEFAULT_STATE_PATH,
        encryption_key: str | bytes | None = None,
        *,
        memory: InMemoryStore | None = None,
        codec: FernetCodec | None = None,
    ) -> None:
        super().__init__()
        self.state_path = Path(state_path).expanduser()
        self._codec = codec or FernetCodec.from_path(self.state_path, encryption_key)
        self._io_lock = threading.Lock()
        initial = self._read_from_disk() if memory is None else None
        self._memory = memory if memory is not None else InMemoryStore(initial)
        self._dirty = False

    def _read_from_disk(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not self.state_path.exists():
            return {}
        return self._codec.decode(self.state_path.read_bytes(), source=self.state_path)

    def _write_snapshot_sync(self, snapshot: dict[str, dict[str, dict[str, Any]]]) -> None:
        with self._io_lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            encrypted = self._codec.encode(snapshot)
            fd, tmp_path = tempfile.mkstemp(dir=str(self.state_path.parent), prefix=".state.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as handle:
                    os.chmod(tmp_path, 0o600)
                    handle.write(encrypted)
                os.replace(tmp_path, self.state_path)
            except Exception:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
                raise

    def flush_sync(self) -> None:
        """Persist the encrypted snapshot synchronously if dirty."""
        if not self._dirty:
            return
        self._write_snapshot_sync(self._memory.snapshot())
        self._dirty = False

    async def flush(self) -> None:
        """Persist the encrypted snapshot off the event loop if dirty."""
        if not self._dirty:
            return
        snapshot = self._memory.snapshot()
        await asyncio.to_thread(self._write_snapshot_sync, snapshot)
        self._dirty = False

    def get_sync_meta(self, key: str) -> dict[str, Any] | None:
        return self._memory.get_meta(key)

    def put_sync_meta(self, key: str, value: dict[str, Any]) -> None:
        self._memory.put_meta(key, value)
        self._dirty = True
        self.flush_sync()

    async def _get_managed_entry(self, *, key: str, collection: str) -> Any | None:
        return await self._memory._get_managed_entry(key=key, collection=collection)

    async def _put_managed_entry(
        self, *, key: str, value: dict[str, Any], collection: str, ttl: float | None = None
    ) -> None:
        await self._memory._put_managed_entry(key=key, value=value, collection=collection, ttl=ttl)
        self._dirty = True
        await self.flush()

    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        deleted = await self._memory._delete_managed_entry(key=key, collection=collection)
        if deleted:
            self._dirty = True
            await self.flush()
        return deleted

    async def get(self, key: str, *, collection: str | None = None) -> dict[str, Any] | None:
        return await self._memory.get(key, collection=collection)

    async def ttl(self, key: str, *, collection: str | None = None) -> tuple[dict[str, Any] | None, float | None]:
        return await self._memory.ttl(key, collection=collection)

    async def put(
        self,
        key: str,
        value: Mapping[str, Any],
        *,
        collection: str | None = None,
        ttl: float | None = None,
    ) -> None:
        await self._memory.put(key, value, collection=collection, ttl=ttl)
        self._dirty = True
        await self.flush()

    async def delete(self, key: str, *, collection: str | None = None) -> bool:
        deleted = await self._memory.delete(key, collection=collection)
        if deleted:
            self._dirty = True
            await self.flush()
        return deleted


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


class HardenedGitHubProvider(GitHubProvider):
    """GitHubProvider hardened with encrypted persistence, strict DCR rules, and LRU cap."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        base_url: str,
        state_path: Path | str = DEFAULT_STATE_PATH,
        encryption_key: str | bytes | None = None,
        allowed_rules: Sequence[RedirectUriRule] | None = None,
        max_clients: int = DEFAULT_MAX_CLIENTS,
        jwt_signing_key: str | bytes | None = None,
        required_scopes: list[str] | None = None,
        require_authorization_consent: bool = False,
        on_dcr_event: Any | None = None,
        **kwargs: Any,
    ) -> None:
        self.state_store = PersistentEncryptedStore(state_path=state_path, encryption_key=encryption_key)
        rules = tuple(allowed_rules) if allowed_rules is not None else DEFAULT_ALLOWED_REDIRECT_RULES
        self.dcr_policy = DcrPolicy(allowed_rules=rules, max_clients=max_clients)
        self._on_dcr_event = on_dcr_event
        signing_key = _load_or_create_jwt_signing_key(self.state_store, jwt_signing_key)

        super().__init__(
            client_id=client_id,
            client_secret=client_secret,
            base_url=base_url,
            allowed_client_redirect_uris=[rule.to_fastmcp_pattern() for rule in rules],
            client_storage=self.state_store,
            jwt_signing_key=signing_key,
            required_scopes=required_scopes or ["read:user"],
            require_authorization_consent=require_authorization_consent,
            **kwargs,
        )

    def _load_lru(self) -> list[str]:
        meta = self.state_store.get_sync_meta(DCR_LRU_ENTRY) or {}
        ids = meta.get("order", [])
        return [cid for cid in ids if isinstance(cid, str)]

    def _save_lru(self, order: list[str]) -> None:
        self.state_store.put_sync_meta(DCR_LRU_ENTRY, {"order": order})

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Validate redirect URIs strictly via DcrPolicy and enforce max_clients LRU."""
        redirect_uris = client_info.redirect_uris or []
        if not redirect_uris:
            raise RegistrationError(
                error="invalid_redirect_uri",
                error_description="At least one redirect_uri is required.",
            )
        for uri in redirect_uris:
            if not self.dcr_policy.is_redirect_uri_allowed(str(uri)):
                raise RegistrationError(
                    error="invalid_redirect_uri",
                    error_description=f"redirect_uri '{uri}' is not in the gateway allowlist.",
                )

        await super().register_client(client_info)

        if client_info.client_id is not None:
            if self._on_dcr_event is not None:
                self._on_dcr_event("register", client_id=client_info.client_id)
            new_order, evicted_ids = self.dcr_policy.record_client(self._load_lru(), client_info.client_id)
            for evicted_id in evicted_ids:
                await self._client_store.delete(key=evicted_id)
                if self._on_dcr_event is not None:
                    self._on_dcr_event("evict", client_id=evicted_id)
            self._save_lru(new_order)

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = await super().get_client(client_id)
        if client is not None:
            new_order = self.dcr_policy.touch_client(self._load_lru(), client_id)
            if new_order != self._load_lru():
                self._save_lru(new_order)
        return client
