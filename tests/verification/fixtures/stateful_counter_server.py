"""Fixture stdio MCP server that keeps a counter in memory across tool calls."""

from __future__ import annotations

from fastmcp import FastMCP

mcp = FastMCP("stateful-counter-fixture")
_count = 0


@mcp.tool()
def increment() -> int:
    """Increment the in-memory counter and return the new value."""
    global _count
    _count += 1
    return _count


if __name__ == "__main__":
    mcp.run(transport="stdio")
