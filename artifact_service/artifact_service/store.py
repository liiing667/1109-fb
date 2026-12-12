"""Approval-download artifact store.

An artifact goes through a short lifecycle::

    PENDING  -- generator yields the full body --> COMPLETE (200, validators)
       \\
        \\-- generator raised ------------------> ABORTED  (partial body)

Only *complete* artifacts receive a strong ETag / Last-Modified validator and
a finite freshness lifetime.  Pending (HTTP 202) and aborted (partial)
responses must never be stored as reusable representations: they carry no
validator and no freshness lifetime.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

__all__ = [
    "Artifact",
    "ArtifactState",
    "ArtifactStore",
    "CHUNK_SIZE",
    "LARGE_BODY_SIZE",
]

#: 128 MiB, delivered as a stream of fixed-size chunks.
LARGE_BODY_SIZE = 128 * 1024 * 1024

#: Streaming chunk size (1 MiB): the body is never materialised in memory.
CHUNK_SIZE = 1024 * 1024


class ArtifactState(str, Enum):
    PENDING = "pending"
    COMPLETE = "complete"
    ABORTED = "aborted"


#: Callable producing the artifact byte stream; may raise to simulate abort.
ByteGenerator = Callable[[], AsyncIterator[bytes]]


@dataclass(slots=True)
class Artifact:
    """State record for one generated artifact.

    Partial results never get ``etag`` / ``last_modified`` / ``expires_at``:
    those attributes are populated exactly once, when the generator finishes
    the full body without interruption.
    """

    id: str
    state: ArtifactState = ArtifactState.PENDING
    body_path: Path | None = None
    content_length: int = 0
    etag: str | None = None
    last_modified: float | None = None
    expires_at: float | None = None
    #: Per-URI request counters, useful for parallel/polling checks.
    request_count: int = 0
    #: Number of times the byte generator was (re)started.
    generation_attempts: int = 0
    #: Abort after this many bytes (``None`` means run to completion).
    abort_after: int | None = None
    #: Optional override for the generator used by this artifact.
    generator: Callable[[], AsyncIterator[bytes]] | None = field(default=None, repr=False)
    #: Records every response the store produced, for test introspection.
    response_log: list[tuple[float, int, dict[str, str]]] = field(default_factory=list)

    @property
    def is_fresh(self) -> bool:
        """Whether a *complete* artifact is still within its lifetime."""
        if self.state is not ArtifactState.COMPLETE or self.expires_at is None:
            return False
        return time.time() < self.expires_at


def deterministic_generator(size: int = LARGE_BODY_SIZE) -> ByteGenerator:
    """Build the default deterministic 128 MiB payload generator.

    Content is deterministic per chunk position so the strong ETag of a
    completed artifact is reproducible, while only one chunk exists in memory
    at any time.
    """

    async def generate() -> AsyncIterator[bytes]:
        sent = 0
        index = 0
        while sent < size:
            n = min(CHUNK_SIZE, size - sent)
            yield (f"chunk-{index:08d}:".encode() + b"\x00" * n)[:n]
            sent += n
            index += 1

    return generate


class ArtifactStore:
    """In-memory registry of artifacts backed by streamed files on disk."""

    def __init__(self, spool_dir: Path, *, fresh_for_seconds: int = 60) -> None:
        self._artifacts: dict[str, Artifact] = {}
        self._spool_dir = Path(spool_dir)
        self._spool_dir.mkdir(parents=True, exist_ok=True)
        self.fresh_for_seconds = fresh_for_seconds
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ admin
    def create(
        self,
        *,
        artifact_id: str | None = None,
        abort_after: int | None = None,
        generator: ByteGenerator | None = None,
        body_size: int = LARGE_BODY_SIZE,
    ) -> Artifact:
        artifact_id = artifact_id or uuid.uuid4().hex
        if artifact_id in self._artifacts:
            raise KeyError(f"artifact {artifact_id!r} already exists")
        artifact = Artifact(
            id=artifact_id,
            abort_after=abort_after,
            generator=generator or deterministic_generator(body_size),
        )
        self._artifacts[artifact_id] = artifact
        self._locks[artifact_id] = asyncio.Lock()
        return artifact

    def get(self, artifact_id: str) -> Artifact | None:
        return self._artifacts.get(artifact_id)

    def require(self, artifact_id: str) -> Artifact:
        artifact = self.get(artifact_id)
        if artifact is None:
            raise KeyError(artifact_id)
        return artifact

    def retire(self, artifact_id: str) -> None:
        """Remove an old result so its URI no longer serves the artifact."""
        artifact = self._artifacts.pop(artifact_id, None)
        self._locks.pop(artifact_id, None)
        if artifact is not None and artifact.body_path is not None:
            artifact.body_path.unlink(missing_ok=True)

    # ------------------------------------------------------------- generation
    async def ensure_generated(self, artifact: Artifact) -> None:
        """Run the (possibly aborting) generator once, even under contention.

        Parallel callers wait on the same lock; while generation is in flight
        they are answered with HTTP 202, which is what makes parallel polling
        checks meaningful.
        """
        if artifact.state is not ArtifactState.PENDING:
            return
        lock = self._locks[artifact.id]
        async with lock:
            if artifact.state is ArtifactState.PENDING:
                await self._run_generator(artifact)

    async def _run_generator(self, artifact: Artifact) -> None:
        assert artifact.generator is not None
        artifact.generation_attempts += 1
        path = self._spool_dir / f"{artifact.id}.part"
        digest = hashlib.sha256()
        written = 0
        try:
            async for chunk in artifact.generator():
                if artifact.abort_after is not None and written >= artifact.abort_after:
                    raise RuntimeError("generator aborted by configuration")
                with path.open("ab") as fh:
                    fh.write(chunk)
                digest.update(chunk)
                written += len(chunk)
        except Exception:  # noqa: BLE001 - any failure means partial result
            artifact.state = ArtifactState.ABORTED
            artifact.body_path = path
            artifact.content_length = written
            # Partial results deliberately receive NO validator / expiry.
            return

        final_path = self._spool_dir / artifact.id
        path.rename(final_path)
        now = time.time()
        artifact.state = ArtifactState.COMPLETE
        artifact.body_path = final_path
        artifact.content_length = written
        artifact.etag = f'"{digest.hexdigest()}"'
        artifact.last_modified = now
        artifact.expires_at = now + self.fresh_for_seconds

    # ---------------------------------------------------------------- helpers
    def log_response(self, artifact: Artifact, status: int, headers: dict[str, str]) -> None:
        artifact.request_count += 1
        artifact.response_log.append((time.time(), status, dict(headers)))

    async def iter_body(self, artifact: Artifact) -> AsyncIterator[bytes]:
        """Yield the stored body one chunk at a time (no full read/save)."""
        if artifact.body_path is None:
            return
        with artifact.body_path.open("rb") as fh:
            while chunk := fh.read(CHUNK_SIZE):
                yield chunk
