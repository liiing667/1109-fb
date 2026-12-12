from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from artifact_service.app import create_app
from artifact_service.http_cache import Rfc9111CacheTransport
from artifact_service.store import ArtifactStore
from tests.streaming_asgi import StreamingASGITransport

# Keep all spooled 128 MiB bodies on the roomy workspace disk instead of the
# small tmpfs mounted at /tmp.
_TMP_ROOT = Path(__file__).resolve().parent.parent / ".test-tmp"
_TMP_ROOT.mkdir(exist_ok=True)
os.environ.setdefault("TMPDIR", str(_TMP_ROOT))
tempfile.tempdir = str(_TMP_ROOT)


@pytest.fixture()
def spool_dir(tmp_path: Path) -> Path:
    return tmp_path / "spool"


@pytest.fixture()
def cache_dir(tmp_path: Path) -> Path:
    return tmp_path / "http-cache"


@pytest.fixture()
def store(spool_dir: Path) -> ArtifactStore:
    return ArtifactStore(spool_dir, fresh_for_seconds=60)


@pytest.fixture()
def app(store: ArtifactStore):
    """The real ASGI application, exercised over a streaming ASGI transport.

    The production entry point in :mod:`artifact_service.__main__` serves the
    same app with a real uvicorn HTTP server; tests use an in-process ASGI
    transport (which preserves real streaming chunk boundaries) so they need
    no TCP socket while still traversing the full request/response stack.
    """
    return create_app(store)


@pytest.fixture()
async def direct_client(app) -> AsyncIterator[httpx.AsyncClient]:
    """Client without a cache -- sees the real wire responses."""
    transport = StreamingASGITransport(app=app)
    async with httpx.AsyncClient(
        base_url="http://artifact-service.local",
        transport=transport,
        timeout=30,
    ) as client:
        yield client


@pytest.fixture()
async def cached_client(
    app, cache_dir: Path
) -> AsyncIterator[tuple[httpx.AsyncClient, Rfc9111CacheTransport]]:
    """Client backed by the real, file-backed RFC 9111 cache transport."""
    transport = Rfc9111CacheTransport(
        cache_dir,
        wrapped=StreamingASGITransport(app=app),
    )
    async with httpx.AsyncClient(
        base_url="http://artifact-service.local",
        transport=transport,
        timeout=30,
    ) as client:
        yield client, transport
