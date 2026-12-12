"""An aborted generator leaves a partial result with *no* formal validation.

The stream may already contain bytes, but a partial artifact never receives an
ETag, Last-Modified, expiry or cache lifetime.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.anyio


async def test_aborted_generator_keeps_partial_bytes_but_no_validator(
    direct_client, store
):
    # Abort after 3 MiB of the (default) 128 MiB body.
    artifact = store.create(artifact_id="abort-1", abort_after=3 * 1024 * 1024)
    result = (await direct_client.post("/artifacts/abort-1/generate")).json()

    assert result["state"] == "aborted"
    assert artifact.etag is None
    assert artifact.last_modified is None
    assert artifact.expires_at is None
    assert artifact.content_length == 3 * 1024 * 1024
    assert artifact.body_path is not None
    assert artifact.body_path.stat().st_size == artifact.content_length


async def test_aborted_uri_responds_503_without_validators_and_is_not_cached(
    cached_client, store
):
    client, transport = cached_client
    store.create(artifact_id="abort-2", abort_after=1024)
    await client.post("/artifacts/abort-2/generate")

    first = await client.get("/artifacts/abort-2")
    second = await client.get("/artifacts/abort-2")

    assert first.status_code == 503
    assert first.json()["status"] == "aborted"
    assert "etag" not in first.headers
    assert "last-modified" not in first.headers
    assert first.headers["cache-control"] == "no-store"

    # A conditional request against a partial result cannot answer 304: there
    # is no validator to match.
    conditional = await client.get(
        "/artifacts/abort-2", headers={"if-none-match": '"anything"'}
    )
    assert conditional.status_code == 503

    assert second.status_code == 503
    assert list(transport.stored_keys()) == []
    assert transport.hits == 0


async def test_abort_does_not_get_freshness_lifetime_even_though_bytes_were_streamed(
    direct_client, store
):
    artifact = store.create(artifact_id="abort-3", abort_after=2048)
    await direct_client.post("/artifacts/abort-3/generate")

    assert artifact.state.value == "aborted"
    assert artifact.is_fresh is False
    assert artifact.expires_at is None
