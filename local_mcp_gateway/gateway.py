"""Core MCP-to-MCP Streamable HTTP OAuth Gateway (ADR-01, ADR-02, ADR-04, ADR-05, ADR-07).

Bridges local stdio MCP servers to cloud AI clients over Streamable HTTP:
- Server side: FastMCP HTTP app mounted at /mcp with OAuth 2.1 + PKCE auth.
- Client side: Namespaced ProxyProvider instances forwarding tool discovery and
  tool calls to each configured local stdio MCP server.
- Middleware: OwnerOnlyMiddleware (401/403 isolation), MediaCompressionMiddleware,
  and RequestObservabilityMiddleware (X-Request-ID, JSON logs, /metrics, /healthz).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport
from fastmcp.server.auth import AuthProvider
from fastmcp.server.providers.proxy import ProxyProvider
from starlette.applications import Starlette
from starlette.middleware import Middleware as ASGIMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from local_mcp_gateway.auth.github import DEFAULT_MAX_CLIENTS, DEFAULT_STATE_PATH
from local_mcp_gateway.middleware.authz import OwnerOnlyMiddleware
from local_mcp_gateway.middleware.media import (
    DEFAULT_MEDIA_THRESHOLD_BYTES,
    MediaCompressionMiddleware,
)
from local_mcp_gateway.observability import (
    ObservabilityRecorder,
    RequestObservabilityMiddleware,
    build_healthz_response,
    build_metrics_response,
)
from local_mcp_gateway.supervisor import StdioServerConfig


@dataclass(slots=True)
class GatewayConfig:
    """Runtime configuration for the Local-to-Remote MCP OAuth Gateway."""

    public_url: str
    host: str = "127.0.0.1"
    port: int = 9191
    name: str = "local-mcp-gateway"
    servers: list[StdioServerConfig] = field(default_factory=list)
    allowed_owners: list[str] = field(default_factory=list)
    state_path: Path = DEFAULT_STATE_PATH
    max_clients: int = DEFAULT_MAX_CLIENTS
    media_threshold_bytes: int = DEFAULT_MEDIA_THRESHOLD_BYTES
    enable_media_compression: bool = True


def make_stdio_client_factory(server_cfg: StdioServerConfig) -> Callable[[], Client[Any]]:
    """Build a client factory connecting via stdio to a configured upstream MCP server."""

    def _factory() -> Client[Any]:
        transport = StdioTransport(
            command=server_cfg.command,
            args=server_cfg.args,
            env=server_cfg.env or None,
            cwd=server_cfg.cwd,
        )
        return Client(transport)

    return _factory


def _default_probe(factory: Callable[[], Client[Any]]) -> Callable[[], Awaitable[Any]]:
    async def _probe() -> Any:
        async with factory() as client:
            return await client.list_tools()

    return _probe


def create_gateway_server(
    config: GatewayConfig,
    *,
    auth_provider: AuthProvider | None = None,
    client_factories: dict[str, Callable[[], Client[Any]]] | None = None,
    observability: ObservabilityRecorder | None = None,
) -> FastMCP:
    """Create the FastMCP proxy server aggregating namespaced upstream providers."""
    mcp = FastMCP(name=config.name, auth=auth_provider)

    if config.enable_media_compression:
        mcp.add_middleware(
            MediaCompressionMiddleware(
                threshold_bytes=config.media_threshold_bytes,
                on_compressed=observability.record_compression if observability else None,
            )
        )

    factories = (
        client_factories
        if client_factories is not None
        else {cfg.name: make_stdio_client_factory(cfg) for cfg in config.servers}
    )
    for server_name, factory in factories.items():
        mcp.add_provider(ProxyProvider(factory), namespace=server_name)

    return mcp


def create_gateway_app(
    config: GatewayConfig,
    *,
    auth_provider: AuthProvider | None = None,
    client_factories: dict[str, Callable[[], Client[Any]]] | None = None,
    stateless_http: bool = True,
    observability: ObservabilityRecorder | None = None,
    readiness_probes: dict[str, Callable[[], Awaitable[Any]]] | None = None,
    readiness_timeout_seconds: float = 5.0,
) -> Starlette:
    """Build the Starlette ASGI application serving /mcp, OAuth 2.1, /metrics, and /healthz."""
    recorder = observability if observability is not None else ObservabilityRecorder()
    factories = (
        client_factories
        if client_factories is not None
        else {cfg.name: make_stdio_client_factory(cfg) for cfg in config.servers}
    )
    mcp = create_gateway_server(
        config,
        auth_provider=auth_provider,
        client_factories=factories,
        observability=recorder,
    )

    extra_middleware: list[ASGIMiddleware] = [
        ASGIMiddleware(
            RequestObservabilityMiddleware,
            recorder=recorder,
            backend_names=tuple(factories.keys()),
            observed_paths=("/mcp",),
        )
    ]
    if auth_provider is not None or config.allowed_owners:
        extra_middleware.append(
            ASGIMiddleware(
                OwnerOnlyMiddleware,
                allowed_owners=config.allowed_owners,
                protected_paths=("/mcp",),
                on_auth_failure=recorder.record_auth_failure,
            )
        )

    app = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=stateless_http,
        middleware=extra_middleware,
    )

    probes = (
        readiness_probes
        if readiness_probes is not None
        else {name: _default_probe(factory) for name, factory in factories.items()}
    )

    async def _metrics_endpoint(_request: Request) -> Response:
        return build_metrics_response(recorder.metrics)

    async def _healthz_endpoint(_request: Request) -> Response:
        return await build_healthz_response(probes, timeout_seconds=readiness_timeout_seconds)

    app.routes.insert(0, Route("/metrics", endpoint=_metrics_endpoint, methods=["GET"]))
    app.routes.insert(0, Route("/healthz", endpoint=_healthz_endpoint, methods=["GET"]))
    return app
