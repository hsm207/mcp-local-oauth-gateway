"""Framework orchestration adapter for the Streamable HTTP OAuth Gateway.

By design, this module is the single FastMCP/Starlette composition adapter
wiring middleware, namespaced ProxyProviders, /metrics, and /healthz. It
never imports concrete OAuth providers; defaults come from ``defaults.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp.server.auth import AuthProvider
from fastmcp.server.providers.proxy import ProxyProvider, StatefulProxyClient
from starlette.applications import Starlette
from starlette.middleware import Middleware as ASGIMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mcp_local_oauth_gateway.core import RateLimiter, RateLimitPolicy
from mcp_local_oauth_gateway.defaults import (
    DEFAULT_ARTIFACT_TTL_SECONDS,
    DEFAULT_DCR_RATE_LIMIT_PER_MIN,
    DEFAULT_DCR_RATE_WINDOW_SECONDS,
    DEFAULT_MAX_ARTIFACTS,
    DEFAULT_MAX_CLIENTS,
    DEFAULT_MEDIA_THRESHOLD_BYTES,
    DEFAULT_READINESS_TIMEOUT_SECONDS,
    DEFAULT_STATE_PATH,
)
from mcp_local_oauth_gateway.middleware.artifacts import (
    ArtifactPolicy,
    ImageArtifactLinkMiddleware,
    ImageArtifactStore,
    build_artifact_response,
)
from mcp_local_oauth_gateway.middleware.authz import OwnerAuthzOptions, OwnerOnlyMiddleware
from mcp_local_oauth_gateway.middleware.media import MediaCompressionMiddleware, MediaCompressionPolicy
from mcp_local_oauth_gateway.middleware.rate_limit import RegisterRateLimitMiddleware
from mcp_local_oauth_gateway.observability import (
    ObservabilityRecorder,
    ObservedRouteOptions,
    RequestObservabilityMiddleware,
    build_healthz_response,
    build_metrics_response,
)
from mcp_local_oauth_gateway.supervisor import (
    StdioServerConfig,
    StreamableHttpServerConfig,
    UpstreamServerConfig,
)

__all__ = [
    "GatewayConfig",
    "GatewayRuntimeOptions",
    "create_gateway_app",
    "create_gateway_server",
    "make_http_client_factory",
    "make_stateful_client_factory",
    "make_stdio_client_factory",
]

ClientFactory = Callable[[], Client[Any]]
ReadinessProbe = Callable[[], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class GatewayConfig:
    """Immutable runtime configuration for the Local-to-Remote MCP OAuth Gateway."""

    public_url: str
    server: UpstreamServerConfig
    host: str = "127.0.0.1"
    port: int = 9191
    name: str = "mcp-local-oauth-gateway"
    allowed_owners: tuple[str, ...] | list[str] = field(default_factory=tuple)
    state_path: Path = DEFAULT_STATE_PATH
    max_clients: int = DEFAULT_MAX_CLIENTS
    media_threshold_bytes: int = DEFAULT_MEDIA_THRESHOLD_BYTES
    enable_media_compression: bool = True
    expose_image_urls: bool = False
    artifact_ttl_seconds: int = DEFAULT_ARTIFACT_TTL_SECONDS
    max_artifacts: int = DEFAULT_MAX_ARTIFACTS

    @property
    def stateless_http(self) -> bool:
        """Return True when the configured upstream server does not keep state."""
        return not self.server.stateful


@dataclass(frozen=True, slots=True)
class GatewayRuntimeOptions:
    """Optional runtime wiring and transport options for ``create_gateway_app``."""

    auth_provider: AuthProvider | None = None
    client_factories: dict[str, ClientFactory] | None = None
    observability: ObservabilityRecorder | None = None
    readiness_probes: dict[str, ReadinessProbe] | None = None
    readiness_timeout_seconds: float = DEFAULT_READINESS_TIMEOUT_SECONDS
    artifact_store: ImageArtifactStore | None = None


def create_gateway_app(
    config: GatewayConfig,
    options: GatewayRuntimeOptions | None = None,
) -> Starlette:
    """Build the Starlette ASGI application serving /mcp, OAuth 2.1, /metrics, and /healthz."""
    opts = options if options is not None else GatewayRuntimeOptions()
    recorder = opts.observability if opts.observability is not None else ObservabilityRecorder()
    factories = _resolve_factories(config, opts.client_factories)
    artifact_store = _resolve_artifact_store(config, opts.artifact_store, recorder)
    resolved_opts = GatewayRuntimeOptions(
        auth_provider=opts.auth_provider,
        client_factories=opts.client_factories,
        observability=recorder,
        readiness_probes=opts.readiness_probes,
        readiness_timeout_seconds=opts.readiness_timeout_seconds,
        artifact_store=artifact_store,
    )
    mcp = create_gateway_server(config, resolved_opts)
    extra_middleware = _build_middleware(config, tuple(factories.keys()), resolved_opts)
    app = mcp.http_app(
        path="/mcp",
        transport="streamable-http",
        stateless_http=config.stateless_http,
        middleware=extra_middleware,
    )
    probes = (
        opts.readiness_probes
        if opts.readiness_probes is not None
        else {name: _default_probe(factory) for name, factory in factories.items()}
    )
    _register_operational_routes(app, probes, resolved_opts)
    return app


def create_gateway_server(
    config: GatewayConfig,
    options: GatewayRuntimeOptions | None = None,
) -> FastMCP:
    """Create the FastMCP proxy server aggregating namespaced upstream providers."""
    opts = options if options is not None else GatewayRuntimeOptions()
    mcp = FastMCP(name=config.name, auth=opts.auth_provider)
    artifact_store = _resolve_artifact_store(config, opts.artifact_store, opts.observability)
    if config.enable_media_compression:
        mcp.add_middleware(
            MediaCompressionMiddleware(
                policy=MediaCompressionPolicy(threshold_bytes=config.media_threshold_bytes),
                on_compressed=opts.observability.record_compression if opts.observability else None,
            )
        )
    if artifact_store is not None:
        mcp.add_middleware(ImageArtifactLinkMiddleware(store=artifact_store, public_url=config.public_url))
    for server_name, factory in _resolve_proxy_factories(config, opts).items():
        mcp.add_provider(ProxyProvider(factory), namespace=server_name)
    return mcp


def make_stateful_client_factory(server_cfg: UpstreamServerConfig) -> ClientFactory:
    """Build a proxy factory that keeps one upstream session per gateway connection."""
    if isinstance(server_cfg, StreamableHttpServerConfig):
        transport = StreamableHttpTransport(url=server_cfg.url, headers=server_cfg.headers or None)
    else:
        transport = StdioTransport(
            command=server_cfg.command,
            args=server_cfg.args,
            env=server_cfg.env or None,
            cwd=server_cfg.cwd,
        )
    return StatefulProxyClient(transport).new_stateful


def make_stdio_client_factory(server_cfg: StdioServerConfig) -> ClientFactory:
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


def make_http_client_factory(server_cfg: StreamableHttpServerConfig) -> ClientFactory:
    """Build a client factory connecting via Streamable HTTP to a local upstream MCP server."""

    def _factory() -> Client[Any]:
        return Client(StreamableHttpTransport(url=server_cfg.url, headers=server_cfg.headers or None))

    return _factory


def _resolve_artifact_store(
    config: GatewayConfig,
    artifact_store: ImageArtifactStore | None,
    recorder: ObservabilityRecorder | None = None,
) -> ImageArtifactStore | None:
    if artifact_store is not None:
        return artifact_store
    if not config.expose_image_urls:
        return None
    policy = ArtifactPolicy(
        ttl_seconds=config.artifact_ttl_seconds,
        max_artifacts=config.max_artifacts,
    )
    on_event = recorder.record_artifact_event if recorder is not None else None
    return ImageArtifactStore(policy=policy, on_event=on_event)


def _resolve_proxy_factories(config: GatewayConfig, opts: GatewayRuntimeOptions) -> dict[str, ClientFactory]:
    if opts.client_factories is not None:
        return opts.client_factories
    if not config.stateless_http:
        return {config.server.name: make_stateful_client_factory(config.server)}
    return _resolve_factories(config, None)


def _resolve_factories(
    config: GatewayConfig,
    client_factories: dict[str, ClientFactory] | None,
) -> dict[str, ClientFactory]:
    if client_factories is not None:
        return client_factories
    server = config.server
    factory = (
        make_http_client_factory(server)
        if isinstance(server, StreamableHttpServerConfig)
        else make_stdio_client_factory(server)
    )
    return {server.name: factory}


def _build_middleware(
    config: GatewayConfig,
    backend_names: tuple[str, ...],
    opts: GatewayRuntimeOptions,
) -> list[ASGIMiddleware]:
    recorder = opts.observability
    assert recorder is not None
    middleware: list[ASGIMiddleware] = [
        ASGIMiddleware(
            RequestObservabilityMiddleware,
            recorder=recorder,
            options=ObservedRouteOptions(backend_names=backend_names, observed_paths=("/mcp",)),
        )
    ]
    if opts.auth_provider is not None or config.allowed_owners:
        middleware.append(
            ASGIMiddleware(
                OwnerOnlyMiddleware,
                allowed_owners=config.allowed_owners,
                options=OwnerAuthzOptions(
                    protected_paths=("/mcp",),
                    on_auth_failure=recorder.record_auth_failure,
                ),
            )
        )
    if opts.auth_provider is not None:
        middleware.append(
            ASGIMiddleware(
                RegisterRateLimitMiddleware,
                limiter=RateLimiter(
                    RateLimitPolicy(
                        max_requests=DEFAULT_DCR_RATE_LIMIT_PER_MIN,
                        window_seconds=DEFAULT_DCR_RATE_WINDOW_SECONDS,
                    )
                ),
                on_rate_limited=lambda _ip, retry_after: recorder.record_dcr_event(
                    "rate_limited", client_id=f"retry_after={retry_after}s"
                ),
            )
        )
    return middleware


def _register_operational_routes(
    app: Starlette,
    probes: dict[str, ReadinessProbe],
    opts: GatewayRuntimeOptions,
) -> None:
    recorder = opts.observability
    assert recorder is not None

    async def _metrics_endpoint(_request: Request) -> Response:
        return build_metrics_response(recorder.metrics)

    async def _healthz_endpoint(_request: Request) -> Response:
        return await build_healthz_response(probes, timeout_seconds=opts.readiness_timeout_seconds)

    app.routes.insert(0, Route("/metrics", endpoint=_metrics_endpoint, methods=["GET"]))
    app.routes.insert(0, Route("/healthz", endpoint=_healthz_endpoint, methods=["GET"]))
    if opts.artifact_store is not None:
        store = opts.artifact_store

        async def _artifact_endpoint(request: Request) -> Response:
            return build_artifact_response(store, request.path_params["artifact_id"])

        app.routes.insert(0, Route("/artifacts/{artifact_id}", endpoint=_artifact_endpoint, methods=["GET"]))


def _default_probe(factory: ClientFactory) -> ReadinessProbe:
    async def _probe() -> Any:
        async with factory() as client:
            return await client.list_tools()

    return _probe
