"""Encrypted storage primitives for OAuth state persistence (ADR-03, Section 7).

Provides three cohesive layers:
- ``FernetCodec``: key derivation and JSON snapshot encryption/decryption.
- ``InMemoryStore``: thread-safe AsyncKeyValue store with injectable clock TTL expiry.
- ``PersistentEncryptedStore``: generation-tracked atomic disk persistence with
  event-loop-safe ``asyncio.to_thread`` flushing.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from key_value.aio._utils.managed_entry import ManagedEntry
from key_value.aio.stores.base import BaseStore

__all__ = [
    "DCR_LRU_ENTRY",
    "DEFAULT_STATE_PATH",
    "JWT_SIGNING_KEY_ENTRY",
    "META_COLLECTION",
    "FernetCodec",
    "InMemoryStore",
    "PersistentEncryptedStore",
    "derive_or_load_fernet_key",
    "normalize_fernet_key",
]

DEFAULT_STATE_PATH = Path.home() / ".local-mcp-gateway" / "state.json"
META_COLLECTION = "__gateway_meta__"
JWT_SIGNING_KEY_ENTRY = "jwt_signing_key"
DCR_LRU_ENTRY = "dcr_client_lru"


class FernetCodec:
    """Encryption/decryption wrapper for JSON state snapshots."""

    def __init__(self, key: bytes) -> None:
        self._fernet = Fernet(key)

    @classmethod
    def from_path(cls, state_path: Path, encryption_key: str | bytes | None = None) -> FernetCodec:
        return cls(derive_or_load_fernet_key(state_path, encryption_key))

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

    def __init__(
        self,
        initial_data: dict[str, dict[str, dict[str, Any]]] | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._clock = clock
        self._data: dict[str, dict[str, dict[str, Any]]] = initial_data if initial_data is not None else {}

    def snapshot(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Return a JSON-serializable deep snapshot of all stored collections."""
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

    async def _get_managed_entry(self, *, collection: str, key: str) -> ManagedEntry | None:
        with self._lock:
            entry = self._expire_if_needed(collection, key)
            if entry is None:
                return None
            raw_expires = entry.get("expires_at")
            expires_at = (
                datetime.fromtimestamp(float(raw_expires), tz=timezone.utc) if raw_expires is not None else None
            )
            return ManagedEntry(value=dict(entry["value"]), expires_at=expires_at)

    async def _put_managed_entry(
        self,
        *,
        collection: str,
        key: str,
        managed_entry: ManagedEntry,
    ) -> None:
        with self._lock:
            col = self._data.setdefault(collection, {})
            record: dict[str, Any] = {"value": dict(managed_entry.value)}
            if managed_entry.expires_at is not None:
                delta = (managed_entry.expires_at - datetime.now(timezone.utc)).total_seconds()
                record["expires_at"] = self._clock() + max(0.0, delta)
            col[key] = record

    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        with self._lock:
            col = self._data.get(collection)
            if not col or key not in col:
                return False
            del col[key]
            return True

    def _expire_if_needed(self, collection: str, key: str) -> dict[str, Any] | None:
        """Return the live entry or delete and return None if expired (atomic mutating read)."""
        col = self._data.get(collection)
        if not col:
            return None
        entry = col.get(key)
        if entry is None:
            return None
        expires_at = entry.get("expires_at")
        if expires_at is not None and self._clock() >= float(expires_at):
            del col[key]
            return None
        return entry


class PersistentEncryptedStore(BaseStore):
    """Persistence wrapper combining InMemoryStore and FernetCodec.

    Uses a lock-protected monotonic generation counter so concurrent flushes
    never overwrite a newer snapshot on disk or drop a newer dirty mutation.
    Disk writes are atomic (temp file + ``os.replace``) and offloaded with
    ``asyncio.to_thread`` inside async methods.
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
        self._state_lock = threading.Lock()
        self._io_lock = threading.Lock()
        initial = self._read_from_disk() if memory is None else None
        self._memory = memory if memory is not None else InMemoryStore(initial)
        self._generation = 0
        self._flushed_generation = 0

    def flush_sync(self) -> None:
        """Persist the latest snapshot synchronously if unpersisted mutations exist."""
        with self._io_lock:
            pending = self._capture_pending_snapshot()
            if pending is None:
                return
            generation, snapshot = pending
            self._write_snapshot_sync(snapshot)
            self._mark_flushed(generation)

    async def flush(self) -> None:
        """Persist the latest snapshot off the event loop if unpersisted mutations exist."""
        await asyncio.to_thread(self.flush_sync)

    def get_sync_meta(self, key: str) -> dict[str, Any] | None:
        return self._memory.get_meta(key)

    def put_sync_meta(self, key: str, value: dict[str, Any]) -> None:
        with self._state_lock:
            self._memory.put_meta(key, value)
            self._generation += 1
        self.flush_sync()

    async def put_meta(self, key: str, value: dict[str, Any]) -> None:
        """Persist metadata asynchronously without blocking the event loop."""
        with self._state_lock:
            self._memory.put_meta(key, value)
            self._generation += 1
        await self.flush()

    async def _get_managed_entry(self, *, collection: str, key: str) -> ManagedEntry | None:
        return await self._memory._get_managed_entry(collection=collection, key=key)

    async def _put_managed_entry(
        self,
        *,
        collection: str,
        key: str,
        managed_entry: ManagedEntry,
    ) -> None:
        with self._state_lock:
            await self._memory._put_managed_entry(collection=collection, key=key, managed_entry=managed_entry)
            self._generation += 1
        await self.flush()

    async def _delete_managed_entry(self, *, key: str, collection: str) -> bool:
        with self._state_lock:
            deleted = await self._memory._delete_managed_entry(key=key, collection=collection)
            if deleted:
                self._generation += 1
        if deleted:
            await self.flush()
        return deleted

    def _capture_pending_snapshot(self) -> tuple[int, dict[str, dict[str, dict[str, Any]]]] | None:
        with self._state_lock:
            if self._generation <= self._flushed_generation:
                return None
            return self._generation, self._memory.snapshot()

    def _mark_flushed(self, generation: int) -> None:
        with self._state_lock:
            if generation > self._flushed_generation:
                self._flushed_generation = generation

    def _read_from_disk(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not self.state_path.exists():
            return {}
        return self._codec.decode(self.state_path.read_bytes(), source=self.state_path)

    def _write_snapshot_sync(self, snapshot: dict[str, dict[str, dict[str, Any]]]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        encrypted = self._codec.encode(snapshot)
        fd, tmp_path = tempfile.mkstemp(dir=str(self.state_path.parent), prefix=".state.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as handle:
                os.chmod(tmp_path, 0o600)
                handle.write(encrypted)
            os.replace(tmp_path, self.state_path)
        except Exception:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp_path)
            raise


def normalize_fernet_key(raw_key: str | bytes) -> bytes:
    """Normalize a string or bytes key into a valid 44-byte URL-safe base64 Fernet key."""
    raw = raw_key.encode("utf-8") if isinstance(raw_key, str) else raw_key
    if len(raw) == 44:
        return raw
    return base64.urlsafe_b64encode(raw.ljust(32, b"\0")[:32])


def derive_or_load_fernet_key(state_path: Path, encryption_key: str | bytes | None = None) -> bytes:
    """Return a Fernet key from explicit input, env var, or a 0600 sibling key file."""
    if encryption_key is not None:
        return normalize_fernet_key(encryption_key)

    env_key = os.environ.get("LOCAL_MCP_GATEWAY_KEY")
    if env_key:
        return normalize_fernet_key(env_key)

    key_path = state_path.with_suffix(state_path.suffix + ".key")
    if key_path.exists():
        return normalize_fernet_key(key_path.read_bytes().strip())

    state_path.parent.mkdir(parents=True, exist_ok=True)
    key = Fernet.generate_key()
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key
