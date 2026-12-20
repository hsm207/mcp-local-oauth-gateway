"""Short-lived, 256-bit random capability URLs (300s TTL) for MCP ``ImageContent`` blocks.

Opt-in delivery adapter for Remote AI Clients whose MCP bridge strips inline
``type: "image"`` content blocks (e.g. Google Gemini Web App) while still
allowing outbound HTTPS fetches from a sandbox. Original ``ImageContent``
blocks are always preserved for spec-compliant clients.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.types import ImageContent, TextContent
from starlette.responses import Response

from mcp_local_oauth_gateway.defaults import DEFAULT_ARTIFACT_TTL_SECONDS, DEFAULT_MAX_ARTIFACTS

__all__ = [
    "ALLOWED_IMAGE_EXTENSIONS",
    "ArtifactPolicy",
    "ImageArtifactLinkMiddleware",
    "ImageArtifactStore",
    "build_artifact_response",
]

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTENSIONS: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
}


@dataclass(frozen=True, slots=True)
class ArtifactPolicy:
    """Retention and capacity bounds for ephemeral image artifact URLs."""

    ttl_seconds: int = DEFAULT_ARTIFACT_TTL_SECONDS
    max_artifacts: int = DEFAULT_MAX_ARTIFACTS


@dataclass(frozen=True, slots=True)
class _ArtifactEntry:
    data: bytes
    mime_type: str
    expires_at: float


class ImageArtifactStore:
    """Bounded, TTL-enforcing in-memory store keyed by high-entropy capability tokens."""

    def __init__(
        self,
        *,
        policy: ArtifactPolicy | None = None,
        clock: Callable[[], float] = time.monotonic,
        on_event: Callable[..., None] | None = None,
    ) -> None:
        self.policy = policy if policy is not None else ArtifactPolicy()
        self._clock = clock
        self._on_event = on_event
        self._entries: OrderedDict[str, _ArtifactEntry] = OrderedDict()

    def store(self, data: bytes, mime_type: str) -> str | None:
        """Persist bytes under a fresh unguessable token, or return None for disallowed MIME."""
        ext = ALLOWED_IMAGE_EXTENSIONS.get(mime_type)
        if ext is None or not data:
            return None
        now = self._clock()
        self._evict_expired(now)
        while len(self._entries) >= self.policy.max_artifacts:
            self._entries.popitem(last=False)
            self._emit("evicted", reason="lru")
        artifact_id = f"{secrets.token_urlsafe(32)}.{ext}"
        self._entries[artifact_id] = _ArtifactEntry(
            data=data,
            mime_type=mime_type,
            expires_at=now + self.policy.ttl_seconds,
        )
        self._emit(
            "stored",
            mime_type=mime_type,
            bytes=len(data),
            ttl_seconds=self.policy.ttl_seconds,
        )
        return artifact_id

    def get(self, artifact_id: str) -> tuple[bytes, str] | None:
        """Return ``(bytes, mime_type)`` for a live token, or ``None`` if missing/expired."""
        entry = self._entries.get(artifact_id)
        if entry is None:
            self._emit("miss", reason="not_found")
            return None
        if self._clock() >= entry.expires_at:
            self._entries.pop(artifact_id, None)
            self._emit("miss", reason="expired")
            return None
        self._entries.move_to_end(artifact_id)
        self._emit("served", mime_type=entry.mime_type, bytes=len(entry.data))
        return entry.data, entry.mime_type

    def _evict_expired(self, now: float) -> None:
        expired = [key for key, entry in self._entries.items() if now >= entry.expires_at]
        for key in expired:
            self._entries.pop(key, None)
            self._emit("evicted", reason="ttl")

    def _emit(self, event: str, *, reason: str = "ok", **details: Any) -> None:
        if self._on_event is not None:
            self._on_event(event, reason=reason, details=details or None)


class ImageArtifactLinkMiddleware(Middleware):
    """Append a short-lived capability URL ``TextContent`` block for each ``ImageContent``."""

    def __init__(self, *, store: ImageArtifactStore, public_url: str) -> None:
        self._store = store
        self._public_url = public_url.rstrip("/")

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        result = await call_next(context)
        content = getattr(result, "content", None)
        if not content:
            return result

        appended: list[TextContent] = []
        for block in content:
            link_block = self._maybe_build_link_block(block)
            if link_block is not None:
                appended.append(link_block)

        if appended:
            result.content = [*content, *appended]
        return result

    def _maybe_build_link_block(self, block: Any) -> TextContent | None:
        if not isinstance(block, ImageContent) or not block.data:
            return None
        try:
            raw = base64.b64decode(block.data)
        except (binascii.Error, ValueError) as exc:
            logger.warning("Skipping artifact URL due to invalid base64 payload: %s", exc)
            return None
        artifact_id = self._store.store(raw, block.mime_type)
        if artifact_id is None:
            return None
        payload = {
            "image_url": f"{self._public_url}/artifacts/{artifact_id}",
            "mime_type": block.mime_type,
            "bytes": len(raw),
            "expires_in_seconds": self._store.policy.ttl_seconds,
        }
        return TextContent(type="text", text=json.dumps(payload))


def build_artifact_response(store: ImageArtifactStore, artifact_id: str) -> Response:
    """Serve an ephemeral image artifact with strict anti-caching and nosniff headers."""
    found = store.get(artifact_id)
    if found is None:
        return Response(status_code=404)
    data, mime_type = found
    return Response(
        content=data,
        media_type=mime_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
