"""Cross-platform launcher for ``mcp-local-oauth-gateway`` using a local ``.env`` file."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from mcp_local_oauth_gateway.cli import main as gateway_main

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ENV_FILE = REPO_ROOT / ".env"
REQUIRED_VARS = (
    "GITHUB_CLIENT_ID",
    "GITHUB_CLIENT_SECRET",
    "PUBLIC_URL",
    "GATEWAY_CONFIG",
    "GATEWAY_OWNER",
)
TRUTHY_VALUES = frozenset({"1", "true", "yes"})


def main(argv: list[str] | None = None) -> None:
    """Load ``.env``, validate required settings, and start ``mcp-local-oauth-gateway``."""
    args = argv if argv is not None else sys.argv[1:]
    env_file = Path(args[0]) if args else DEFAULT_ENV_FILE
    _load_env_file(env_file)
    _require_env_vars(env_file)
    gateway_main(_build_gateway_args())


def _load_env_file(env_file: Path) -> None:
    if not env_file.is_file():
        raise SystemExit(f"Missing env file at '{env_file}'. Copy .env.example to .env and fill in your values.")
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        value = raw_value.strip().strip('"').strip("'")
        if key and value:
            os.environ[key] = value


def _require_env_vars(env_file: Path) -> None:
    missing = [name for name in REQUIRED_VARS if not os.environ.get(name)]
    if missing:
        names = ", ".join(missing)
        raise SystemExit(f"Required variable(s) missing or empty in '{env_file}': {names}.")


def _build_gateway_args() -> list[str]:
    cli_args = [
        "--public-url",
        os.environ["PUBLIC_URL"],
        "--host",
        os.environ.get("GATEWAY_HOST") or "127.0.0.1",
        "--port",
        os.environ.get("GATEWAY_PORT") or "9191",
        "--config",
        os.environ["GATEWAY_CONFIG"],
        "--owner",
        os.environ["GATEWAY_OWNER"],
    ]
    if os.environ.get("EXPOSE_IMAGE_URLS", "").strip().lower() in TRUTHY_VALUES:
        cli_args.append("--expose-image-urls")
    return cli_args


if __name__ == "__main__":
    main()
