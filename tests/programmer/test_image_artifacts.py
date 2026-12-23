"""Programmer tests for short-lived capability URLs over ImageContent responses."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from mcp.types import ImageContent, TextContent

from mcp_local_oauth_gateway.cli import build_gateway_config, build_parser
from mcp_local_oauth_gateway.gateway import GatewayConfig, GatewayRuntimeOptions, create_gateway_app
from mcp_local_oauth_gateway.middleware.artifacts import (
    ArtifactPolicy,
    ImageArtifactLinkMiddleware,
    ImageArtifactStore,
    build_artifact_response,
)
from mcp_local_oauth_gateway.observability import ObservabilityRecorder
from tests.conftest import make_test_server_config

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png"
PUBLIC_URL = "https://gw.example.com"
HTTP_OK = 200
HTTP_NOT_FOUND = 404
TTL_SECONDS = 60
CAPACITY_TWO = 2


def test_store_returns_bytes_while_live() -> None:
    """Given a stored PNG, When read before TTL, Then bytes and MIME match."""
    store = _make_store(ttl_seconds=TTL_SECONDS, max_artifacts=CAPACITY_TWO)

    artifact_id = _store_png(store)

    assert artifact_id.endswith(".png")
    assert store.get(artifact_id) == (PNG_BYTES, "image/png")


def test_store_expires_entry_after_ttl() -> None:
    """Given a stored PNG, When clock reaches TTL, Then get returns None."""
    clock = _ManualClock()
    store = _make_store(ttl_seconds=TTL_SECONDS, max_artifacts=CAPACITY_TWO, clock=clock)
    artifact_id = _store_png(store)

    clock.now += TTL_SECONDS

    assert store.get(artifact_id) is None


def test_store_evicts_lru_entry_at_capacity() -> None:
    """Given a full store after touching first, When storing third, Then second is evicted."""
    store = _make_store(ttl_seconds=TTL_SECONDS, max_artifacts=CAPACITY_TWO)
    first = _store_png(store)
    second = store.store(b"two", "image/jpeg")
    store.get(first)

    store.store(b"three", "image/webp")

    assert second is not None and store.get(second) is None


def test_store_evicts_expired_entries_on_write() -> None:
    """Given an expired entry, When a new item is stored, Then the expired entry is purged."""
    clock = _ManualClock()
    store = _make_store(ttl_seconds=TTL_SECONDS, max_artifacts=CAPACITY_TWO, clock=clock)
    first = _store_png(store)
    clock.now += TTL_SECONDS

    store.store(b"fresh", "image/gif")

    assert store.get(first) is None


def test_store_rejects_disallowed_mime_and_empty_bytes() -> None:
    """Given disallowed MIME or empty payload, When storing, Then None is returned."""
    store = ImageArtifactStore()

    bad_mime = store.store(b"payload", "text/html")
    empty = store.store(b"", "image/png")

    assert bad_mime is None
    assert empty is None


def test_store_returns_none_for_missing_artifact() -> None:
    """Given an unknown artifact ID, When reading, Then None is returned."""
    store = ImageArtifactStore()

    assert store.get("missing.png") is None


@pytest.mark.asyncio
async def test_middleware_preserves_image_and_appends_artifact_url() -> None:
    """Given mixed content blocks, When tool returns, Then image stays and URL text is appended."""
    middleware = ImageArtifactLinkMiddleware(store=ImageArtifactStore(), public_url=f"{PUBLIC_URL}/")
    result, image_block = _make_mixed_result()

    updated = await middleware.on_call_tool(_fake_ctx(), _return_result(result))

    meta = json.loads(updated.content[-1].text)
    assert updated.content[1] is image_block
    assert meta["image_url"].startswith(f"{PUBLIC_URL}/artifacts/")
    assert meta["bytes"] == len(PNG_BYTES)


@pytest.mark.asyncio
async def test_middleware_returns_unchanged_result_when_no_images() -> None:
    """Given empty or text-only content, When tool returns, Then result object is unchanged."""
    middleware = ImageArtifactLinkMiddleware(store=ImageArtifactStore(), public_url=PUBLIC_URL)
    empty = SimpleNamespace(content=[])
    text_only = SimpleNamespace(content=[TextContent(type="text", text="hello")])

    assert await middleware.on_call_tool(_fake_ctx(), _return_result(empty)) is empty
    assert await middleware.on_call_tool(_fake_ctx(), _return_result(text_only)) is text_only


def test_build_artifact_response_serves_bytes_with_security_headers() -> None:
    """Given a live artifact, When served, Then 200 and anti-cache/nosniff headers are returned."""
    store = ImageArtifactStore()
    artifact_id = _store_png(store)

    resp = build_artifact_response(store, artifact_id)

    assert resp.status_code == HTTP_OK
    assert resp.body == PNG_BYTES
    assert resp.headers["cache-control"] == "no-store"
    assert resp.headers["x-content-type-options"] == "nosniff"


def test_build_artifact_response_returns_404_for_unknown_id() -> None:
    """Given an unknown artifact ID, When served, Then 404 is returned."""
    store = ImageArtifactStore()

    resp = build_artifact_response(store, "does-not-exist.png")

    assert resp.status_code == HTTP_NOT_FOUND


@pytest.mark.asyncio
async def test_gateway_serves_live_artifact_when_enabled() -> None:
    """Given expose_image_urls=True, When fetching a live token, Then 200 returns its bytes."""
    store = ImageArtifactStore()
    artifact_id = _store_png(store)
    app = _make_artifact_app(enabled=True, store=store)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get(f"/artifacts/{artifact_id}")

    assert resp.status_code == HTTP_OK
    assert resp.content == PNG_BYTES


@pytest.mark.asyncio
async def test_gateway_returns_404_when_artifact_route_disabled() -> None:
    """Given expose_image_urls=False, When fetching /artifacts, Then 404 is returned."""
    app = _make_artifact_app(enabled=False, store=None)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/artifacts/unknown.png")

    assert resp.status_code == HTTP_NOT_FOUND


def test_gateway_builds_default_artifact_store_when_enabled() -> None:
    """Given expose_image_urls=True without injected store, When building app, Then route exists."""
    app = _make_artifact_app(enabled=True, store=None)

    assert any(getattr(route, "path", None) == "/artifacts/{artifact_id}" for route in app.routes)


def test_store_emits_lifecycle_observability_events() -> None:
    """Given store/serve/miss/evict transitions, When rendering metrics, Then all counters appear."""
    prom = _exercise_lifecycle_events()

    assert 'gateway_artifact_events_total{event="stored",reason="ok"} 4' in prom
    assert 'gateway_artifact_events_total{event="served",reason="ok"} 1' in prom
    assert 'gateway_artifact_events_total{event="miss",reason="not_found"} 1' in prom
    assert 'gateway_artifact_events_total{event="miss",reason="expired"} 1' in prom
    assert 'gateway_artifact_events_total{event="evicted",reason="lru"} 2' in prom
    assert 'gateway_artifact_events_total{event="evicted",reason="ttl"} 1' in prom


def test_cli_parses_expose_image_urls_flag() -> None:
    """Given --expose-image-urls CLI flag, When building config, Then expose_image_urls is True."""
    parser = build_parser()
    args = parser.parse_args(
        ["--public-url", PUBLIC_URL, "--config", "mcp.json", "--owner", "octocat", "--expose-image-urls"]
    )

    cfg = build_gateway_config(args, make_test_server_config(), parser=parser)

    assert cfg.expose_image_urls is True


class _ManualClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def _make_store(
    *,
    ttl_seconds: int = TTL_SECONDS,
    max_artifacts: int = CAPACITY_TWO,
    clock: _ManualClock | None = None,
) -> ImageArtifactStore:
    policy = ArtifactPolicy(ttl_seconds=ttl_seconds, max_artifacts=max_artifacts)
    return ImageArtifactStore(policy=policy, clock=clock or _ManualClock())


def _store_png(store: ImageArtifactStore) -> str:
    artifact_id = store.store(PNG_BYTES, "image/png")
    assert artifact_id is not None
    return artifact_id


def _make_mixed_result() -> tuple[Any, ImageContent]:
    encoded = base64.b64encode(PNG_BYTES).decode("ascii")
    image_block = ImageContent(type="image", data=encoded, mimeType="image/png")
    result = SimpleNamespace(
        content=[
            TextContent(type="text", text="caption"),
            image_block,
            ImageContent(type="image", data="!!!invalid!!!", mimeType="image/png"),
            ImageContent(type="image", data=encoded, mimeType="image/svg+xml"),
        ]
    )
    return result, image_block


def _make_artifact_app(*, enabled: bool, store: ImageArtifactStore | None) -> Any:
    return create_gateway_app(
        GatewayConfig(public_url=PUBLIC_URL, server=make_test_server_config(), expose_image_urls=enabled),
        GatewayRuntimeOptions(artifact_store=store, readiness_probes={}),
    )


def _exercise_lifecycle_events() -> str:
    clock = _ManualClock()
    recorder = ObservabilityRecorder()
    store = ImageArtifactStore(
        policy=ArtifactPolicy(ttl_seconds=TTL_SECONDS, max_artifacts=1),
        clock=clock,
        on_event=recorder.record_artifact_event,
    )
    first = _store_png(store)
    store.get(first)
    store.get("missing.png")
    store.store(b"next", "image/jpeg")
    clock.now += TTL_SECONDS
    store.store(b"later", "image/webp")
    expired = store.store(b"last", "image/gif")
    assert expired is not None
    clock.now += TTL_SECONDS
    store.get(expired)
    return recorder.metrics.render_prometheus()


def _fake_ctx() -> Any:
    return SimpleNamespace()


def _return_result(result: Any) -> Any:
    async def _call_next(_ctx: Any) -> Any:
        return result

    return _call_next
