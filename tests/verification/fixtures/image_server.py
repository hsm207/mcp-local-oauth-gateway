"""Fixture stdio MCP server returning large (>250 KB) and small ImageContent blocks."""

from __future__ import annotations

import base64
import io
import os

from fastmcp import FastMCP
from mcp.types import ImageContent
from PIL import Image

mcp = FastMCP("image-fixture")


def _encode_png(width: int, height: int, *, noisy: bool) -> str:
    if noisy:
        raw_pixels = os.urandom(width * height * 3)
        img = Image.frombytes("RGB", (width, height), raw_pixels)
    else:
        img = Image.new("RGB", (width, height), color=(32, 128, 224))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


@mcp.tool()
def large_image() -> list[ImageContent]:
    """Return a >250 KB noisy PNG image as ImageContent."""
    data = _encode_png(420, 420, noisy=True)
    return [ImageContent(type="image", data=data, mimeType="image/png")]


@mcp.tool()
def small_image() -> list[ImageContent]:
    """Return a small (<5 KB) PNG image as ImageContent."""
    data = _encode_png(32, 32, noisy=False)
    return [ImageContent(type="image", data=data, mimeType="image/png")]


if __name__ == "__main__":
    mcp.run(transport="stdio")
