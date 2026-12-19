"""Programmer tests for mcpServers config loading and SubprocessSupervisor."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from local_mcp_gateway import supervisor
from local_mcp_gateway.supervisor import StdioServerConfig, SubprocessSupervisor, load_mcp_servers_config


def test_load_mcp_servers_config_rejects_invalid_json(tmp_path: Path) -> None:
    """Given malformed mcpServers JSON, when loading config, then ValueError is raised."""
    bad_root = tmp_path / "bad_root.json"
    bad_root.write_text(json.dumps({"mcpServers": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="must be an object"):
        load_mcp_servers_config(bad_root)

    bad_entry = tmp_path / "bad_entry.json"
    bad_entry.write_text(json.dumps({"mcpServers": {"x": {}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="missing 'command'"):
        load_mcp_servers_config(bad_entry)


def test_supervisor_pid_alive_and_signal_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given live/permission-denied/missing PIDs, supervisor reports liveness and ignores missing signals."""

    def _perm(_pid: int, _sig: int) -> None:
        raise PermissionError("denied")

    def _missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "kill", _perm)
    assert supervisor._pid_alive(123) is True
    monkeypatch.setattr(os, "kill", _missing)
    assert supervisor._pid_alive(123) is False
    supervisor._signal_group(999999, 15)


@pytest.mark.asyncio
async def test_supervisor_max_restarts_and_shutdown_force_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a crashing process hitting max_restarts and a stuck PID on shutdown, supervisor exits cleanly."""
    cfg = StdioServerConfig(name="flaky", command=sys.executable, max_restarts=1, initial_backoff_seconds=0.01)
    sup = SubprocessSupervisor([cfg])

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        async def wait(self) -> int:
            return 1

    async def _spawn(_cfg: StdioServerConfig) -> Any:
        return _FakeProc(42)

    async def _noop_sleep(_delay: float) -> None:
        return None

    assert await sup.supervise("flaky", _spawn, sleep_fn=_noop_sleep) == 1

    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor, "_signal_group", lambda _pid, _sig: None)
    sup.register_pid("stuck", 999)
    await sup.shutdown(timeout_seconds=0.01, poll_interval=0.005)
    assert sup._pids == {}

    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: False)
    sup.register_pid("exited", 888)
    await sup.shutdown(timeout_seconds=0.05, poll_interval=0.005)
    assert sup._pids == {}

    sup2 = SubprocessSupervisor([cfg])
    sup2._stopping = True
    assert await sup2.supervise("flaky", lambda _c: None) == 0  # type: ignore[arg-type]
