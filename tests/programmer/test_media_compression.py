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

from local_mcp_gateway.middleware.media import MediaCompressionMiddleware, MediaCompressionPolicy, compress_image_bytes


def _noisy_png(width: int, height: int) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="PNG")
    return buf.getvalue()


def _noisy_jpeg(width: int, height: int, *, quality: int) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def test_compress_image_bytes_downscales_oversized_png() -> None:
    """Given an oversized high-dim PNG, when compressing, then smaller JPEG bytes are returned."""
    huge = _noisy_png(400, 300)

    compressed, mime = compress_image_bytes(
        huge, MediaCompressionPolicy(threshold_bytes=10, max_dimension=100, jpeg_quality=80)
    )

    assert mime == "image/jpeg"
    assert len(compressed) < len(huge)


def test_compress_image_bytes_keeps_uncompressible_jpeg() -> None:
    """Given a low-quality noisy JPEG, when re-encoding at quality 95, then original bytes return."""
    tiny_jpeg = _noisy_jpeg(64, 64, quality=10)

    unchanged, orig_mime = compress_image_bytes(tiny_jpeg, MediaCompressionPolicy(threshold_bytes=1, jpeg_quality=95))

    assert unchanged == tiny_jpeg
    assert orig_mime == "image/jpeg"


@pytest.mark.asyncio
async def test_media_middleware_preserves_empty_content() -> None:
    """Given empty tool content, when on_call_tool runs, then empty list returns unchanged."""
    middleware = MediaCompressionMiddleware(policy=MediaCompressionPolicy(threshold_bytes=10), on_compressed=None)

    async def _empty_next(_ctx: Any) -> Any:
        return SimpleNamespace(content=[])

    result = await middleware.on_call_tool(SimpleNamespace(), _empty_next)

    assert result.content == []


@pytest.mark.asyncio
async def test_media_middleware_preserves_uncompressible_jpeg() -> None:
    """Given an uncompressible JPEG, when on_call_tool runs, then original block is preserved."""
    middleware = MediaCompressionMiddleware(
        policy=MediaCompressionPolicy(threshold_bytes=10, jpeg_quality=95), on_compressed=None
    )
    img_block = ImageContent(
        type="image", data=base64.b64encode(_noisy_jpeg(64, 64, quality=10)).decode("ascii"), mimeType="image/jpeg"
    )

    async def _same_next(_ctx: Any) -> Any:
        return SimpleNamespace(content=[img_block])

    result = await middleware.on_call_tool(SimpleNamespace(), _same_next)

    assert result.content == [img_block]


@pytest.mark.asyncio
async def test_media_middleware_compresses_mixed_blocks_without_mutating_non_images() -> None:
    """Given mixed oversized images and text, when on_call_tool runs, then images compress and text stays intact."""
    middleware = MediaCompressionMiddleware(policy=MediaCompressionPolicy(threshold_bytes=10), on_compressed=None)
    huge_block = ImageContent(
        type="image", data=base64.b64encode(_noisy_png(400, 300)).decode("ascii"), mimeType="image/png"
    )
    text_block = SimpleNamespace(type="text", text="ok")

    async def _mixed_next(_ctx: Any) -> Any:
        return SimpleNamespace(content=[huge_block, huge_block, text_block])

    result = await middleware.on_call_tool(SimpleNamespace(), _mixed_next)

    assert result.content[0].mime_type == "image/jpeg"
    assert result.content[2] is text_block
