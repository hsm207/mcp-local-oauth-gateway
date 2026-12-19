"""Programmer tests for encrypted state storage and provider DCR storage contracts."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from local_mcp_gateway.auth.github import GitHubAuthConfig, HardenedGitHubProvider
from local_mcp_gateway.auth.storage import (
    FernetCodec,
    PersistentEncryptedStore,
    derive_or_load_fernet_key,
)
from tests.conftest import PUBLIC_URL, make_provider


def _assert_private_mode(path: Path) -> None:
    if sys.platform != "win32":
        assert (path.stat().st_mode & 0o777) == 0o600


async def _register_batch(provider: HardenedGitHubProvider, count: int) -> None:
    for idx in range(count):
        await provider.register_client(
            OAuthClientInformationFull(
                client_id=f"c-{idx}",
                redirect_uris=["http://localhost:8080/callback"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            )
        )


def test_fernet_key_loaded_from_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given LOCAL_MCP_GATEWAY_KEY is set, when deriving key, then the env key is returned."""
    expected = Fernet.generate_key()
    monkeypatch.setenv("LOCAL_MCP_GATEWAY_KEY", expected.decode("ascii"))
    assert derive_or_load_fernet_key(tmp_path / "state.json") == expected


def test_fernet_key_created_and_reloaded_from_sibling_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given no env key, when deriving key twice, then a sibling key file is created and reloaded."""
    monkeypatch.delenv("LOCAL_MCP_GATEWAY_KEY", raising=False)
    state_path = tmp_path / "state.json"
    key_path = state_path.with_suffix(".json.key")

    created = derive_or_load_fernet_key(state_path)

    assert key_path.exists()
    _assert_private_mode(key_path)
    assert derive_or_load_fernet_key(state_path) == created


def test_fernet_codec_decode_empty_bytes_returns_empty_dict() -> None:
    """Given an empty byte payload, when decoding, then an empty dict is returned."""
    codec = FernetCodec(Fernet.generate_key())

    assert codec.decode(b"") == {}


def test_fernet_codec_decode_corrupt_blob_raises_runtime_error(tmp_path: Path) -> None:
    """Given a corrupt encrypted blob, when decoding, then RuntimeError is raised."""
    codec = FernetCodec(Fernet.generate_key())

    with pytest.raises(RuntimeError, match="Failed to decrypt"):
        codec.decode(b"not-a-valid-fernet-token", source=tmp_path / "state.json")


def test_write_snapshot_cleans_temp_file_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given os.replace fails, when writing a snapshot, then the temp file is cleaned up."""
    store = PersistentEncryptedStore(state_path=tmp_path / "state.json", encryption_key=Fernet.generate_key())

    def boom(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store._write_snapshot_sync({"c": {"k": {"value": {"v": 1}}}})

    assert list(tmp_path.glob(".state.*.tmp")) == []


@pytest.mark.asyncio
async def test_storage_empty_flush_and_delete_missing(tmp_path: Path) -> None:
    """Given a fresh store, when flushing or deleting missing keys, then it is a safe no-op."""
    store = PersistentEncryptedStore(state_path=tmp_path / "state.json", encryption_key=Fernet.generate_key())
    store.flush_sync()
    assert await store.get("nope", collection="empty") is None
    assert await store.delete("nope") is False
    store._mark_flushed(0)
    assert store._flushed_generation == 0


def test_github_provider_accepts_explicit_jwt_signing_key(tmp_path: Path) -> None:
    """Given an explicit JWT key, when HardenedGitHubProvider initializes, then meta is untouched."""
    provider = HardenedGitHubProvider(
        GitHubAuthConfig(
            client_id="cid",
            client_secret="csec",
            base_url=PUBLIC_URL,
            state_path=tmp_path / "state.json",
            encryption_key=Fernet.generate_key(),
            jwt_signing_key="explicit-signing-key",
        )
    )
    assert provider.state_store.get_sync_meta("jwt_signing_key") is None


@pytest.mark.asyncio
async def test_register_client_rejects_empty_redirect_uris(tmp_path: Path) -> None:
    """Given empty redirect_uris, when registering a client, then RegistrationError is raised."""
    provider = make_provider(tmp_path)
    info = OAuthClientInformationFull(client_id="empty-uris", redirect_uris=[])
    with pytest.raises(RegistrationError):
        await provider.register_client(info)


@pytest.mark.asyncio
async def test_dcr_evict_callback_fires_when_exceeding_max_clients(tmp_path: Path) -> None:
    """Given max_clients=2, when registering 3 clients, then evict and register callbacks fire."""
    events: list[tuple[str, str]] = []
    provider = HardenedGitHubProvider(
        GitHubAuthConfig(
            client_id="gh-id",
            client_secret="gh-secret",
            base_url=PUBLIC_URL,
            state_path=tmp_path / "state.json",
            encryption_key=Fernet.generate_key(),
            max_clients=2,
            on_dcr_event=lambda event, *, client_id: events.append((event, client_id)),
        )
    )
    await _register_batch(provider, 3)

    assert ("evict", "c-0") in events
    assert ("register", "c-2") in events
