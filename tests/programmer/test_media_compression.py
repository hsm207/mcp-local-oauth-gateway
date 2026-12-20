"""Programmer tests for selective multimodal image compression policy."""

from __future__ import annotations

import base64
import io
import os
from types import SimpleNamespace
from typing import Any

import pytest
from mcp.types import ImageContent
from PIL import Image

from mcp_local_oauth_gateway.middleware.media import (
    MediaCompressionMiddleware,
    MediaCompressionPolicy,
    compress_image_bytes,
)

LARGE_SIZE = (400, 300)
SMALL_SIZE = (64, 64)
LOW_JPEG_QUALITY = 10
HIGH_JPEG_QUALITY = 95
DEFAULT_JPEG_QUALITY = 80
TINY_THRESHOLD_BYTES = 10
MAX_THUMB_DIMENSION = 100
RGB_CHANNELS = 3


def test_compress_image_bytes_downscales_oversized_png() -> None:
    """Given an oversized high-dim PNG, when compressing, then smaller JPEG bytes are returned."""
    huge = _noisy_image(LARGE_SIZE, "PNG")
    policy = MediaCompressionPolicy(
        threshold_bytes=TINY_THRESHOLD_BYTES, max_dimension=MAX_THUMB_DIMENSION, jpeg_quality=DEFAULT_JPEG_QUALITY
    )

    compressed, mime = compress_image_bytes(huge, policy)

    assert mime == "image/jpeg"
    assert len(compressed) < len(huge)


def test_compress_image_bytes_keeps_uncompressible_jpeg() -> None:
    """Given a low-quality noisy JPEG, when re-encoding at quality 95, then original bytes return."""
    tiny_jpeg = _noisy_image(SMALL_SIZE, "JPEG", quality=LOW_JPEG_QUALITY)
    policy = MediaCompressionPolicy(threshold_bytes=1, jpeg_quality=HIGH_JPEG_QUALITY)

    unchanged, orig_mime = compress_image_bytes(tiny_jpeg, policy)

    assert unchanged == tiny_jpeg
    assert orig_mime == "image/jpeg"


@pytest.mark.asyncio
async def test_media_middleware_preserves_empty_content() -> None:
    """Given empty tool content, when on_call_tool runs, then empty list returns unchanged."""
    middleware = MediaCompressionMiddleware(
        policy=MediaCompressionPolicy(threshold_bytes=TINY_THRESHOLD_BYTES), on_compressed=None
    )

    result = await middleware.on_call_tool(SimpleNamespace(), _returning([]))

    assert result.content == []


@pytest.mark.asyncio
async def test_media_middleware_preserves_uncompressible_jpeg() -> None:
    """Given an uncompressible JPEG, when on_call_tool runs, then original block is preserved."""
    middleware = MediaCompressionMiddleware(
        policy=MediaCompressionPolicy(threshold_bytes=TINY_THRESHOLD_BYTES, jpeg_quality=HIGH_JPEG_QUALITY),
        on_compressed=None,
    )
    img_block = _image_block(_noisy_image(SMALL_SIZE, "JPEG", quality=LOW_JPEG_QUALITY), "image/jpeg")

    result = await middleware.on_call_tool(SimpleNamespace(), _returning([img_block]))

    assert result.content == [img_block]


@pytest.mark.asyncio
async def test_media_middleware_compresses_mixed_blocks_without_mutating_non_images() -> None:
    """Given mixed oversized images and text, when on_call_tool runs, then images compress and text stays intact."""
    middleware = MediaCompressionMiddleware(
        policy=MediaCompressionPolicy(threshold_bytes=TINY_THRESHOLD_BYTES), on_compressed=None
    )
    huge_block = _image_block(_noisy_image(LARGE_SIZE, "PNG"), "image/png")
    text_block = SimpleNamespace(type="text", text="ok")

    result = await middleware.on_call_tool(SimpleNamespace(), _returning([huge_block, huge_block, text_block]))

    assert result.content[0].mime_type == "image/jpeg"
    assert result.content[2] is text_block


def _noisy_image(size: tuple[int, int], fmt: str, quality: int | None = None) -> bytes:
    buf = io.BytesIO()
    width, height = size
    img = Image.frombytes("RGB", size, os.urandom(width * height * RGB_CHANNELS))
    if quality is None:
        img.save(buf, format=fmt)
    else:
        img.save(buf, format=fmt, quality=quality)
    return buf.getvalue()


def _image_block(raw: bytes, mime_type: str) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType=mime_type)


def _returning(content: list[Any]) -> Any:
    async def _next(_ctx: Any) -> Any:
        return SimpleNamespace(content=content)

    return _next
