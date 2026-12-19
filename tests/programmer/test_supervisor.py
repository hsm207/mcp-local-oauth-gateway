"""Programmer tests for mcpServers config loading and SubprocessSupervisor."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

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
    """Given a PID that raises PermissionError on liveness poll, when shutdown runs, then signals are sent twice."""
    signals: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        if sig == 0:
            raise PermissionError("denied")

    monkeypatch.setattr(os, "kill", _fake_kill)
    sup = SubprocessSupervisor([])
    sup.register_pid("stuck", 999)

    await sup.shutdown(timeout_seconds=0.01, poll_interval=0.005)

    assert len([s for _p, s in signals if s != 0]) >= 2


@pytest.mark.asyncio
async def test_supervisor_shutdown_reaps_exited_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a missing PID during shutdown polling, when shutdown runs, then it returns without force killing."""
    signals: list[int] = []

    def _missing(_pid: int, sig: int) -> None:
        signals.append(sig)
        raise ProcessLookupError("gone")

    monkeypatch.setattr(os, "kill", _missing)
    sup = SubprocessSupervisor([])
    sup.register_pid("exited", 888)

    await sup.shutdown(timeout_seconds=0.05, poll_interval=0.005)

    assert 0 in signals


@pytest.mark.asyncio
async def test_supervisor_skips_spawn_after_shutdown() -> None:
    """Given shutdown has been called, when supervise runs, then 0 restarts occur."""
    cfg = StdioServerConfig(name="flaky", command=sys.executable, max_restarts=1, initial_backoff_seconds=0.01)
    sup = SubprocessSupervisor([cfg])
    await sup.shutdown(timeout_seconds=0.0)

    assert await sup.supervise("flaky", lambda _c: None) == 0  # type: ignore[arg-type]
