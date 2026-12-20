"""Programmer tests for mcpServers JSON config loading."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mcp_local_oauth_gateway.supervisor import load_mcp_servers_config


@pytest.mark.parametrize(
    "payload,match",
    [
        ({"mcpServers": []}, "must be an object"),
        ({"mcpServers": {"x": {}}}, "missing 'command'"),
    ],
)
def test_load_mcp_servers_config_rejects_invalid_json(tmp_path: Path, payload: dict[str, Any], match: str) -> None:
    """Given malformed mcpServers JSON, when loading config, then ValueError is raised."""
    cfg_path = tmp_path / "bad.json"
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError, match=match):
        load_mcp_servers_config(cfg_path)


def test_load_mcp_servers_config_parses_server_entry(tmp_path: Path) -> None:
    """Given valid mcpServers JSON, when loaded, then command, args, env, and cwd match."""
    cfg_path = tmp_path / "mcp.json"
    payload = {
        "mcpServers": {
            "demo": {"command": "echo", "args": ["hi"], "env": {"FOO": "bar"}, "cwd": "/tmp"},
        }
    }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    server = load_mcp_servers_config(cfg_path)[0]

    assert (server.name, server.command, server.args, server.env, server.cwd) == (
        "demo",
        "echo",
        ["hi"],
        {"FOO": "bar"},
        "/tmp",
    )
