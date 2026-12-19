"""Fixture stdio MCP server returning large (>250 KB) and small ImageContent blocks."""

from __future__ import annotations

import base64
import io
import os

from fastmcp import FastMCP
from mcp.types import ImageContent
from PIL import Image

LARGE_DIMENSION = 420
SMALL_DIMENSION = 32
RGB_CHANNELS = 3
SOLID_BLUE = (32, 128, 224)

mcp = FastMCP("image-fixture")


@mcp.tool()
def large_image() -> list[ImageContent]:
    """Return a >250 KB noisy PNG image as ImageContent."""
    raw_pixels = os.urandom(LARGE_DIMENSION * LARGE_DIMENSION * RGB_CHANNELS)
    img = Image.frombytes("RGB", (LARGE_DIMENSION, LARGE_DIMENSION), raw_pixels)
    return [_encode_image_content(img)]


@mcp.tool()
def small_image() -> list[ImageContent]:
    """Return a small (<5 KB) PNG image as ImageContent."""
    img = Image.new("RGB", (SMALL_DIMENSION, SMALL_DIMENSION), color=SOLID_BLUE)
    return [_encode_image_content(img)]


def _encode_image_content(img: Image.Image) -> ImageContent:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return ImageContent(type="image", data=base64.b64encode(buf.getvalue()).decode("ascii"), mimeType="image/png")


if __name__ == "__main__":
    mcp.run(transport="stdio")
