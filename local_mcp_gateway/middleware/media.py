"""Selective multimodal image compression middleware (ADR-07).

Inspects outgoing ImageContent blocks returned by tools and downscales/compresses
images exceeding the configured byte threshold (default >250 KB) to reduce
tunnel latency without degrading small UI captures.
"""

from __future__ import annotations

import base64
import io
import logging
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import ImageContent
from PIL import Image, UnidentifiedImageError

from local_mcp_gateway.defaults import DEFAULT_MEDIA_THRESHOLD_BYTES

logger = logging.getLogger(__name__)


def _detect_mime_type(raw_bytes: bytes) -> str | None:
    """Detect the MIME type from image bytes, or return None if unrecognized."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            return Image.MIME.get(img.format or "")
    except (UnidentifiedImageError, OSError):
        return None


def compress_image_bytes(
    raw_bytes: bytes,
    *,
    threshold_bytes: int = DEFAULT_MEDIA_THRESHOLD_BYTES,
    max_dimension: int = 1600,
    jpeg_quality: int = 80,
) -> tuple[bytes, str | None]:
    """Compress image bytes to JPEG if payload exceeds threshold_bytes.

    Returns (bytes, mime_type). When unchanged, returns the original bytes and
    the detected MIME type (or None if unrecognized) instead of assuming PNG.
    """
    if len(raw_bytes) <= threshold_bytes:
        return raw_bytes, _detect_mime_type(raw_bytes)

    with Image.open(io.BytesIO(raw_bytes)) as img:
        original_mime = Image.MIME.get(img.format or "")
        rgb = img.convert("RGB")
        if max(rgb.size) > max_dimension:
            rgb.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        compressed = buf.getvalue()
        if len(compressed) < len(raw_bytes):
            return compressed, "image/jpeg"
        return raw_bytes, original_mime


class MediaCompressionMiddleware(Middleware):
    """FastMCP middleware that compresses oversized ImageContent tool responses."""

    def __init__(
        self,
        *,
        threshold_bytes: int = DEFAULT_MEDIA_THRESHOLD_BYTES,
        max_dimension: int = 1600,
        jpeg_quality: int = 80,
        on_compressed: Any | None = None,
    ) -> None:
        self.threshold_bytes = threshold_bytes
        self.max_dimension = max_dimension
        self.jpeg_quality = jpeg_quality
        self._on_compressed = on_compressed

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        result = await call_next(context)
        content = getattr(result, "content", None)
        if not content:
            return result

        for idx, block in enumerate(content):
            if isinstance(block, ImageContent) and block.data:
                try:
                    raw = base64.b64decode(block.data)
                except Exception as exc:
                    logger.warning("Skipping ImageContent compression due to invalid base64 payload: %s", exc)
                    continue
                if len(raw) > self.threshold_bytes:
                    compressed, mime_type = compress_image_bytes(
                        raw,
                        threshold_bytes=self.threshold_bytes,
                        max_dimension=self.max_dimension,
                        jpeg_quality=self.jpeg_quality,
                    )
                    if len(compressed) < len(raw) and mime_type is not None:
                        content[idx] = ImageContent(
                            type="image",
                            data=base64.b64encode(compressed).decode("ascii"),
                            mimeType=mime_type,
                        )
                        if self._on_compressed is not None:
                            self._on_compressed(len(raw), len(compressed))
        return result
