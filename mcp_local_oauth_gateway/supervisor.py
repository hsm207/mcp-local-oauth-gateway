"""Upstream MCP server configuration loader (stdlib only).

Loads standard ``mcpServers`` JSON files into immutable ``StdioServerConfig`` or
``StreamableHttpServerConfig`` instances. Starting and maintaining upstream MCP
servers locally is the Owner's responsibility; runtime proxying delegates
transport to FastMCP.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class StdioServerConfig:
    """Immutable configuration for a single upstream stdio MCP server."""

    name: str
    command: str
    args: tuple[str, ...] | list[str] = field(default_factory=tuple)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass(frozen=True, slots=True)
class StreamableHttpServerConfig:
    """Immutable configuration for a single local Streamable HTTP MCP server."""

    name: str
    url: str


UpstreamServerConfig = StdioServerConfig | StreamableHttpServerConfig


def load_mcp_servers_config(path: Path | str) -> list[UpstreamServerConfig]:
    """Load standard mcpServers JSON config into upstream server config instances."""
    data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    raw_servers = data.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        raise ValueError("Invalid mcpServers config: 'mcpServers' must be an object.")

    servers: list[UpstreamServerConfig] = []
    for name, entry in raw_servers.items():
        if not isinstance(entry, dict):
            raise ValueError(f"Invalid server entry '{name}': must be an object.")
        if "url" in entry:
            servers.append(StreamableHttpServerConfig(name=name, url=str(entry["url"])))
            continue
        if "command" not in entry:
            raise ValueError(f"Invalid server entry '{name}': missing 'command'.")
        servers.append(
            StdioServerConfig(
                name=name,
                command=str(entry["command"]),
                args=[str(a) for a in entry.get("args", [])],
                env={str(k): str(v) for k, v in entry.get("env", {}).items()},
                cwd=entry.get("cwd"),
            )
        )
    return servers
