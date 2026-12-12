"""Starlette application exposing the approval-download URI contract.

Endpoints
---------
``GET /artifacts/{id}``
    The single URI whose representation changes over time:

    * while generation is pending -> real ``202 Accepted`` (no validator,
      ``Cache-Control: no-store``);
    * once the full body exists   -> ``200 OK`` streamed in chunks, with a
      strong ``ETag``, ``Last-Modified`` and a finite ``max-age``;
    * after the generator aborted  -> ``503`` for the *partial* body, again
      with no validator and ``no-store``;
    * conditional requests with the real ETag -> ``304 Not Modified``;
    * conditional requests with an unknown/old ETag -> full ``200``.

``POST /artifacts/{id}/generate``
    Drives the pending -> complete/aborted transition (test control plane).

``POST /artifacts/{id}/retire`` / ``DELETE /artifacts/{id}``
    Retires an old result; the URI then answers ``404``.
"""

from __future__ import annotations

import tempfile
from http import HTTPStatus
from pathlib import Path

from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .http_cache import http_date
from .store import ArtifactState, ArtifactStore

__all__ = ["create_app"]


def _condition_matches(request, artifact) -> bool:
    """Evaluate ``If-None-Match`` / ``If-Modified-Since`` against the artifact."""
    if_none_match = request.headers.get("if-none-match")
    if if_none_match:
        # Support both single and comma-separated validators plus "*".
        candidates = {tag.strip() for tag in if_none_match.split(",")}
        if "*" in candidates or artifact.etag in candidates:
            return True
        return False
    ims = request.headers.get("if-modified-since")
    if ims and artifact.last_modified is not None:
        from .http_cache import parse_http_date

        ims_ts = parse_http_date(ims)
        if ims_ts is not None and artifact.last_modified <= ims_ts + 1.0:
            return True
    return False


def create_app(store: ArtifactStore | None = None) -> Starlette:
    store = store or ArtifactStore(
        Path(tempfile.mkdtemp(prefix="artifact-spool-")),
    )

    async def download(request) -> Response:
        artifact = store.get(request.path_params["artifact_id"])
        if artifact is None:
            response = JSONResponse(
                {"detail": "artifact not found or retired"},
                status_code=HTTPStatus.NOT_FOUND,
            )
            response.headers["cache-control"] = "no-store"
            return response

        if artifact.state is ArtifactState.PENDING:
            # A genuine 202: short, uncacheable, and deliberately WITHOUT an
            # ETag -- pending state has no stable representation to validate.
            response = JSONResponse(
                {"status": "pending", "artifact_id": artifact.id},
                status_code=HTTPStatus.ACCEPTED,
            )
            response.headers["cache-control"] = "no-store"
            response.headers["retry-after"] = "1"
            store.log_response(artifact, response.status_code, dict(response.headers))
            return response

        if artifact.state is ArtifactState.ABORTED:
            # Partial result: no validator, no freshness lifetime, no store.
            response = JSONResponse(
                {
                    "status": "aborted",
                    "artifact_id": artifact.id,
                    "bytes_generated": artifact.content_length,
                },
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
            )
            response.headers["cache-control"] = "no-store"
            store.log_response(artifact, response.status_code, dict(response.headers))
            return response

        # Complete artifact: only here do real validators exist.
        assert artifact.state is ArtifactState.COMPLETE
        assert artifact.etag and artifact.last_modified and artifact.expires_at

        if _condition_matches(request, artifact):
            response = Response(status_code=HTTPStatus.NOT_MODIFIED)
            response.headers["etag"] = artifact.etag
            response.headers["last-modified"] = http_date(artifact.last_modified)
            response.headers["cache-control"] = (
                f"max-age={store.fresh_for_seconds}"
            )
            response.headers["expires"] = http_date(artifact.expires_at)
            store.log_response(artifact, response.status_code, dict(response.headers))
            return response

        headers = {
            "etag": artifact.etag,
            "last-modified": http_date(artifact.last_modified),
            "cache-control": f"max-age={store.fresh_for_seconds}",
            "expires": http_date(artifact.expires_at),
            "content-length": str(artifact.content_length),
            "content-type": "application/octet-stream",
        }

        async def body_iter():
            # The 128 MiB body is streamed in 1 MiB chunks: status checks and
            # delivery never read or save a second whole copy.
            async for chunk in store.iter_body(artifact):
                yield chunk

        response = StreamingResponse(
            body_iter(),
            status_code=HTTPStatus.OK,
            headers=headers,
        )
        store.log_response(artifact, HTTPStatus.OK, headers)
        return response

    async def generate(request) -> Response:
        artifact = store.get(request.path_params["artifact_id"])
        if artifact is None:
            return JSONResponse(
                {"detail": "artifact not found"}, status_code=HTTPStatus.NOT_FOUND
            )
        await store.ensure_generated(artifact)
        return JSONResponse(
            {
                "artifact_id": artifact.id,
                "state": artifact.state.value,
                "etag": artifact.etag,
                "content_length": artifact.content_length,
                "expires_at": artifact.expires_at,
            }
        )

    async def retire(request) -> Response:
        artifact_id = request.path_params["artifact_id"]
        if store.get(artifact_id) is None:
            return JSONResponse(
                {"detail": "artifact not found"}, status_code=HTTPStatus.NOT_FOUND
            )
        store.retire(artifact_id)
        return JSONResponse({"retired": artifact_id})

    async def state(request) -> Response:
        artifact = store.get(request.path_params["artifact_id"])
        if artifact is None:
            return JSONResponse(
                {"detail": "artifact not found"}, status_code=HTTPStatus.NOT_FOUND
            )
        return JSONResponse(
            {
                "artifact_id": artifact.id,
                "state": artifact.state.value,
                "etag": artifact.etag,
                "last_modified": artifact.last_modified,
                "expires_at": artifact.expires_at,
                "content_length": artifact.content_length,
                "request_count": artifact.request_count,
                "generation_attempts": artifact.generation_attempts,
                "is_fresh": artifact.is_fresh,
            }
        )

    routes = [
        Route("/artifacts/{artifact_id}", download, methods=["GET"]),
        Route("/artifacts/{artifact_id}", retire, methods=["DELETE"]),
        Route("/artifacts/{artifact_id}/generate", generate, methods=["POST"]),
        Route("/artifacts/{artifact_id}/retire", retire, methods=["POST"]),
        Route("/artifacts/{artifact_id}/state", state, methods=["GET"]),
    ]
    return Starlette(routes=routes)
