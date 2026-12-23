"""Programmer tests for CLI configuration, auth provider registry, and loopback enforcement."""

from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_local_oauth_gateway import cli
from mcp_local_oauth_gateway.auth.github import HardenedGitHubProvider
from mcp_local_oauth_gateway.gateway import GatewayConfig
from tests.conftest import CLI_OK_EXIT_CODE, CLI_USAGE_EXIT_CODE, PUBLIC_URL, make_test_server_config

MEDIA_THRESHOLD_KB = 300
PORT_NUMBER = 9292


def test_build_auth_provider_exits_when_github_env_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given missing GitHub env vars, when building the auth provider, then SystemExit is raised."""
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    args, cfg = _github_cli_args_and_config(tmp_path)

    with pytest.raises(SystemExit, match="GITHUB_CLIENT_ID"):
        cli.build_auth_provider(args, cfg)


def test_build_auth_provider_returns_github_provider_when_env_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Given GitHub env vars are set, when building the auth provider, then HardenedGitHubProvider is returned."""
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    args, cfg = _github_cli_args_and_config(tmp_path)

    provider = cli.build_auth_provider(args, cfg)

    assert isinstance(provider, HardenedGitHubProvider)


def test_build_gateway_config_rejects_non_loopback_host(tmp_path: Path) -> None:
    """Given a non-loopback host, when build_gateway_config runs, then ValueError is raised."""
    args = argparse.Namespace(
        public_url=PUBLIC_URL,
        host="0.0.0.0",
        port=PORT_NUMBER,
        owner=["octocat"],
        state_path=tmp_path / "s.json",
        media_threshold_kb=MEDIA_THRESHOLD_KB,
    )

    with pytest.raises(ValueError, match="loopback"):
        cli.build_gateway_config(args, make_test_server_config())


def test_build_auth_provider_rejects_unsupported_auth_mode() -> None:
    """Given an unsupported auth mode, when build_auth_provider runs, then SystemExit is raised."""
    args = argparse.Namespace(auth="unknown")
    cfg = GatewayConfig(public_url=PUBLIC_URL, server=make_test_server_config(), allowed_owners=("octocat",))

    with pytest.raises(SystemExit, match="Unsupported auth mode"):
        cli.build_auth_provider(args, cfg)


def test_cli_main_builds_config_and_invokes_uvicorn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Given valid CLI arguments, when main runs, then GatewayConfig is built and uvicorn starts."""
    cfg_file = _write_single_server_config(tmp_path)
    captured = _capture_uvicorn_launch(monkeypatch)

    cli.main(_valid_cli_argv(cfg_file, tmp_path / "s.json"))

    assert (captured["config"].public_url, captured["config"].allowed_owners) == (PUBLIC_URL, ("octocat",))
    assert captured["config"].media_threshold_bytes == MEDIA_THRESHOLD_KB * 1024
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == PORT_NUMBER


def test_cli_main_rejects_non_loopback_host(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Given a non-loopback --host flag, when main runs, then CLI exits with usage code 2."""
    cfg_file = _write_single_server_config(tmp_path)

    with pytest.raises(SystemExit) as exc:
        cli.main(["--public-url", PUBLIC_URL, "--host", "0.0.0.0", "--config", str(cfg_file), "--owner", "octocat"])

    assert exc.value.code == CLI_USAGE_EXIT_CODE
    assert "loopback" in capsys.readouterr().err.lower()


def test_cli_module_main_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given --help, running mcp_local_oauth_gateway.cli as __main__ invokes main and exits 0."""
    monkeypatch.setattr(sys, "argv", ["mcp-local-oauth-gateway", "--help"])

    with pytest.raises(SystemExit) as exc:
        runpy.run_module("mcp_local_oauth_gateway.cli", run_name="__main__")

    assert exc.value.code == CLI_OK_EXIT_CODE


def _github_cli_args_and_config(tmp_path: Path) -> tuple[argparse.Namespace, GatewayConfig]:
    argv = ["--public-url", PUBLIC_URL, "--config", str(tmp_path / "mcp.json"), "--owner", "octocat"]
    return cli.build_parser().parse_args(argv), GatewayConfig(
        public_url=PUBLIC_URL, server=make_test_server_config(), state_path=tmp_path / "state.json"
    )


def _write_single_server_config(tmp_path: Path) -> Path:
    cfg_file = tmp_path / "mcp.json"
    cfg_file.write_text('{"mcpServers":{"demo":{"command":"echo","stateful":false}}}', encoding="utf-8")
    return cfg_file


def _valid_cli_argv(cfg_file: Path, state_path: Path) -> list[str]:
    return [
        "--public-url",
        f"{PUBLIC_URL}/",
        "--host",
        "127.0.0.1",
        "--port",
        str(PORT_NUMBER),
        "--config",
        str(cfg_file),
        "--owner",
        "octocat",
        "--state-path",
        str(state_path),
        "--media-threshold-kb",
        str(MEDIA_THRESHOLD_KB),
    ]


def _capture_uvicorn_launch(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    monkeypatch.setenv("GITHUB_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "csec")
    monkeypatch.setattr(cli, "create_gateway_app", lambda cfg, _opts=None: captured.setdefault("config", cfg))
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, *, host, port: captured.update(host=host, port=port))
    return captured
