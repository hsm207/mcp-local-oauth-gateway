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
from urllib.parse import urlsplit


@dataclass(frozen=True, slots=True)
class _DisallowedFieldsRule:
    fields: frozenset[str]
    label: str


_STDIO_ONLY_RULE = _DisallowedFieldsRule(fields=frozenset({"args", "env", "cwd"}), label="stdio-only")
_HTTP_ONLY_RULE = _DisallowedFieldsRule(fields=frozenset({"headers"}), label="HTTP-only")
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


@dataclass(frozen=True, slots=True)
class StdioServerConfig:
    """Immutable configuration for a single upstream stdio MCP server."""

    name: str
    command: str
    stateful: bool
    args: tuple[str, ...] | list[str] = field(default_factory=tuple)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass(frozen=True, slots=True)
class StreamableHttpServerConfig:
    """Immutable configuration for a single local Streamable HTTP MCP server."""

    name: str
    url: str
    stateful: bool
    headers: dict[str, str] = field(default_factory=dict, repr=False)


UpstreamServerConfig = StdioServerConfig | StreamableHttpServerConfig


def load_mcp_servers_config(path: Path | str) -> UpstreamServerConfig:
    """Load a standard mcpServers JSON config with exactly one upstream server."""
    data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    raw_servers = data.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        # Keep ValueError until custom domain exceptions are warranted.
        raise ValueError("Invalid mcpServers config: 'mcpServers' must be an object.")  # noqa: TRY004
    if len(raw_servers) != 1:
        raise ValueError("Invalid mcpServers config: exactly one server is required.")
    name, entry = next(iter(raw_servers.items()))
    return _parse_server_entry(name, entry)


def _parse_server_entry(name: str, entry: Any) -> UpstreamServerConfig:
    if not isinstance(entry, dict):
        raise ValueError(f"Invalid server entry '{name}': must be an object.")  # noqa: TRY004
    has_command, has_url = "command" in entry, "url" in entry
    if has_command and has_url:
        raise ValueError(f"Invalid server entry '{name}': cannot specify both 'command' and 'url'.")
    if not has_command and not has_url:
        raise ValueError(f"Invalid server entry '{name}': must specify either 'command' or 'url'.")
    if has_url:
        return _parse_http_server(name, entry)
    return _parse_stdio_server(name, entry)


def _parse_http_server(name: str, entry: dict[str, Any]) -> StreamableHttpServerConfig:
    _reject_disallowed_fields(name, entry, _STDIO_ONLY_RULE)
    url = _validate_loopback_url(name, _require_non_empty_str(name, "url", entry["url"]))
    headers = _parse_headers(name, entry.get("headers"))
    stateful = _parse_stateful(name, entry)
    return StreamableHttpServerConfig(name=name, url=url, stateful=stateful, headers=headers)


def _parse_stdio_server(name: str, entry: dict[str, Any]) -> StdioServerConfig:
    _reject_disallowed_fields(name, entry, _HTTP_ONLY_RULE)
    command = _require_non_empty_str(name, "command", entry["command"])
    args = [str(a) for a in entry.get("args", [])]
    env = {str(k): str(v) for k, v in entry.get("env", {}).items()}
    stateful = _parse_stateful(name, entry)
    return StdioServerConfig(name=name, command=command, stateful=stateful, args=args, env=env, cwd=entry.get("cwd"))


def _parse_stateful(server_name: str, entry: dict[str, Any]) -> bool:
    if "stateful" not in entry:
        raise ValueError(f"Invalid server entry '{server_name}': 'stateful' is required.")
    stateful = entry["stateful"]
    if not isinstance(stateful, bool):
        raise ValueError(f"Invalid server entry '{server_name}': 'stateful' must be a boolean.")  # noqa: TRY004
    return stateful


def _reject_disallowed_fields(server_name: str, entry: dict[str, Any], rule: _DisallowedFieldsRule) -> None:
    bad = sorted(rule.fields & entry.keys())
    if bad:
        joined = ", ".join(f"'{k}'" for k in bad)
        raise ValueError(f"Invalid server entry '{server_name}': {rule.label} field(s) {joined} not allowed.")


def _validate_loopback_url(server_name: str, url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in _ALLOWED_URL_SCHEMES:
        raise ValueError(f"Invalid server entry '{server_name}': 'url' scheme must be http or https.")
    if parsed.hostname not in _LOOPBACK_HOSTS:
        raise ValueError(f"Invalid server entry '{server_name}': 'url' must target a loopback host.")
    return url


def _parse_headers(server_name: str, raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid server entry '{server_name}': 'headers' must be an object.")  # noqa: TRY004
    parsed: dict[str, str] = {}
    for key, value in raw.items():
        if not key.strip():
            raise ValueError(f"Invalid server entry '{server_name}': header names must be non-empty strings.")
        if not isinstance(value, str) or "\r" in key or "\n" in key or "\r" in value or "\n" in value:
            raise ValueError(f"Invalid server entry '{server_name}': header '{key}' must be a single-line string.")
        parsed[key] = value
    return parsed


def _require_non_empty_str(server_name: str, field_name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid server entry '{server_name}': '{field_name}' must be a non-empty string.")
    return value
