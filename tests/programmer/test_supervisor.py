"""Programmer tests for mcpServers config loading and SubprocessSupervisor."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from mcp_local_oauth_gateway.supervisor import StdioServerConfig, SubprocessSupervisor, load_mcp_servers_config

INITIAL_BACKOFF_SECONDS = 0.1
MAX_BACKOFF_SECONDS = 1.0
MAX_RESTARTS = 2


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


def test_load_mcp_servers_config_parses_backoff_settings(tmp_path: Path) -> None:
    """Given valid mcpServers JSON, when loaded, then restart and backoff settings match."""
    cfg_path = tmp_path / "mcp.json"
    payload = {
        "mcpServers": {
            "demo": {
                "command": "echo",
                "args": ["hi"],
                "max_restarts": MAX_RESTARTS,
                "initial_backoff_seconds": INITIAL_BACKOFF_SECONDS,
                "max_backoff_seconds": MAX_BACKOFF_SECONDS,
            }
        }
    }
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    server = load_mcp_servers_config(cfg_path)[0]

    assert (server.max_restarts, server.initial_backoff_seconds, server.max_backoff_seconds) == (
        MAX_RESTARTS,
        INITIAL_BACKOFF_SECONDS,
        MAX_BACKOFF_SECONDS,
    )


@pytest.mark.asyncio
async def test_supervisor_restarts_with_bounded_exponential_backoff() -> None:
    """Given a crashing process with max_restarts=2, when supervised, then backoff doubles and stops."""
    cfg = StdioServerConfig(
        name="demo",
        command="echo",
        args=("hi",),
        max_restarts=MAX_RESTARTS,
        initial_backoff_seconds=INITIAL_BACKOFF_SECONDS,
        max_backoff_seconds=MAX_BACKOFF_SECONDS,
    )
    events: list[str] = []
    sleeps: list[float] = []
    sup = SubprocessSupervisor([cfg], on_event=lambda _n, ev, _d: events.append(ev))

    restarts = await sup.supervise("demo", _make_failing_spawn([101, 102, 103]), sleep_fn=_recording_sleep(sleeps))

    assert restarts == MAX_RESTARTS
    assert sleeps == [INITIAL_BACKOFF_SECONDS, INITIAL_BACKOFF_SECONDS * 2]
    assert events == ["spawn", "crash", "restart", "spawn", "crash", "restart", "spawn", "crash"]


@pytest.mark.asyncio
async def test_supervisor_handles_absent_event_callback() -> None:
    """Given no on_event callback and max_restarts=0, when process exits, then 0 restarts occur."""
    sup = SubprocessSupervisor([StdioServerConfig("demo", "echo", max_restarts=0)])

    assert await sup.supervise("demo", _make_failing_spawn([201])) == 0


@pytest.mark.asyncio
async def test_supervisor_shutdown_force_kills_stuck_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a PID that raises PermissionError on liveness poll, when shutdown runs, then signals are sent twice."""
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", _fake_kill(signals, PermissionError("denied"), only_sig=0))
    sup = SubprocessSupervisor([])
    sup.register_pid("stuck", 999)

    await sup.shutdown(timeout_seconds=0.01, poll_interval=0.005)

    assert len([s for s in signals if s != 0]) >= 2


@pytest.mark.asyncio
async def test_supervisor_shutdown_reaps_exited_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Given a missing PID during shutdown polling, when shutdown runs, then it returns without force killing."""
    signals: list[int] = []
    monkeypatch.setattr(os, "kill", _fake_kill(signals, ProcessLookupError("gone")))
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


def _make_failing_spawn(pids: list[int]) -> Any:
    it = iter(pids)

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        async def wait(self) -> int:
            return 1

    async def _spawn(_cfg: StdioServerConfig) -> Any:
        return _FakeProc(next(it))

    return _spawn


def _recording_sleep(sleeps: list[float]) -> Any:
    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    return _sleep


def _fake_kill(signals: list[int], exc: OSError, *, only_sig: int | None = None) -> Any:
    def _kill(_pid: int, sig: int) -> None:
        signals.append(sig)
        if only_sig is None or sig == only_sig:
            raise exc

    return _kill
