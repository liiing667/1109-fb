"""Freshness lifetime, expiry-driven revalidation and old-result retirement."""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.anyio

import time


async def test_completed_artifact_has_a_queryable_finite_expiry(direct_client, store):
    artifact = store.create(artifact_id="fresh-1", body_size=512)
    before = time.time()
    await direct_client.post("/artifacts/fresh-1/generate")

    state = (await direct_client.get("/artifacts/fresh-1/state")).json()

    assert state["state"] == "complete"
    assert state["etag"] == artifact.etag
    assert state["is_fresh"] is True
    assert state["expires_at"] > before
    assert state["expires_at"] == artifact.expires_at


async def test_expired_artifact_is_revalidated_not_served_blindly(
    cached_client, direct_client, store
):
    client, transport = cached_client
    store.fresh_for_seconds = 1
    artifact = store.create(artifact_id="fresh-2", body_size=512)
    await direct_client.post("/artifacts/fresh-2/generate")

    await client.get("/artifacts/fresh-2")  # populate cache
    time.sleep(1.1)  # let the real max-age / Expires lifetime elapse

    assert artifact.is_fresh is False
    revalidated = await client.get("/artifacts/fresh-2")

    assert revalidated.status_code == 200
    assert transport.conditional_requests == 1
    assert transport.revalidations == 1
    # The 304 path restarted the freshness window.
    assert revalidated.headers["x-cache"] == "HIT"


async def test_retirement_before_first_fetch_means_404_forever(
    cached_client, direct_client, store
):
    client, _ = cached_client
    store.create(artifact_id="fresh-3", body_size=256)
    await direct_client.post("/artifacts/fresh-3/generate")
    await direct_client.delete("/artifacts/fresh-3")

    response = await client.get("/artifacts/fresh-3")
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"


async def test_unknown_artifact_is_404_and_uncacheable(direct_client):
    response = await direct_client.get("/artifacts/does-not-exist")
    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
