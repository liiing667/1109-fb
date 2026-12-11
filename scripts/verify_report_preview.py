#!/usr/bin/env python3
"""Standalone verification for preview-safe Datasette report streaming.

This script exercises the contract described by the report-formatter task
without requiring the full Datasette dependency set:

* short SQLite previews read only a bounded first page;
* independent previews return the same prefix without shared cursor state;
* a formal keyset-paginated delivery returns every record once in order;
* cancelling an ASGI-style client release closes the reader callback;
* aborting a SQLite reader closes its stream/cursor resources;
* streaming a ~64 MiB dataset keeps traced Python memory in one page window.

It prints one ``REPORT_PREVIEW_CHECK_RESULT`` JSON line and exits non-zero if
any check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sqlite3
import sys
import tempfile
import tracemalloc
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "datasette_report_stream", ROOT / "datasette" / "report_stream.py"
)
assert SPEC is not None and SPEC.loader is not None
report_stream = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = report_stream
SPEC.loader.exec_module(report_stream)

ReportPage = report_stream.ReportPage
ReportStream = report_stream.ReportStream
SqlitePagedReportSource = report_stream.SqlitePagedReportSource

MEMORY_LIMIT_BYTES = 32 * 1024 * 1024


def build_dataset(path: Path, rows: int, payload_bytes: int) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA synchronous=OFF")
    connection.execute(
        "CREATE TABLE report_records ("
        "id INTEGER PRIMARY KEY, category TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    payload = "x" * payload_bytes
    connection.executemany(
        "INSERT INTO report_records (id, category, payload) VALUES (?, ?, ?)",
        (
            (record_id, f"category-{record_id % 16}", payload)
            for record_id in range(1, rows + 1)
        ),
    )
    connection.commit()
    return connection


async def check_previews_and_full_delivery(
    connection: sqlite3.Connection, rows: int, sql_log: list[str]
) -> dict[str, object]:
    source = SqlitePagedReportSource(
        connection,
        "report_records",
        columns=["id", "category", "payload"],
        order_columns=["id"],
        page_size=256,
    )

    sql_log.clear()
    first_preview = await source.preview(max_rows=8)
    first_ids = [row[0] for row in first_preview.rows]
    assert first_ids == list(range(1, 9)), first_ids
    assert first_preview.pages_read == 1
    preview_sql = [sql for sql in sql_log if "report_records" in sql]
    assert len(preview_sql) == 1, preview_sql

    sql_log.clear()
    second_preview = await source.preview(max_rows=8)
    second_ids = [row[0] for row in second_preview.rows]
    assert second_ids == first_ids
    assert second_preview.pages_read == 1

    # A third, smaller preview proves each call chooses its own bound.
    small_preview = await source.preview(max_rows=3)
    assert [row[0] for row in small_preview.rows] == [1, 2, 3]

    sql_log.clear()
    tracemalloc.start(25)
    count = 0
    expected_id = 1
    stream = source.stream(page_size=1024)
    try:
        async for row in stream:
            assert row[0] == expected_id, (count, row[0])
            expected_id += 1
            count += 1
    finally:
        await stream.aclose()
    _, peak_traced = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    assert count == rows, (count, rows)
    assert peak_traced < MEMORY_LIMIT_BYTES, peak_traced
    formal_page_queries = len(
        [sql for sql in sql_log if "report_records" in sql]
    )
    expected_pages = (rows + 1023) // 1024
    assert formal_page_queries == expected_pages, (
        formal_page_queries,
        expected_pages,
    )
    return {
        "preview_ids": first_ids,
        "independent_preview_match": second_ids == first_ids,
        "full_record_count": count,
        "full_order_exact": expected_id == rows + 1,
        "formal_page_queries": formal_page_queries,
        "peak_traced_mib": round(peak_traced / (1024 * 1024), 2),
        "memory_limit_mib": MEMORY_LIMIT_BYTES // (1024 * 1024),
    }


async def check_asgi_disconnect_isolation() -> dict[str, bool]:
    cleanup = []

    async def load_page(cursor: str | None, limit: int):
        return ReportPage([1, 2, 3], None)

    stream = ReportStream(
        load_page, page_size=3, on_close=lambda: cleanup.append(True)
    )

    async def body():
        try:
            async for row in stream:
                yield f"{row}\n"
        finally:
            await stream.aclose()

    sent_bodies: list[bytes] = []

    async def send(event: dict[str, object]) -> None:
        body_chunk = event.get("body")
        if body_chunk == b"1\n":
            raise OSError("client disconnected")
        if isinstance(body_chunk, bytes) and body_chunk:
            sent_bodies.append(body_chunk)

    async def drive() -> None:
        iterator = body().__aiter__()
        try:
            async for chunk in iterator:
                await send(
                    {
                        "type": "http.response.body",
                        "body": chunk.encode("utf-8"),
                        "more_body": True,
                    }
                )
        finally:
            await iterator.aclose()

    disconnected = False
    try:
        await drive()
    except OSError as exc:
        disconnected = "client disconnected" in str(exc)

    assert disconnected
    assert cleanup == [True]
    assert sent_bodies == []
    assert stream.closed

    # A separate observer gets its own reader and can still read the same
    # stateless page source after the cancelled observer released its resources.
    other_stream = ReportStream(load_page, page_size=3)
    other_rows = [row async for row in other_stream]
    await other_stream.aclose()
    assert other_rows == [1, 2, 3]

    return {
        "client_disconnect_cleanup": True,
        "other_observer_continues": other_rows == [1, 2, 3],
    }


async def check_sqlite_abort_releases_reader(database: Path) -> dict[str, bool]:
    source = SqlitePagedReportSource(
        str(database),
        "report_records",
        columns=["id", "category", "payload"],
        order_columns=["id"],
        page_size=1,
    )
    closed_callbacks = []
    stream = source.stream(on_close=lambda: closed_callbacks.append(True))
    iterator = stream.__aiter__()
    first_row = await iterator.__anext__()
    assert first_row[0] == 1

    await iterator.aclose()
    assert stream.closed
    assert closed_callbacks == [True]
    return {"sqlite_abort_cursor_release": True}


async def main_async(args: argparse.Namespace) -> dict[str, object]:
    with tempfile.TemporaryDirectory(prefix="report-preview-") as temporary:
        database = Path(temporary) / "report-64mib.db"
        sql_log: list[str] = []
        connection = build_dataset(database, args.rows, args.payload_bytes)
        connection.set_trace_callback(lambda sql: sql_log.append(sql))
        database_bytes = database.stat().st_size
        try:
            delivery = await check_previews_and_full_delivery(
                connection, args.rows, sql_log
            )
        finally:
            connection.close()

        abort_check = await check_sqlite_abort_releases_reader(database)

    disconnect_check = await check_asgi_disconnect_isolation()
    result = {
        "ok": True,
        "dataset_rows": args.rows,
        "payload_bytes_per_row": args.payload_bytes,
        "database_bytes": database_bytes,
        **delivery,
        **abort_check,
        **disconnect_check,
    }
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rows", type=int, default=65_536)
    parser.add_argument("--payload-bytes", type=int, default=1_000)
    args = parser.parse_args()

    try:
        result = asyncio.run(main_async(args))
    except Exception as exc:  # noqa: BLE001 - report harness result
        print(
            "REPORT_PREVIEW_CHECK_RESULT "
            + json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
        )
        raise

    print("REPORT_PREVIEW_CHECK_RESULT " + json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
