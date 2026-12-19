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


def test_supervisor_pid_alive_returns_true_on_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given os.kill raises PermissionError, when checking liveness, then True is returned."""

    def _perm(_pid: int, _sig: int) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "kill", _perm)

    assert supervisor._pid_alive(123) is True


def test_supervisor_pid_alive_returns_false_on_missing_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given os.kill raises ProcessLookupError, when checking liveness, then False is returned."""

    def _missing(_pid: int, _sig: int) -> None:
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "kill", _missing)

    assert supervisor._pid_alive(123) is False
    supervisor._signal_group(999999, 15)


@pytest.mark.asyncio
async def test_supervisor_stops_restarting_at_max_restarts() -> None:
    """Given a crashing process and max_restarts=1, when supervised, then exactly 1 restart occurs."""
    cfg = StdioServerConfig(name="flaky", command=sys.executable, max_restarts=1, initial_backoff_seconds=0.01)
    sup = SubprocessSupervisor([cfg])

    class _FakeProc:
        pid = 42

        async def wait(self) -> int:
            return 1

    async def _spawn(_cfg: StdioServerConfig) -> Any:
        return _FakeProc()

    async def _noop_sleep(_delay: float) -> None:
        return None

    assert await sup.supervise("flaky", _spawn, sleep_fn=_noop_sleep) == 1


@pytest.mark.asyncio
async def test_supervisor_shutdown_force_kills_stuck_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a PID that stays alive during shutdown, when timeout elapses, then it is cleared after force kill."""
    sup = SubprocessSupervisor([])
    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(supervisor, "_signal_group", lambda _pid, _sig: None)
    sup.register_pid("stuck", 999)

    await sup.shutdown(timeout_seconds=0.01, poll_interval=0.005)

    assert sup._pids == {}


@pytest.mark.asyncio
async def test_supervisor_shutdown_reaps_exited_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a PID that has already exited, when shutdown polls, then it is reaped cleanly."""
    sup = SubprocessSupervisor([])
    monkeypatch.setattr(supervisor, "_pid_alive", lambda _pid: False)
    sup.register_pid("exited", 888)

    await sup.shutdown(timeout_seconds=0.05, poll_interval=0.005)

    assert sup._pids == {}


@pytest.mark.asyncio
async def test_supervisor_skips_spawn_when_already_stopping() -> None:
    """Given the supervisor is already stopping, when supervise runs, then 0 restarts occur."""
    cfg = StdioServerConfig(name="flaky", command=sys.executable, max_restarts=1, initial_backoff_seconds=0.01)
    sup = SubprocessSupervisor([cfg])
    sup._stopping = True

    assert await sup.supervise("flaky", lambda _c: None) == 0  # type: ignore[arg-type]
