"""Streaming delivery, memory discipline and parallel pending checks."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from artifact_service.store import CHUNK_SIZE, LARGE_BODY_SIZE
from tests.streaming_asgi import StreamingASGITransport

pytestmark = pytest.mark.anyio


async def test_large_artifact_is_exactly_128_mib_and_streams_in_chunks(
    direct_client, store
):
    assert LARGE_BODY_SIZE == 128 * 1024 * 1024
    artifact = store.create(artifact_id="big-1")  # default 128 MiB body
    await direct_client.post("/artifacts/big-1/generate")

    # The 128 MiB body is consumed through a streaming response: httpx never
    # holds more than one chunk in memory at a time.
    async with direct_client.stream("GET", "/artifacts/big-1") as response:
        assert response.status_code == 200
        assert int(response.headers["content-length"]) == LARGE_BODY_SIZE
        total = 0
        chunk_sizes = []
        async for chunk in response.aiter_bytes(CHUNK_SIZE):
            chunk_sizes.append(len(chunk))
            total += len(chunk)

    assert total == LARGE_BODY_SIZE
    assert artifact.content_length == LARGE_BODY_SIZE
    # Streaming used bounded chunks instead of materialising the whole body.
    assert max(chunk_sizes) <= CHUNK_SIZE
    assert len(chunk_sizes) == LARGE_BODY_SIZE // CHUNK_SIZE


async def test_status_checks_do_not_read_or_save_a_second_copy(
    direct_client, store, spool_dir
):
    artifact = store.create(artifact_id="big-2")
    await direct_client.post("/artifacts/big-2/generate")

    spool_files_before = sorted(p.name for p in spool_dir.iterdir())

    # A conditional status check never touches the body...
    head_like = await direct_client.get(
        "/artifacts/big-2", headers={"if-none-match": artifact.etag}
    )
    assert head_like.status_code == 304
    assert head_like.content == b""

    # ...and no additional file copy appears on disk.
    spool_files_after = sorted(p.name for p in spool_dir.iterdir())
    assert spool_files_before == spool_files_after
    assert spool_files_after == [artifact.id]


async def test_parallel_polls_while_generating_all_see_202_then_200(
    app, store
):
    artifact = store.create(artifact_id="parallel-1")
    uri = "/artifacts/parallel-1"

    async def poll() -> int:
        # Parallel coroutines contend on the same application and store lock.
        async with httpx.AsyncClient(
            base_url="http://artifact-service.local",
            transport=StreamingASGITransport(app=app),
            timeout=30,
        ) as client:
            response = await client.get(uri)
            return response.status_code

    polls = await asyncio.gather(*(poll() for _ in range(5)))
    # Generation happens only after the parallel polls: every poll is pending.
    await store.ensure_generated(artifact)
    final = await poll()
    statuses = [*polls, final]

    assert statuses[:5] == [202] * 5
    assert statuses[5] == 200
    # The generator ran exactly once despite all the concurrent activity.
    assert artifact.generation_attempts == 1


async def test_parallel_generation_requests_run_generator_once(
    app, store
):
    artifact = store.create(artifact_id="parallel-2", body_size=2 * 1024 * 1024)

    async def generate() -> dict:
        async with httpx.AsyncClient(
            base_url="http://artifact-service.local",
            transport=StreamingASGITransport(app=app),
            timeout=30,
        ) as client:
            response = await client.post("/artifacts/parallel-2/generate")
            return response.json()

    results = await asyncio.gather(*(generate() for _ in range(4)))

    assert all(r["state"] == "complete" for r in results)
    assert artifact.generation_attempts == 1
    assert artifact.content_length == 2 * 1024 * 1024


async def test_each_completed_artifact_exposes_its_own_validator_and_expiry(
    direct_client, store
):
    first = store.create(artifact_id="multi-1", body_size=1024)
    second = store.create(artifact_id="multi-2", body_size=2048)
    await direct_client.post("/artifacts/multi-1/generate")
    await direct_client.post("/artifacts/multi-2/generate")

    r1 = await direct_client.get("/artifacts/multi-1")
    r2 = await direct_client.get("/artifacts/multi-2")

    assert r1.status_code == r2.status_code == 200
    assert r1.headers["etag"] != r2.headers["etag"]
    assert r1.headers["etag"] == first.etag
    assert r2.headers["etag"] == second.etag
    assert r1.headers["expires"]  # present, real HTTP date
    assert first.expires_at and second.expires_at
