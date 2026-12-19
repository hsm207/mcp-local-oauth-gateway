"""Subprocess launcher for the Tier 3-local application test."""

from __future__ import annotations

import sys

from local_mcp_gateway import cli
from tests.conftest import install_fake_github_http

if __name__ == "__main__":
    install_fake_github_http(prefix="e2e")
    cli.main(sys.argv[1:])
