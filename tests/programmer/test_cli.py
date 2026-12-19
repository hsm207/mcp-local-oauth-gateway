"""Programmer tests for CLI configuration, auth provider registry, and loopback enforcement."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from local_mcp_gateway import cli
from local_mcp_gateway.auth.github import HardenedGitHubProvider
from local_mcp_gateway.gateway import GatewayConfig
from tests.conftest import CLI_OK_EXIT_CODE, CLI_USAGE_EXIT_CODE, PUBLIC_URL


def test_build_auth_provider_exits_when_github_env_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given missing GitHub env vars, when building the auth provider, then SystemExit is raised."""
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    args = cli.build_parser().parse_args(
        ["--public-url", PUBLIC_URL, "--config", str(tmp_path / "mcp.json"), "--owner", "octocat"]
    )
    cfg = GatewayConfig(public_url=PUBLIC_URL, state_path=tmp_path / "state.json")

    with pytest.raises(SystemExit, match="GITHUB_CLIENT_ID"):
        cli.build_auth_provider(args, cfg)


def test_build_auth_provider_returns_github_provider_when_env_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given GitHub env vars are set, when building the auth provider, then HardenedGitHubProvider is returned."""
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    args = cli.build_parser().parse_args(
        ["--public-url", PUBLIC_URL, "--config", str(tmp_path / "mcp.json"), "--owner", "octocat"]
    )
    cfg = GatewayConfig(public_url=PUBLIC_URL, state_path=tmp_path / "state.json")

    provider = cli.build_auth_provider(args, cfg)

    assert isinstance(provider, HardenedGitHubProvider)


def _capture_uvicorn_launch(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    monkeypatch.setattr(cli, "create_gateway_app", lambda cfg, _opts=None: captured.setdefault("config", cfg))
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, *, host, port: captured.update(host=host, port=port))
    return captured


def _write_empty_mcp_config(tmp_path: Path) -> Path:
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    return cfg_file


def test_build_gateway_config_rejects_non_loopback_host(tmp_path: Path) -> None:
    """Given a non-loopback host, when build_gateway_config runs, then ValueError is raised."""
    args = argparse.Namespace(
        public_url=PUBLIC_URL,
        host="0.0.0.0",
        port=9191,
        owner=["octocat"],
        state_path=tmp_path / "s.json",
        media_threshold_kb=250,
    )

    with pytest.raises(ValueError, match="loopback"):
        cli.build_gateway_config(args, [])


def test_build_auth_provider_rejects_unsupported_auth_mode(tmp_path: Path) -> None:
    """Given an unsupported auth mode, when build_auth_provider runs, then SystemExit is raised."""
    args = argparse.Namespace(auth="unknown")
    cfg = GatewayConfig(public_url=PUBLIC_URL, allowed_owners=("octocat",))

    with pytest.raises(SystemExit, match="Unsupported auth mode"):
        cli.build_auth_provider(args, cfg)


def test_cli_main_builds_config_and_invokes_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given valid CLI arguments, when main runs, then GatewayConfig is built and uvicorn starts."""
    cfg_file = _write_empty_mcp_config(tmp_path)
    captured = _capture_uvicorn_launch(monkeypatch)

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
            str(tmp_path / "s.json"),
            "--media-threshold-kb",
            "300",
        ]
    )

    assert (captured["config"].public_url, captured["config"].allowed_owners) == (PUBLIC_URL, ("octocat",))
    assert (captured["config"].media_threshold_bytes, captured["host"], captured["port"]) == (
        300 * 1024,
        "127.0.0.1",
        9292,
    )


def test_cli_main_rejects_non_loopback_host(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Given a non-loopback --host flag, when main runs, then CLI exits with usage code 2."""
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        cli.main(["--public-url", PUBLIC_URL, "--host", "0.0.0.0", "--config", str(cfg_file), "--owner", "octocat"])
    assert exc.value.code == CLI_USAGE_EXIT_CODE
    assert "loopback" in capsys.readouterr().err.lower()


def test_cli_module_main_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given --help, running local_mcp_gateway.cli as __main__ invokes main and exits 0."""
    import runpy
    import sys

    monkeypatch.setattr(sys, "argv", ["local-mcp-gateway", "--help"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("local_mcp_gateway.cli", run_name="__main__")
    assert exc.value.code == CLI_OK_EXIT_CODE
