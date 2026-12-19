"""Focused tests covering real operational workflows identified in the coverage verdict."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from local_mcp_gateway import cli
from local_mcp_gateway.auth.github import HardenedGitHubProvider
from local_mcp_gateway.auth.storage import (
    FernetCodec,
    PersistentEncryptedStore,
    derive_or_load_fernet_key,
)
from local_mcp_gateway.gateway import GatewayConfig
from tests.conftest import PUBLIC_URL, make_provider


def test_fernet_key_loaded_from_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = Fernet.generate_key()
    monkeypatch.setenv("LOCAL_MCP_GATEWAY_KEY", expected.decode("ascii"))
    loaded = derive_or_load_fernet_key(tmp_path / "state.json")
    assert loaded == expected


def test_fernet_key_created_and_reloaded_from_sibling_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LOCAL_MCP_GATEWAY_KEY", raising=False)
    state_path = tmp_path / "state.json"
    key_path = state_path.with_suffix(".json.key")

    created = derive_or_load_fernet_key(state_path)
    assert key_path.exists()
    if sys.platform != "win32":
        assert (key_path.stat().st_mode & 0o777) == 0o600

    reloaded = derive_or_load_fernet_key(state_path)
    assert reloaded == created


def test_fernet_codec_decode_corrupt_blob_raises_runtime_error(tmp_path: Path) -> None:
    codec = FernetCodec(Fernet.generate_key())
    assert codec.decode(b"") == {}
    with pytest.raises(RuntimeError, match="Failed to decrypt"):
        codec.decode(b"not-a-valid-fernet-token", source=tmp_path / "state.json")


def test_write_snapshot_cleans_temp_file_on_write_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_path = tmp_path / "state.json"
    store = PersistentEncryptedStore(state_path=state_path, encryption_key=Fernet.generate_key())

    def boom(_src: str, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        store._write_snapshot_sync({"c": {"k": {"value": {"v": 1}}}})

    leftovers = list(tmp_path.glob(".state.*.tmp"))
    assert leftovers == []


@pytest.mark.asyncio
async def test_register_client_rejects_empty_redirect_uris(tmp_path: Path) -> None:
    provider = make_provider(tmp_path)
    info = OAuthClientInformationFull(client_id="empty-uris", redirect_uris=[])
    with pytest.raises(RegistrationError):
        await provider.register_client(info)


@pytest.mark.asyncio
async def test_dcr_evict_callback_fires_when_exceeding_max_clients(tmp_path: Path) -> None:
    events: list[tuple[str, str]] = []
    provider = HardenedGitHubProvider(
        client_id="gh-id",
        client_secret="gh-secret",
        base_url=PUBLIC_URL,
        state_path=tmp_path / "state.json",
        encryption_key=Fernet.generate_key(),
        max_clients=2,
        on_dcr_event=lambda event, *, client_id: events.append((event, client_id)),
    )
    for idx in range(3):
        await provider.register_client(
            OAuthClientInformationFull(
                client_id=f"c-{idx}",
                redirect_uris=["http://localhost:8080/callback"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
            )
        )
    assert ("evict", "c-0") in events
    assert ("register", "c-2") in events


def test_build_auth_provider_requires_github_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    args = cli.build_parser().parse_args(
        ["--public-url", PUBLIC_URL, "--config", str(tmp_path / "mcp.json"), "--owner", "octocat"]
    )
    cfg = GatewayConfig(public_url=PUBLIC_URL, state_path=tmp_path / "state.json")

    with pytest.raises(SystemExit, match="GITHUB_CLIENT_ID"):
        cli.build_auth_provider(args, cfg)

    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    provider = cli.build_auth_provider(args, cfg)
    assert isinstance(provider, HardenedGitHubProvider)


def test_cli_main_builds_config_and_invokes_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    state_path = tmp_path / "state.json"
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")

    captured: dict[str, Any] = {}

    def fake_create_app(cfg: GatewayConfig, **kwargs: Any) -> object:
        captured["config"] = cfg
        return object()

    def fake_uvicorn_run(app: Any, *, host: str, port: int) -> None:
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(cli, "create_gateway_app", fake_create_app)
    monkeypatch.setattr(cli.uvicorn, "run", fake_uvicorn_run)

    cli.main(
        [
            "--public-url",
            f"{PUBLIC_URL}/",
            "--host",
            "127.0.0.1",
            "--port",
            "9292",
            "--config",
            str(cfg_file),
            "--owner",
            "octocat",
            "--state-path",
            str(state_path),
            "--media-threshold-kb",
            "300",
        ]
    )

    cfg: GatewayConfig = captured["config"]
    assert cfg.public_url == PUBLIC_URL
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 9292
    assert cfg.allowed_owners == ("octocat",)
    assert cfg.media_threshold_bytes == 300 * 1024
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 9292


def test_cli_main_rejects_non_loopback_host(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "--public-url",
                PUBLIC_URL,
                "--host",
                "0.0.0.0",
                "--config",
                str(cfg_file),
                "--owner",
                "octocat",
            ]
        )
    assert exc.value.code == 2
    assert "loopback" in capsys.readouterr().err.lower()
