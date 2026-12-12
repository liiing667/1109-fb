"""Only genuine validators of completed artifacts may yield a 304."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.anyio

import time

from artifact_service.http_cache import http_date


async def test_if_none_match_with_real_etag_returns_304(direct_client, store):
    artifact = store.create(artifact_id="etag-1")
    await direct_client.post("/artifacts/etag-1/generate")
    etag = artifact.etag

    response = await direct_client.get(
        "/artifacts/etag-1", headers={"if-none-match": etag}
    )

    assert response.status_code == 304
    assert response.content == b""
    assert response.headers["etag"] == etag
    assert "last-modified" in response.headers
    assert "max-age=" in response.headers["cache-control"]


async def test_stale_etag_is_rejected_with_a_full_200(direct_client, store):
    artifact = store.create(artifact_id="etag-2")
    await direct_client.post("/artifacts/etag-2/generate")

    response = await direct_client.get(
        "/artifacts/etag-2", headers={"if-none-match": '"the-old-retired-etag"'}
    )

    assert response.status_code == 200
    assert response.headers["etag"] == artifact.etag
    assert len(response.content) == artifact.content_length


async def test_if_modified_since_before_completion_returns_full_body(direct_client, store):
    artifact = store.create(artifact_id="etag-3")
    before = time.time() - 10
    await direct_client.post("/artifacts/etag-3/generate")

    modified = await direct_client.get(
        "/artifacts/etag-3",
        headers={"if-modified-since": http_date(before)},
    )
    assert modified.status_code == 200

    not_modified = await direct_client.get(
        "/artifacts/etag-3",
        headers={"if-modified-since": http_date(artifact.last_modified)},
    )
    assert not_modified.status_code == 304


async def test_real_cache_revalidates_stale_entry_with_conditional_request(
    cached_client, direct_client, store, cache_dir
):
    client, transport = cached_client
    store.fresh_for_seconds = 0  # entries are stale immediately after storage
    artifact = store.create(artifact_id="etag-4")
    await direct_client.post("/artifacts/etag-4/generate")

    first = await client.get("/artifacts/etag-4")
    assert first.status_code == 200
    assert first.headers["x-cache"] in {"MISS", "STORE"}

    second = await client.get("/artifacts/etag-4")
    # The cache issued a real conditional request and accepted a real 304.
    assert second.status_code == 200
    assert second.headers["x-cache"] == "HIT"
    assert transport.conditional_requests == 1
    assert transport.revalidations == 1

    # The conditional request really carried the stored strong validator.
    logged = artifact.response_log[-1]
    assert logged[1] == 304


async def test_cache_replaces_entry_when_revalidation_returns_real_200(
    cached_client, direct_client, store
):
    client, transport = cached_client
    store.fresh_for_seconds = 0
    artifact = store.create(artifact_id="etag-5", body_size=4096)
    await direct_client.post("/artifacts/etag-5/generate")
    original_etag = artifact.etag

    await client.get("/artifacts/etag-5")  # store the first representation

    # Simulate the resource changing: replace the artifact with a new body.
    store.retire("etag-5")
    replacement = store.create(artifact_id="etag-5", body_size=8192)
    await direct_client.post("/artifacts/etag-5/generate")
    assert replacement.etag != original_etag

    response = await client.get("/artifacts/etag-5")
    assert response.status_code == 200
    assert response.headers["etag"] == replacement.etag
    assert transport.conditional_requests == 1
    assert transport.revalidations == 0  # the answer was a real 200, not 304
