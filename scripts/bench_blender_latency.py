"""Benchmark upstream MCP tools/list and tools/call latency across session modes.

Compares explicit ``stateful: false`` (per-call upstream client) against
``stateful: true`` (persistent upstream session per MCP connection) through the
real gateway ASGI app without modifying your config file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx
from fastmcp.server.auth import AccessToken, AuthProvider

from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.supervisor import (
    StdioServerConfig,
    StreamableHttpServerConfig,
    UpstreamServerConfig,
    load_mcp_servers_config,
)

BENCH_PUBLIC_URL = "https://bench.local"
BENCH_OWNER = "bench-owner"
BENCH_TOKEN = "bench-token"
PROTOCOL_VERSION = "2025-03-26"
RPC_TIMEOUT_SECONDS = 60.0
DEFAULT_ITERATIONS = 5
HTTP_OK = 200
HTTP_ACCEPTED = 202
PREFERRED_TOOL_SUFFIXES = ("_get_scene_info", "_scene_info", "_scene_summary", "_list_objects", "_get_object_info")


@dataclass(frozen=True, slots=True)
class LatencySample:
    """Measured timings in milliseconds for one gateway mode and RPC operation."""

    mode: str
    operation: str
    cold_ms: float
    warm_ms: tuple[float, ...]


class _BenchAuthProvider(AuthProvider):
    """Minimal in-memory AuthProvider so the benchmark runs without OAuth."""

    async def verify_token(self, token: str) -> AccessToken | None:
        if token != BENCH_TOKEN:
            return None
        return AccessToken(
            token=token,
            client_id="bench-client",
            scopes=["mcp"],
            claims={"login": BENCH_OWNER},
        )


def main(argv: list[str] | None = None) -> None:
    """Run stateless vs stateful latency measurements and print a Markdown table."""
    args = _parse_args(argv)
    base_server = _load_server_config(args.config)
    samples = asyncio.run(_run_benchmark(base_server, args.tool, args.iterations))
    _print_results_table(samples)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchmark MCP tools/list and tools/call latency.")
    parser.add_argument("--config", type=Path, required=True, help="Path to single-server mcpServers JSON.")
    parser.add_argument("--tool", default=None, help="Fully qualified tool name to call (optional).")
    parser.add_argument("--iterations", type=int, default=DEFAULT_ITERATIONS, help="Warm samples per operation.")
    return parser.parse_args(argv)


def _load_server_config(path: Path) -> UpstreamServerConfig:
    """Load config, allowing legacy v0.2.0 entries without a ``stateful`` key."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    servers = raw.get("mcpServers", {})
    if len(servers) != 1:
        raise ValueError("Benchmark config must contain exactly one entry in 'mcpServers'.")
    name, entry = next(iter(servers.items()))
    if "stateful" in entry:
        return load_mcp_servers_config(path)
    if "url" in entry:
        return StreamableHttpServerConfig(
            name=name,
            url=entry["url"],
            stateful=False,
            headers=dict(entry.get("headers", {})),
        )
    return StdioServerConfig(
        name=name,
        command=entry["command"],
        stateful=False,
        args=list(entry.get("args", [])),
        env=dict(entry.get("env", {})),
        cwd=entry.get("cwd"),
    )


async def _run_benchmark(
    base_server: UpstreamServerConfig,
    tool_name: str | None,
    iterations: int,
) -> list[LatencySample]:
    results: list[LatencySample] = []
    for stateful in (False, True):
        server = replace(base_server, stateful=stateful)
        mode_samples = await _benchmark_mode(server, tool_name, iterations)
        results.extend(mode_samples)
    return results


async def _benchmark_mode(
    server: UpstreamServerConfig,
    requested_tool: str | None,
    iterations: int,
) -> list[LatencySample]:
    mode = "stateful: true" if server.stateful else "stateful: false"
    async with _open_gateway(server) as client:
        session_id = await _initialize_session(client)
        list_cold, list_payload = await _timed_rpc(client, session_id, "tools/list")
        list_warm = await _collect_warm_samples(client, session_id, "tools/list", iterations=iterations)
        tool = _pick_tool_name(requested_tool, list_payload)
        call_params = {"name": tool, "arguments": {}}
        call_cold, call_payload = await _timed_rpc(client, session_id, "tools/call", call_params)
        _ensure_tool_succeeded(tool, call_payload)
        call_warm = await _collect_warm_samples(client, session_id, "tools/call", call_params, iterations)
    return [
        LatencySample(mode=mode, operation="tools/list", cold_ms=list_cold, warm_ms=list_warm),
        LatencySample(mode=mode, operation=f"tools/call ({tool})", cold_ms=call_cold, warm_ms=call_warm),
    ]


async def _collect_warm_samples(
    client: httpx.AsyncClient,
    session_id: str | None,
    method: str,
    params: dict[str, Any] | None = None,
    iterations: int = DEFAULT_ITERATIONS,
) -> tuple[float, ...]:
    timings: list[float] = []
    for _ in range(iterations):
        elapsed_ms, _ = await _timed_rpc(client, session_id, method, params)
        timings.append(elapsed_ms)
    return tuple(timings)


@asynccontextmanager
async def _open_gateway(server: UpstreamServerConfig) -> AsyncIterator[httpx.AsyncClient]:
    config = GatewayConfig(public_url=BENCH_PUBLIC_URL, server=server, allowed_owners=[BENCH_OWNER])
    app = create_gateway_app(config, GatewayRuntimeOptions(auth_provider=_BenchAuthProvider()))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://testserver",
            timeout=RPC_TIMEOUT_SECONDS,
        ) as client:
            yield client


async def _initialize_session(client: httpx.AsyncClient) -> str | None:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "bench-blender-latency", "version": "1.0.0"},
            },
        },
        headers=_base_headers(),
    )
    if resp.status_code != HTTP_OK:
        raise RuntimeError(f"initialize failed ({resp.status_code}): {resp.text[:300]}")
    session_id = resp.headers.get("mcp-session-id")
    notify = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=_request_headers(session_id),
    )
    if notify.status_code not in (HTTP_OK, HTTP_ACCEPTED):
        raise RuntimeError(f"notifications/initialized failed ({notify.status_code}): {notify.text[:300]}")
    return session_id


async def _timed_rpc(
    client: httpx.AsyncClient,
    session_id: str | None,
    method: str,
    params: dict[str, Any] | None = None,
) -> tuple[float, dict[str, Any]]:
    start = time.perf_counter()
    resp = await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=_request_headers(session_id),
    )
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    if resp.status_code != HTTP_OK:
        raise RuntimeError(f"{method} failed ({resp.status_code}): {resp.text[:300]}")
    payload = _parse_rpc_body(resp)
    if "error" in payload:
        raise RuntimeError(f"{method} JSON-RPC error: {payload['error']}")
    return elapsed_ms, payload["result"]


def _parse_rpc_body(resp: httpx.Response) -> dict[str, Any]:
    if "text/event-stream" not in resp.headers.get("content-type", ""):
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    raise RuntimeError(f"No SSE data line in response: {resp.text[:300]}")


def _pick_tool_name(requested: str | None, list_result: dict[str, Any]) -> str:
    if requested is not None:
        return requested
    tools = list_result.get("tools", [])
    if not tools:
        raise RuntimeError("Upstream server exposed zero tools.")
    zero_arg_names = [tool["name"] for tool in tools if not tool.get("inputSchema", {}).get("required")]
    for suffix in PREFERRED_TOOL_SUFFIXES:
        for name in zero_arg_names:
            if name.endswith(suffix):
                return name
    if zero_arg_names:
        return zero_arg_names[0]
    raise RuntimeError("No zero-argument tool found; pass --tool explicitly.")


def _ensure_tool_succeeded(tool: str, result: dict[str, Any]) -> None:
    if result.get("isError"):
        text = "".join(block.get("text", "") for block in result.get("content", []))
        raise RuntimeError(f"Tool '{tool}' returned an error (is Blender open with MCP started?): {text[:300]}")


def _base_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {BENCH_TOKEN}", "Accept": "application/json, text/event-stream"}


def _request_headers(session_id: str | None) -> dict[str, str]:
    headers = _base_headers()
    if session_id is not None:
        headers["Mcp-Session-Id"] = session_id
        headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
    return headers


def _print_results_table(samples: list[LatencySample]) -> None:
    print("| Mode | Operation | Cold (ms) | Warm Min (ms) | Warm Median (ms) | Warm Max (ms) | n |")
    print("| :--- | :--- | ---: | ---: | ---: | ---: | ---: |")
    for sample in samples:
        warm = sample.warm_ms
        print(
            f"| `{sample.mode}` | `{sample.operation}` | {sample.cold_ms:.1f} | "
            f"{min(warm):.1f} | {statistics.median(warm):.1f} | {max(warm):.1f} | {len(warm)} |"
        )


if __name__ == "__main__":
    main()
