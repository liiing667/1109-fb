"""A real, RFC 9111-style HTTP cache implemented as an httpx transport.

This is *not* a test double: it parses real ``Cache-Control`` /
``Expires`` / ``ETag`` / ``Last-Modified`` headers, persists entries to disk,
decides freshness with real header math, and performs real conditional
revalidation with ``If-None-Match`` / ``If-Modified-Since``.

The rules that matter for the approval-download scenario:

* only final, successful responses (2xx with an explicit cache lifetime) are
  stored -- ``202 Accepted`` is explicitly non-cacheable (RFC 9111 §3);
* a cached entry is reused without network access while fresh;
* a stale entry triggers a conditional request, and a real ``304`` refreshes
  its lifetime while a real ``200`` replaces it;
* partial / aborted responses carry no validator and no lifetime, so they can
  never poison the cache.
"""

from __future__ import annotations

import email.utils
import json
import time
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from http import HTTPStatus
from pathlib import Path

import httpx

__all__ = ["CacheEntry", "Rfc9111CacheTransport", "parse_http_date"]


def parse_http_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return parsed.timestamp() if parsed is not None else None


def http_date(ts: float) -> str:
    return email.utils.formatdate(ts, usegmt=True)


@dataclass(slots=True)
class CacheEntry:
    """One stored response plus its freshness bookkeeping."""

    key: str
    status_code: int
    headers: list[tuple[str, str]]
    body_path: str
    stored_at: float
    freshness_lifetime: float
    etag: str | None
    last_modified: str | None

    @property
    def expires_at(self) -> float:
        return self.stored_at + self.freshness_lifetime

    def is_fresh(self, now: float | None = None) -> bool:
        return (now or time.time()) < self.expires_at


def _freshness_lifetime(headers: httpx.Headers, stored_at: float) -> float | None:
    """Return the explicit freshness lifetime, or ``None`` if not cacheable."""
    cache_control = headers.get("cache-control", "")
    directives = {
        part.strip().split("=", 1)[0].strip().lower(): (
            part.strip().split("=", 1)[1].strip().strip('"')
            if "=" in part
            else None
        )
        for part in cache_control.split(",")
        if part.strip()
    }
    if "no-store" in directives:
        return None
    if "max-age" in directives and directives["max-age"] is not None:
        try:
            return max(0.0, float(directives["max-age"]))
        except ValueError:
            return None
    expires = parse_http_date(headers.get("expires"))
    if expires is not None:
        return max(0.0, expires - stored_at)
    return None


class Rfc9111CacheTransport(httpx.BaseTransport, httpx.AsyncBaseTransport):
    """File-backed caching transport wrapping another (real network) transport."""

    #: Response status codes that RFC 9111 allows caches to store.
    CACHEABLE_STATUSES = frozenset(
        {
            HTTPStatus.OK,
            HTTPStatus.NON_AUTHORITATIVE_INFORMATION,
            HTTPStatus.MULTIPLE_CHOICES,
            HTTPStatus.MOVED_PERMANENTLY,
            HTTPStatus.NOT_FOUND,
            HTTPStatus.GONE,
        }
    )

    def __init__(
        self,
        cache_dir: Path | str,
        *,
        wrapped: httpx.BaseTransport | httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.bodies_dir = self.cache_dir / "bodies"
        self.bodies_dir.mkdir(exist_ok=True)
        self.wrapped = wrapped or httpx.HTTPTransport()
        self.hits = 0
        self.conditional_requests = 0
        self.revalidations = 0

    # ------------------------------------------------------------ persistence
    def _entry_path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def _load(self, key: str) -> CacheEntry | None:
        path = self._entry_path(key)
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        return CacheEntry(**data)

    def _store(self, key: str, response: httpx.Response) -> CacheEntry | None:
        stored_at = time.time()
        lifetime = _freshness_lifetime(response.headers, stored_at)
        etag = response.headers.get("etag")
        # Only responses with an explicit lifetime AND a strong validator are
        # stored: this keeps 202/partial responses out of the cache entirely.
        if (
            lifetime is None
            or response.status_code not in self.CACHEABLE_STATUSES
            or not etag
        ):
            return None
        body_path = self.bodies_dir / key
        body_path.write_bytes(response.content)
        entry = CacheEntry(
            key=key,
            status_code=response.status_code,
            headers=[
                (name.decode("latin-1"), value.decode("latin-1"))
                for name, value in response.headers.raw
            ],
            body_path=str(body_path),
            stored_at=stored_at,
            freshness_lifetime=lifetime,
            etag=etag,
            last_modified=response.headers.get("last-modified"),
        )
        self._save(entry)
        return entry

    def _delete(self, key: str) -> None:
        entry = self._load(key)
        if entry is not None:
            Path(entry.body_path).unlink(missing_ok=True)
        self._entry_path(key).unlink(missing_ok=True)

    def _save(self, entry: CacheEntry) -> None:
        self._entry_path(entry.key).write_text(json.dumps(asdict(entry)))

    def _cached_response(self, entry: CacheEntry, request: httpx.Request) -> httpx.Response:
        self.hits += 1
        body = Path(entry.body_path).read_bytes()
        headers = httpx.Headers(entry.headers)
        headers["x-cache"] = "HIT"
        headers["age"] = str(int(time.time() - entry.stored_at))
        return httpx.Response(
            status_code=entry.status_code,
            headers=headers,
            content=body,
            request=request,
        )

    # --------------------------------------------------------------- transport
    def _prepare_conditional(
        self, request: httpx.Request, entry: CacheEntry
    ) -> None:
        if entry.etag:
            request.headers["if-none-match"] = entry.etag
        if entry.last_modified:
            request.headers["if-modified-since"] = entry.last_modified
        self.conditional_requests += 1

    def _handle(
        self,
        request: httpx.Request,
        send,
        read,
    ) -> httpx.Response:
        key = self._cache_key(request)
        entry = self._load(key)

        if entry is not None and entry.is_fresh():
            return self._cached_response(entry, request)

        if entry is not None:
            # Stale: make a *real* conditional request.
            self._prepare_conditional(request, entry)

        response = send(request)

        if entry is not None and response.status_code == HTTPStatus.NOT_MODIFIED:
            self.revalidations += 1
            return self._revalidate(entry, request, response)

        read(response)
        if entry is not None:
            # Any non-304 answer (changed representation, 404 after
            # retirement, etc.) invalidates the previously stored result.
            self._delete(key)
        new_entry = self._store(key, response)
        response.headers["x-cache"] = "MISS" if new_entry is None else "STORE"
        return response

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if hasattr(self.wrapped, "handle_async_request"):
            raise RuntimeError(
                "this cache wraps an async transport; use an httpx.AsyncClient"
            )
        return self._handle(
            request,
            send=self.wrapped.handle_request,
            read=lambda response: response.read(),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if hasattr(self.wrapped, "handle_async_request"):
            return await self._handle_async(request)
        return self._handle(
            request,
            send=self.wrapped.handle_request,
            read=lambda response: response.read(),
        )

    async def _handle_async(self, request: httpx.Request) -> httpx.Response:
        key = self._cache_key(request)
        entry = self._load(key)

        if entry is not None and entry.is_fresh():
            return self._cached_response(entry, request)

        if entry is not None:
            self._prepare_conditional(request, entry)

        response = await self.wrapped.handle_async_request(request)

        if entry is not None and response.status_code == HTTPStatus.NOT_MODIFIED:
            self.revalidations += 1
            return self._revalidate(entry, request, response)

        await response.aread()
        if entry is not None:
            # Non-304 answers (changed body, retired URI, ...) evict the entry.
            self._delete(key)
        new_entry = self._store(key, response)
        response.headers["x-cache"] = "MISS" if new_entry is None else "STORE"
        return response

    def _revalidate(
        self,
        entry: CacheEntry,
        request: httpx.Request,
        not_modified: httpx.Response,
    ) -> httpx.Response:
        """Apply a genuine 304: merge headers and restart the lifetime."""
        now = time.time()
        merged = httpx.Headers(entry.headers)
        for name, value in not_modified.headers.raw:
            if name.lower() in {"etag", "last-modified", "cache-control", "expires", "date"}:
                merged[name] = value
        lifetime = _freshness_lifetime(merged, now)
        if lifetime is None:
            # A 304 without fresh caching directives means the entry must go.
            self._delete(entry.key)
            return self._cached_response(entry, request)
        refreshed = CacheEntry(
            key=entry.key,
            status_code=HTTPStatus.OK,
            headers=[
                (name.decode("latin-1"), value.decode("latin-1"))
                for name, value in merged.raw
            ],
            body_path=entry.body_path,
            stored_at=now,
            freshness_lifetime=lifetime,
            etag=merged.get("etag"),
            last_modified=merged.get("last-modified"),
        )
        self._save(refreshed)
        return self._cached_response(refreshed, request)

    @staticmethod
    def _cache_key(request: httpx.Request) -> str:
        import hashlib

        return hashlib.sha256(str(request.url).encode()).hexdigest()

    def stored_keys(self) -> Iterable[str]:
        return sorted(p.stem for p in self.cache_dir.glob("*.json"))
