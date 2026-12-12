"""An ASGI transport that streams response bodies instead of buffering them.

httpx's stock ``ASGITransport`` collects every ``http.response.body`` message
into a list before building the response, which would hide the service's
streaming memory discipline behind a 128 MiB in-memory buffer.  This transport
lets the application run as a background task, spools body chunks to a
temporary file, and later streams that file back to the caller in bounded
chunks -- so a 128 MiB response is never held whole in memory.
"""

from __future__ import annotations

import asyncio
import tempfile
import typing
from pathlib import Path

import httpx
from httpx._content import AsyncIteratorByteStream


class StreamingASGITransport(httpx.AsyncBaseTransport):
    def __init__(self, app, raise_app_exceptions: bool = True) -> None:
        self.app = app
        self.raise_app_exceptions = raise_app_exceptions

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "headers": [(k.lower(), v) for (k, v) in request.headers.raw],
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "server": (request.url.host, request.url.port),
            "client": ("127.0.0.1", 12345),
            "root_path": "",
        }

        started: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        finished: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        status_holder: dict[str, typing.Any] = {}
        spool = Path(tempfile.mkstemp(prefix="asgi-stream-")[1])
        request_seen = False

        async def receive() -> dict[str, typing.Any]:
            nonlocal request_seen
            # Real ASGI servers return the request body once, then only return
            # http.disconnect; Starlette's StreamingResponse races on this.
            if not request_seen:
                request_seen = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Event().wait()  # pragma: no cover - blocks until cancel
            return {"type": "http.disconnect"}  # pragma: no cover

        async def send(message: dict[str, typing.Any]) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["headers"] = message.get("headers", [])
                if not started.done():
                    started.set_result(None)
            elif message["type"] == "http.response.body":
                body = message.get("body", b"")
                if body:
                    with spool.open("ab") as fh:
                        fh.write(body)
                if not message.get("more_body", False) and not finished.done():
                    finished.set_result(None)

        async def run_app() -> None:
            try:
                await self.app(scope, receive, send)
            except Exception as exc:  # noqa: BLE001
                if not started.done():
                    started.set_exception(exc)
                if self.raise_app_exceptions:
                    raise
            finally:
                if not finished.done():
                    finished.set_result(None)

        async def body_iter() -> typing.AsyncIterator[bytes]:
            await finished
            try:
                if not spool.exists():
                    # Empty-bodied responses (202, 304, 404, 503...).
                    return
                with spool.open("rb") as fh:
                    while chunk := fh.read(1024 * 1024):
                        yield chunk
            finally:
                spool.unlink(missing_ok=True)

        asyncio.create_task(run_app())
        await started

        async def cleanup_empty_spool() -> None:
            await finished
            if spool.exists() and spool.stat().st_size == 0:
                spool.unlink(missing_ok=True)

        asyncio.create_task(cleanup_empty_spool())
        return httpx.Response(
            status_code=status_holder["status"],
            headers=status_holder["headers"],
            stream=AsyncIteratorByteStream(body_iter()),
            request=request,
        )
