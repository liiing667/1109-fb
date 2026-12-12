"""Unit tests for the cache's header math and sync/async transport surface."""

from __future__ import annotations

import time

import httpx
import pytest

from artifact_service.http_cache import (
    Rfc9111CacheTransport,
    http_date,
    parse_http_date,
)

pytestmark = pytest.mark.anyio


def test_http_date_roundtrip():
    ts = 1_700_000_000.0
    assert parse_http_date(http_date(ts)) == ts
    assert parse_http_date(None) is None
    assert parse_http_date("not-a-date") is None


class FakeSyncTransport(httpx.BaseTransport):
    """Deterministic in-memory origin used to exercise the sync code path."""

    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, headers={"etag": '"v1"'})
        return httpx.Response(
            200,
            headers={
                "etag": '"v1"',
                "cache-control": "max-age=60",
                "last-modified": http_date(time.time()),
            },
            content=b"artifact-bytes",
        )


async def test_sync_transport_path_fresh_hit_then_conditional_304(tmp_path):
    origin = FakeSyncTransport()
    cache = Rfc9111CacheTransport(tmp_path / "cache", wrapped=origin)

    with httpx.Client(transport=cache) as client:
        first = client.get("http://origin/artifact")
        assert first.status_code == 200
        assert first.headers["x-cache"] == "STORE"

        hit = client.get("http://origin/artifact")
        assert hit.status_code == 200
        assert hit.headers["x-cache"] == "HIT"
        assert cache.hits == 1

    # Force staleness and drive the sync conditional path directly.
    key = next(iter(cache.stored_keys()))
    entry = cache._load(key)  # noqa: SLF001 - white-box freshness check
    entry.stored_at = time.time() - 120
    cache._save(entry)  # noqa: SLF001

    with httpx.Client(transport=cache) as client:
        revalidated = client.get("http://origin/artifact")
        assert revalidated.status_code == 200
        assert cache.conditional_requests == 1
        assert cache.revalidations == 1
        assert origin.calls[-1].headers["if-none-match"] == '"v1"'


async def test_no_store_and_202_responses_are_never_persisted(tmp_path):
    class NoStoreOrigin(httpx.BaseTransport):
        def handle_request(self, request):
            return httpx.Response(202, headers={"cache-control": "no-store"})

    cache = Rfc9111CacheTransport(
        tmp_path / "cache", wrapped=NoStoreOrigin()
    )
    with httpx.Client(transport=cache) as client:
        response = client.get("http://origin/pending")
        assert response.status_code == 202
    assert list(cache.stored_keys()) == []
