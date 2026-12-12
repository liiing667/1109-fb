# Approval-download artifact service

A small ASGI service plus a **real, file-backed HTTP cache** that implements the
correct caching semantics for an approval-style download URI whose
representation changes while an artifact is being generated.

## The problem being guarded against

One URI is polled while a large artifact is generated:

1. while waiting, the URI returns a short **`202 Accepted`**;
2. once generation finishes, the *same* URI returns the real completed **`200`**
   with a strong validator;
3. a client that polled first and then re-requests with the validator of the
   first short response must not be trapped on a cached "still generating"
   answer;
4. if the generator aborts after emitting some bytes, the partial stream must
   not receive the freshness lifetime / validators reserved for a complete
   artifact.

## Design rules

| State | HTTP answer | `ETag` / `Last-Modified` | `Cache-Control` | Stored by cache? |
|---|---|---|---|---|
| pending | `202 Accepted` | none | `no-store` | never |
| complete | streamed `200 OK` | strong ETag + Last-Modified + `Expires` | `max-age=<lifetime>` | yes, once |
| aborted (partial) | `503 Service Unavailable` | none | `no-store` | never |
| retired / unknown | `404 Not Found` | none | `no-store` | evicts any old entry |

Conditional requests (`If-None-Match`, `If-Modified-Since`) are only
answerable with `304 Not Modified` for a **complete** artifact whose real
validator matches. An unknown/old validator yields a full fresh `200`.

### Components

- `artifact_service/store.py` — artifact lifecycle state machine. The byte
  generator streams into a spool file in 1 MiB chunks; completion is the only
  event that creates the ETag (SHA-256 over the streamed bytes),
  `Last-Modified` and `Expires`. An aborted generator keeps its partial file
  but gets none of those. An `asyncio.Lock` guarantees the generator runs once
  even under parallel requests.
- `artifact_service/app.py` — Starlette ASGI app mapping the state machine to
  the HTTP contract above. The 128 MiB body is delivered via
  `StreamingResponse`; status/conditional checks never read or copy the body.
- `artifact_service/http_cache.py` — a real RFC 9111-style cache as an httpx
  transport (sync **and** async). It parses real `Cache-Control`/`Expires`,
  persists entries and bodies to disk, serves fresh entries without network
  access, sends real conditional requests for stale entries, accepts real
  `304`s (restarting the lifetime) or replaces entries on real `200`s, and
  evicts entries when the origin answer changes (including `404` retirement).
- `artifact_service/__main__.py` — runs the same app under a real uvicorn
  HTTP server.

## Streaming / memory discipline

`LARGE_BODY_SIZE = 128 MiB`. Both generation and delivery work in 1 MiB
chunks; the full body exists exactly once (the spool file). A `304` status
check sends no body and creates no second file.

## Tests

```bash
python -m pytest tests -q
```

21 tests cover:

- genuine 202 while pending, with no validator and `no-store`;
- the 202 can never poison the on-disk cache;
- the same URI returns the completed 200, then fresh cache hits;
- genuine `304` only for the real ETag / valid `If-Modified-Since`;
- stale/old validators rejected with a full 200;
- stale cache entries revalidated with real conditional requests;
- aborted generators: partial bytes retained, zero validators/expiry,
  uncacheable, never answerable with 304;
- finite, queryable expiry per successful artifact and expiry-driven
  revalidation;
- retirement of old results (404 + cache eviction + spool cleanup);
- parallel polling (all 202, then 200) and one-shot generation under
  contention;
- exact 128 MiB streaming delivery in bounded chunks with no second copy.

The tests run the real ASGI app through an in-process streaming ASGI transport
(`tests/streaming_asgi.py`) so they work in sandboxes without TCP sockets.
Unlike httpx's stock `ASGITransport` (which buffers the whole response in
memory), this transport preserves real chunk boundaries and spools chunks to a
temporary file, keeping peak memory for the 128 MiB download at a few MiB.
`python -m artifact_service` still serves the identical application over a real
uvicorn server.
