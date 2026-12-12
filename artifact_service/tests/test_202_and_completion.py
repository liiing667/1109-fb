"""The pending 202 must never be cached or carry a validator.

Reproduces the reported bug: a client polls one URI while generation is in
flight, gets a short 202, and later must receive the real completed 200 --
not a cached "still generating" answer.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.anyio

from artifact_service.store import ArtifactState


async def test_pending_response_is_a_real_202_without_validator(direct_client, store):
    artifact = store.create(artifact_id="job-1")

    response = await direct_client.get("/artifacts/job-1")

    assert response.status_code == 202
    assert response.json() == {"status": "pending", "artifact_id": "job-1"}
    # The pending representation has no validator and must not be stored.
    assert "etag" not in response.headers
    assert "last-modified" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["retry-after"] == "1"
    assert artifact.state is ArtifactState.PENDING


async def test_202_is_never_cached_even_by_a_real_http_cache(cached_client, store):
    client, transport = cached_client
    store.create(artifact_id="job-2")

    first = await client.get("/artifacts/job-2")
    second = await client.get("/artifacts/job-2")

    assert first.status_code == 202
    assert second.status_code == 202
    # Nothing was written to the on-disk cache: 202 + no-store cannot poison it.
    assert list(transport.stored_keys()) == []
    assert transport.hits == 0


async def test_same_uri_returns_the_completed_200_after_generation(
    cached_client, direct_client, store
):
    client, transport = cached_client
    store.create(artifact_id="job-3")

    # First contact while pending: a short, uncacheable 202.
    pending = await client.get("/artifacts/job-3")
    assert pending.status_code == 202

    # Generation completes; the *same* URI now serves the real artifact.
    generated = await direct_client.post("/artifacts/job-3/generate")
    assert generated.status_code == 200
    assert generated.json()["state"] == "complete"

    completed = await client.get("/artifacts/job-3")
    assert completed.status_code == 200
    assert completed.headers["x-cache"] in {"MISS", "STORE"}
    assert "etag" in completed.headers
    assert "last-modified" in completed.headers
    assert "max-age=" in completed.headers["cache-control"]

    # A subsequent poll is served from the real cache while fresh, and the
    # client is never stuck on the stale "generating" answer.
    cached = await client.get("/artifacts/job-3")
    assert cached.status_code == 200
    assert cached.headers["x-cache"] == "HIT"
    assert transport.hits == 1


async def test_retired_uri_404s_and_evicts_cached_result(
    cached_client, direct_client, store
):
    client, _transport = cached_client
    artifact = store.create(artifact_id="job-4")
    store.fresh_for_seconds = 0  # cached entries require revalidation
    await direct_client.post("/artifacts/job-4/generate")

    cached_once = await client.get("/artifacts/job-4")
    assert cached_once.status_code == 200

    retired = await direct_client.post("/artifacts/job-4/retire")
    assert retired.status_code == 200
    assert store.get("job-4") is None

    gone = await client.get("/artifacts/job-4")
    assert gone.status_code == 404
    assert gone.headers["cache-control"] == "no-store"
    # The spooled body file was removed as part of retirement.
    assert artifact.body_path is not None
    assert not artifact.body_path.exists()
