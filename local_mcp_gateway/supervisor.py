"""Subprocess supervision with bounded exponential backoff and clean shutdown (ADR-01, ADR-04).

Framework-independent (stdlib only). Manages upstream stdio MCP server configs
loaded from standard mcpServers JSON files, restarts crashed processes with
bounded exponential backoff, and honours graceful SIGTERM timeouts before SIGKILL.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from collections.abc import Awaitable, Callable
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
    max_restarts: int = 5
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 15.0

    def next_backoff(self, attempt: int) -> float:
        """Compute bounded exponential backoff delay for restart attempt (0-indexed)."""
        delay = self.initial_backoff_seconds * (2 ** max(0, attempt))
        return min(delay, self.max_backoff_seconds)


def load_mcp_servers_config(path: Path | str) -> list[StdioServerConfig]:
    """Load standard mcpServers JSON config (ADR-01) into StdioServerConfig instances."""
    data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    raw_servers = data.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        raise ValueError("Invalid mcpServers config: 'mcpServers' must be an object.")

    servers: list[StdioServerConfig] = []
    for name, entry in raw_servers.items():
        if not isinstance(entry, dict) or "command" not in entry:
            raise ValueError(f"Invalid server entry '{name}': missing 'command'.")
        servers.append(
            StdioServerConfig(
                name=name,
                command=str(entry["command"]),
                args=[str(a) for a in entry.get("args", [])],
                env={str(k): str(v) for k, v in entry.get("env", {}).items()},
                cwd=entry.get("cwd"),
                max_restarts=int(entry.get("max_restarts", 5)),
                initial_backoff_seconds=float(entry.get("initial_backoff_seconds", 0.5)),
                max_backoff_seconds=float(entry.get("max_backoff_seconds", 15.0)),
            )
        )
    return servers


class SubprocessSupervisor:
    """Supervises stdio MCP child processes with restart backoff and graceful shutdown."""

    def __init__(
        self,
        servers: list[StdioServerConfig] | None = None,
        *,
        on_event: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.servers: dict[str, StdioServerConfig] = {s.name: s for s in (servers or [])}
        self._pids: dict[str, int] = {}
        self._stopping = False
        self._on_event = on_event

    def _emit(self, name: str, event: str, **details: Any) -> None:
        if self._on_event is not None:
            self._on_event(name, event, details)

    def register_pid(self, name: str, pid: int) -> None:
        self._pids[name] = pid

    async def supervise(
        self,
        name: str,
        spawn_fn: Callable[[StdioServerConfig], Awaitable[asyncio.subprocess.Process]],
        *,
        sleep_fn: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> int:
        """Spawn and restart a configured server until stopped or max_restarts is reached.

        Returns the number of restarts performed.
        """
        cfg = self.servers[name]
        restarts = 0
        while not self._stopping:
            proc = await spawn_fn(cfg)
            self.register_pid(name, proc.pid)
            self._emit(name, "spawn", pid=proc.pid)
            exit_code = await proc.wait()
            self._pids.pop(name, None)

            if self._stopping:
                break

            self._emit(name, "crash", pid=proc.pid, exit_code=exit_code)
            if restarts >= cfg.max_restarts:
                break

            delay = cfg.next_backoff(restarts)
            restarts += 1
            self._emit(name, "restart", attempt=restarts, backoff_seconds=delay)
            await sleep_fn(delay)
        return restarts

    async def shutdown(self, timeout_seconds: float = 5.0, poll_interval: float = 0.05) -> None:
        """Send SIGTERM, wait up to timeout_seconds for exit, then SIGKILL survivors."""
        self._stopping = True
        for pid in list(self._pids.values()):
            _signal_group(pid, signal.SIGTERM)

        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while self._pids and time.monotonic() < deadline:
            self._reap_exited_pids()
            if self._pids:
                remaining = deadline - time.monotonic()
                await asyncio.sleep(min(poll_interval, max(0.0, remaining)))

        force_kill = getattr(signal, "SIGKILL", signal.SIGTERM)
        for name, pid in list(self._pids.items()):
            _signal_group(pid, force_kill)
            self._pids.pop(name, None)

    def _reap_exited_pids(self) -> None:
        for name, pid in list(self._pids.items()):
            if not _pid_alive(pid):
                self._pids.pop(name, None)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def _signal_group(pid: int, sig: int) -> None:
    try:
        if hasattr(os, "killpg") and hasattr(os, "getpgid"):
            os.killpg(os.getpgid(pid), sig)
        else:
            os.kill(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass
