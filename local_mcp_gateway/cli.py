"""CLI entrypoint for the Local-to-Remote MCP OAuth Gateway (ADR-04, ADR-05)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import uvicorn
from fastmcp.server.auth import AuthProvider

from local_mcp_gateway.auth.github import DEFAULT_STATE_PATH, HardenedGitHubProvider
from local_mcp_gateway.gateway import GatewayConfig, create_gateway_app
from local_mcp_gateway.supervisor import load_mcp_servers_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="local-mcp-gateway",
        description="Expose local stdio MCP servers over Streamable HTTP with OAuth 2.1 + PKCE.",
    )
    parser.add_argument(
        "--public-url",
        required=True,
        help="Static HTTPS base URL of your tunnel (e.g. https://mcp.example.com).",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback bind host (default: 127.0.0.1; ADR-04).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=9191,
        help="Loopback bind port (default: 9191; ADR-04).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        required=True,
        help="Path to mcpServers JSON configuration file (ADR-01).",
    )
    parser.add_argument(
        "--auth",
        choices=("github",),
        default="github",
        help="Authentication provider mode (currently supported: github; ADR-02).",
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
    parser.add_argument(
        "--media-threshold-kb",
        type=int,
        default=250,
        help="Compress ImageContent payloads larger than this threshold in KB (default: 250).",
    )
    return parser


def build_auth_provider(
    args: argparse.Namespace,
    config: GatewayConfig,
    *,
    on_dcr_event: object | None = None,
) -> AuthProvider:
    """Construct the configured OAuth 2.1 auth provider from CLI args."""
    if args.auth != "github":
        raise SystemExit(f"Unsupported auth mode '{args.auth}'. Only 'github' is implemented.")

    client_id = os.environ.get("GITHUB_CLIENT_ID")
    client_secret = os.environ.get("GITHUB_CLIENT_SECRET")
    if not client_id or not client_secret:
        raise SystemExit("GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET must be set for --auth github.")

    return HardenedGitHubProvider(
        client_id=client_id,
        client_secret=client_secret,
        base_url=config.public_url,
        state_path=config.state_path,
        on_dcr_event=on_dcr_event,
    )


def main(argv: list[str] | None = None) -> None:
    from local_mcp_gateway.observability import ObservabilityRecorder, configure_json_logging

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.host not in ("127.0.0.1", "localhost", "::1"):
        parser.error("ADR-04 requires binding to loopback (127.0.0.1, localhost, or ::1).")

    configure_json_logging()
    recorder = ObservabilityRecorder()
    servers = load_mcp_servers_config(args.config)
    config = GatewayConfig(
        public_url=args.public_url.rstrip("/"),
        host=args.host,
        port=args.port,
        servers=servers,
        allowed_owners=args.owner,
        state_path=args.state_path,
        media_threshold_bytes=args.media_threshold_kb * 1024,
    )

    auth_provider = build_auth_provider(args, config, on_dcr_event=recorder.record_dcr_event)
    app = create_gateway_app(config, auth_provider=auth_provider, observability=recorder)
    uvicorn.run(app, host=config.host, port=config.port)


if __name__ == "__main__":
    main()
