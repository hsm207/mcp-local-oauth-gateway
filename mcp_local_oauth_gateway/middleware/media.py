"""Selective multimodal image compression middleware.

Internal delivery policy inside Tool Request Proxying: compresses outgoing
``ImageContent`` blocks strictly larger than ``threshold_bytes`` (default 250 KB)
only when the JPEG result is strictly smaller than the original payload.
"""

from __future__ import annotations

import base64
import binascii
import io
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import ImageContent
from PIL import Image, UnidentifiedImageError

from mcp_local_oauth_gateway.defaults import DEFAULT_MEDIA_THRESHOLD_BYTES

__all__ = [
    "DEFAULT_MEDIA_THRESHOLD_BYTES",
    "MediaCompressionMiddleware",
    "MediaCompressionPolicy",
    "compress_image_bytes",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MediaCompressionPolicy:
    """Configuration thresholds for selective JPEG image compression."""

    threshold_bytes: int = DEFAULT_MEDIA_THRESHOLD_BYTES
    max_dimension: int = 1600
    jpeg_quality: int = 80


def compress_image_bytes(
    raw_bytes: bytes,
    policy: MediaCompressionPolicy | None = None,
) -> tuple[bytes, str | None]:
    """Compress image bytes to JPEG if payload exceeds policy.threshold_bytes.

    Returns ``(bytes, mime_type)``. When unchanged, returns the original bytes and
    the detected MIME type (or ``None`` if unrecognized) instead of assuming PNG.
    """
    cfg = policy if policy is not None else MediaCompressionPolicy()
    if len(raw_bytes) <= cfg.threshold_bytes:
        return raw_bytes, _detect_mime_type(raw_bytes)

    with Image.open(io.BytesIO(raw_bytes)) as img:
        original_mime = Image.MIME.get(img.format or "")
        rgb = img.convert("RGB")
        if max(rgb.size) > cfg.max_dimension:
            rgb.thumbnail((cfg.max_dimension, cfg.max_dimension), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=cfg.jpeg_quality, optimize=True)
        compressed = buf.getvalue()
        if len(compressed) < len(raw_bytes):
            return compressed, "image/jpeg"
        return raw_bytes, original_mime


class MediaCompressionMiddleware(Middleware):
    """FastMCP middleware that compresses oversized ImageContent tool responses."""

    def __init__(
        self,
        *,
        policy: MediaCompressionPolicy | None = None,
        on_compressed: Callable[[int, int], None] | None = None,
    ) -> None:
        self.policy = policy if policy is not None else MediaCompressionPolicy()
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

        new_content: list[Any] | None = None
        for idx, block in enumerate(content):
            replacement = self._maybe_compress_block(block)
            if replacement is None:
                continue
            if new_content is None:
                new_content = list(content)
            new_content[idx] = replacement

        if new_content is not None:
            result.content = new_content
        return result

    def _maybe_compress_block(self, block: Any) -> ImageContent | None:
        if not isinstance(block, ImageContent) or not block.data:
            return None
        try:
            raw = base64.b64decode(block.data)
        except (binascii.Error, ValueError) as exc:
            logger.warning("Skipping ImageContent compression due to invalid base64 payload: %s", exc)
            return None
        if len(raw) <= self.policy.threshold_bytes:
            return None
        compressed, mime_type = compress_image_bytes(raw, self.policy)
        if len(compressed) >= len(raw) or mime_type is None:
            return None
        if self._on_compressed is not None:
            self._on_compressed(len(raw), len(compressed))
        return ImageContent(
            type="image",
            data=base64.b64encode(compressed).decode("ascii"),
            mimeType=mime_type,
        )


def _detect_mime_type(raw_bytes: bytes) -> str | None:
    """Detect the MIME type from image bytes, or return None if unrecognized."""
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            return Image.MIME.get(img.format or "")
    except (UnidentifiedImageError, OSError):
        return None
