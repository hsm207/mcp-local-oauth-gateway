"""CLI composition root for the Local-to-Remote MCP OAuth Gateway."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable
from pathlib import Path

import uvicorn
from fastmcp.server.auth import AuthProvider

from mcp_local_oauth_gateway.auth.github import GitHubAuthConfig, HardenedGitHubProvider
from mcp_local_oauth_gateway.defaults import DEFAULT_STATE_PATH
from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.observability import (
    ObservabilityRecorder,
    configure_json_logging,
    configure_otel_tracing,
)
from mcp_local_oauth_gateway.supervisor import StdioServerConfig, load_mcp_servers_config

LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")

ProviderFactory = Callable[[GatewayConfig, Callable[..., None] | None], AuthProvider]


def main(argv: list[str] | None = None) -> None:
    """Parse arguments, assemble the gateway app, and run uvicorn on loopback."""
    parser = build_parser()
    args = parser.parse_args(argv)
    servers = load_mcp_servers_config(args.config)
    config = build_gateway_config(args, servers, parser=parser)

    configure_json_logging()
    configure_otel_tracing()
    recorder = ObservabilityRecorder()
    auth_provider = build_auth_provider(args, config, on_dcr_event=recorder.record_dcr_event)
    app = create_gateway_app(
        config,
        GatewayRuntimeOptions(auth_provider=auth_provider, observability=recorder),
    )
    uvicorn.run(app, host=config.host, port=config.port)


def build_gateway_config(
    args: argparse.Namespace,
    servers: list[StdioServerConfig],
    *,
    parser: argparse.ArgumentParser | None = None,
) -> GatewayConfig:
    """Validate loopback-only binding and construct an immutable GatewayConfig."""
    if args.host not in LOOPBACK_HOSTS:
        msg = "Gateway requires binding to loopback (127.0.0.1, localhost, or ::1)."
        if parser is not None:
            parser.error(msg)
        raise ValueError(msg)

    return GatewayConfig(
        public_url=args.public_url.rstrip("/"),
        host=args.host,
        port=args.port,
        servers=tuple(servers),
        allowed_owners=tuple(args.owner),
        state_path=args.state_path,
        media_threshold_bytes=args.media_threshold_kb * 1024,
        expose_image_urls=args.expose_image_urls,
    )


def build_auth_provider(
    args: argparse.Namespace,
    config: GatewayConfig,
    *,
    on_dcr_event: Callable[..., None] | None = None,
) -> AuthProvider:
    """Resolve and construct the configured OAuth 2.1 provider from the registry."""
    factory = AUTH_PROVIDER_FACTORIES.get(args.auth)
    if factory is None:
        supported = ", ".join(sorted(AUTH_PROVIDER_FACTORIES))
        raise SystemExit(f"Unsupported auth mode '{args.auth}'. Supported: {supported}.")
    return factory(config, on_dcr_event)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-local-oauth-gateway",
        description="Expose local stdio MCP servers over Streamable HTTP with OAuth 2.1 + PKCE.",
    )
    _add_server_args(parser)
    _add_auth_args(parser)
    return parser


def _build_github_provider(
    config: GatewayConfig,
    on_dcr_event: Callable[..., None] | None,
) -> AuthProvider:
    client_id = os.environ.get("GITHUB_CLIENT_ID")
    client_secret = os.environ.get("GITHUB_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SystemExit("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must be set for --auth github.")
    return HardenedGitHubProvider(
        GitHubAuthConfig(
            client_id=client_id,
            client_secret=client_secret,
            base_url=config.public_url,
            state_path=config.state_path,
            on_dcr_event=on_dcr_event,
        )
    )


AUTH_PROVIDER_FACTORIES: dict[str, ProviderFactory] = {
    "github": _build_github_provider,
}


def _add_server_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--public-url",
        required=True,
        help="Static HTTPS base URL of your tunnel (e.g. https://mcp.example.com).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9191,
        help="Loopback bind port (default: 9191).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to mcpServers JSON configuration file.",
    )
    parser.add_argument(
        "--media-threshold-kb",
        type=int,
        default=250,
        help="Compress ImageContent payloads larger than this threshold in KB (default: 250).",
    )
    parser.add_argument(
        "--expose-image-urls",
        action="store_true",
        help="Append short-lived unguessable /artifacts/<token> URLs for ImageContent blocks.",
    )


def _add_auth_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--auth",
        choices=tuple(AUTH_PROVIDER_FACTORIES),
        default="github",
        help="Authentication provider mode (currently supported: github).",
    )
    parser.add_argument(
        "--owner",
        action="append",
        required=True,
        help="Allowed single-owner identity (GitHub login or numeric user ID). Repeatable.",
    )
    parser.add_argument(
        "--state-path",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help=f"Encrypted state file path (default: {DEFAULT_STATE_PATH}).",
    )


if __name__ == "__main__":
    main()
