import asyncio
import sqlite3

import pytest

from datasette.report_stream import (
    PagedReportSource,
    ReportPage,
    ReportStream,
    SqlitePagedReportSource,
)


class OffsetPageSource:
    """A cursor-as-offset page source with optional blocking."""

    def __init__(self, records, page_size=3, block_cursor=None):
        self.records = records
        self.page_size = page_size
        self.block_cursor = block_cursor
        self.queries = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.active = 0
        self.cancelled_pages = 0

    async def load_page(self, cursor, limit):
        start = int(cursor or 0)
        self.queries.append((cursor, limit))

        if self.block_cursor is not None and start == self.block_cursor:
            self.active += 1
            self.entered.set()
            try:
                await self.release.wait()
            finally:
                self.active -= 1
                self.cancelled_pages += 1

        end = min(start + limit, len(self.records))
        rows = self.records[start:end]
        return ReportPage(
            rows=rows,
            next_cursor=str(end) if end < len(self.records) else None,
        )


def run(coro):
    return asyncio.run(coro)


async def collect(stream):
    return [row async for row in stream]


def test_preview_does_not_consume_formal_output():
    source = PagedReportSource(
        OffsetPageSource(list(range(12)), page_size=3).load_page,
        page_size=3,
    )

    preview = run(source.preview(max_rows=2))
    assert preview.rows == [0, 1]
    assert preview.pages_read == 1
    assert preview.replay() == [0, 1]

    formal = run(collect(source.stream()))
    assert formal == list(range(12))


def test_preview_respects_page_and_row_bounds():
    page_source = OffsetPageSource(list(range(20)), page_size=4)
    source = PagedReportSource(page_source.load_page, page_size=4)

    preview = run(source.preview(max_rows=7, max_pages=2))
    assert preview.rows == list(range(7))
    assert preview.pages_read == 2
    assert page_source.queries == [(None, 4), ("4", 4)]

    short = run(source.preview(max_rows=2, max_pages=1))
    assert short.rows == [0, 1]
    assert page_source.queries[-1] == (None, 2)


def test_independent_previews_do_not_share_cursor_state():
    page_source = OffsetPageSource(list(range(9)), page_size=3)
    source = PagedReportSource(page_source.load_page, page_size=3)

    first = run(source.preview(max_rows=3))
    second = run(source.preview(max_rows=3))

    assert first.rows == second.rows == [0, 1, 2]
    assert page_source.queries == [(None, 3), (None, 3)]


def test_cancelled_preview_releases_its_reader_and_other_reader_continues():
    page_source = OffsetPageSource(
        list(range(10)), page_size=2, block_cursor=2
    )

    async def scenario():
        preview = ReportStream(
            page_source.load_page, page_size=2, max_rows=10
        )
        preview_task = asyncio.create_task(collect(preview))
        await asyncio.wait_for(page_source.entered.wait(), timeout=1)

        preview_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview_task
        await preview.aclose()

        # The blocked preview's loader observed cancellation and released its
        # page; the shared stateless source can still serve a new reader.
        assert page_source.cancelled_pages == 1
        assert preview.closed is True

        formal_source = PagedReportSource(page_source.load_page, page_size=3)
        formal = await collect(formal_source.stream())
        return formal, page_source.queries

    formal, queries = run(scenario())
    assert formal == list(range(10))
    assert (None, 3) in queries
    assert ("3", 3) in queries
    assert ("6", 3) in queries


def test_sqlite_preview_and_full_pagination_use_same_order(tmp_path):
    database = tmp_path / "reports.db"
    connection = sqlite3.connect(database)
    connection.execute(
        "CREATE TABLE reports ("
        "id INTEGER PRIMARY KEY, category TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    connection.executemany(
        "INSERT INTO reports (id, category, payload) VALUES (?, ?, ?)",
        [(i, f"cat-{i % 4}", f"payload-{i}") for i in range(1, 26)],
    )
    connection.commit()
    connection.close()

    source = SqlitePagedReportSource(
        str(database),
        "reports",
        columns=["id", "category", "payload"],
        order_columns=["id"],
        page_size=7,
    )

    first_preview = run(source.preview(max_rows=4))
    assert [row[0] for row in first_preview.rows] == [1, 2, 3, 4]
    assert first_preview.pages_read == 1

    second_preview = run(source.preview(max_rows=2))
    assert [row[0] for row in second_preview.rows] == [1, 2]

    async def full_delivery():
        stream = source.stream()
        ids = []
        try:
            async for row in stream:
                ids.append(row[0])
        finally:
            await stream.aclose()
        return ids

    assert run(full_delivery()) == list(range(1, 26))


def test_sqlite_source_rejects_invalid_bounds():
    with pytest.raises(ValueError):
        ReportStream(lambda cursor, limit: None, page_size=0)
    with pytest.raises(ValueError):
        PagedReportSource(lambda cursor, limit: None, page_size=0)
    with pytest.raises(ValueError):
        SqlitePagedReportSource(":memory:", "reports", columns=[])
    with pytest.raises(ValueError):
        SqlitePagedReportSource(
            ":memory:", "reports", columns=["id"], order_columns=["missing"]
        )
