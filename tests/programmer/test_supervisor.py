"""Programmer tests for mcpServers JSON config loading."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcp_local_oauth_gateway.supervisor import StreamableHttpServerConfig, load_mcp_servers_config


@pytest.mark.parametrize(
    "payload,match",
    [
        ({"mcpServers": []}, "must be an object"),
        ({"mcpServers": {"x": "not-an-object"}}, "must be an object"),
        ({"mcpServers": {}}, "exactly one server is required"),
        (
            {
                "mcpServers": {
                    "a": {"command": "echo", "stateful": False},
                    "b": {"command": "echo", "stateful": False},
                }
            },
            "exactly one server is required",
        ),
        ({"mcpServers": {"x": {}}}, "either 'command' or 'url'"),
        ({"mcpServers": {"x": {"command": "echo", "url": "http://127.0.0.1:8931/mcp"}}}, "cannot specify both"),
        ({"mcpServers": {"x": {"command": "   "}}}, "must be a non-empty string"),
        ({"mcpServers": {"x": {"url": ""}}}, "must be a non-empty string"),
        ({"mcpServers": {"x": {"url": "http://127.0.0.1:8931/mcp", "args": ["--flag"]}}}, "stdio-only field"),
        ({"mcpServers": {"x": {"command": "echo", "headers": {"X-A": "1"}}}}, "HTTP-only field"),
        ({"mcpServers": {"x": {"url": "ftp://127.0.0.1:8931/mcp"}}}, "http or https"),
        ({"mcpServers": {"x": {"url": "http://0.0.0.0:8931/mcp"}}}, "loopback host"),
        ({"mcpServers": {"x": {"url": "http://localhost@evil.com/mcp"}}}, "loopback host"),
        ({"mcpServers": {"x": {"url": "http://127.0.0.1:8931/mcp", "headers": []}}}, "must be an object"),
        ({"mcpServers": {"x": {"url": "http://127.0.0.1:8931/mcp", "headers": {"": "v"}}}}, "non-empty string"),
        ({"mcpServers": {"x": {"url": "http://127.0.0.1:8931/mcp", "headers": {"X-A": 123}}}}, "header 'X-A'"),
        (
            {"mcpServers": {"x": {"url": "http://127.0.0.1:8931/mcp", "headers": {"X-A": "bad\r\nval"}}}},
            "header 'X-A'",
        ),
    ],
)
def test_load_mcp_servers_config_rejects_invalid_json(tmp_path: Path, payload: dict[str, Any], match: str) -> None:
    """Given malformed mcpServers JSON, when loading config, then ValueError is raised."""
    cfg_path = tmp_path / "bad.json"
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match=match):
        load_mcp_servers_config(cfg_path)


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "echo"},
        {"url": "http://127.0.0.1:8931/mcp"},
    ],
)
def test_load_mcp_servers_config_requires_stateful(tmp_path: Path, entry: dict[str, Any]) -> None:
    """Given a server entry without stateful, when config loads, then ValueError says stateful is required."""
    cfg_path = tmp_path / "missing_stateful.json"
    cfg_path.write_text(json.dumps({"mcpServers": {"x": entry}}), encoding="utf-8")

    with pytest.raises(ValueError, match="'stateful' is required"):
        load_mcp_servers_config(cfg_path)


@pytest.mark.parametrize("value", ["true", 1, None])
@pytest.mark.parametrize(
    "entry",
    [
        {"command": "echo"},
        {"url": "http://127.0.0.1:8931/mcp"},
    ],
)
def test_load_mcp_servers_config_rejects_non_bool_stateful(tmp_path: Path, entry: dict[str, Any], value: Any) -> None:
    """Given a non-boolean stateful field, when config loads, then ValueError says stateful must be a boolean."""
    cfg_path = tmp_path / "bad_stateful.json"
    cfg_path.write_text(json.dumps({"mcpServers": {"x": {**entry, "stateful": value}}}), encoding="utf-8")

    with pytest.raises(ValueError, match="'stateful' must be a boolean"):
        load_mcp_servers_config(cfg_path)


@pytest.mark.parametrize("stateful", [True, False])
def test_load_mcp_servers_config_parses_stdio_server_entry(tmp_path: Path, stateful: bool) -> None:
    """Given valid mcpServers JSON, when loaded, then command, args, env, cwd, and stateful match."""
    cfg_path = tmp_path / "mcp.json"
    payload = {
        "mcpServers": {
            "demo": {
                "command": "echo",
                "args": ["hi"],
                "env": {"FOO": "bar"},
                "cwd": "/tmp",
                "stateful": stateful,
            },
        }
    }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    server = load_mcp_servers_config(cfg_path)

    assert (server.name, server.command, server.args, server.env, server.cwd, server.stateful) == (
        "demo",
        "echo",
        ["hi"],
        {"FOO": "bar"},
        "/tmp",
        stateful,
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8931/mcp",
        "https://localhost:8931/mcp",
        "http://[::1]:8931/mcp",
    ],
)
@pytest.mark.parametrize("stateful", [True, False])
def test_load_mcp_servers_config_parses_streamable_http_entry(tmp_path: Path, url: str, stateful: bool) -> None:
    """Given a mcpServers entry with a loopback url, when loaded, then a single HTTP config is returned."""
    cfg_path = tmp_path / "mcp_http.json"
    cfg_path.write_text(
        json.dumps({"mcpServers": {"web": {"url": url, "stateful": stateful, "disabled": False}}}),
        encoding="utf-8",
    )

    server = load_mcp_servers_config(cfg_path)

    assert server == StreamableHttpServerConfig(name="web", url=url, stateful=stateful)


def test_load_mcp_servers_config_parses_headers_without_repr_leak(tmp_path: Path) -> None:
    """Given HTTP headers, when loaded, then values are preserved and omitted from repr."""
    secret = "super-secret-token"
    cfg_path = tmp_path / "mcp_headers.json"
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "web": {
                        "url": "http://127.0.0.1:8931/mcp",
                        "stateful": False,
                        "headers": {"Authorization": f"Bearer {secret}"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    server = load_mcp_servers_config(cfg_path)

    assert isinstance(server, StreamableHttpServerConfig)
    assert server.headers == {"Authorization": f"Bearer {secret}"}
    assert secret not in repr(server)
