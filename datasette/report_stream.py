"""Bounded, preview-safe pagination for report formatters.

Datasette's output renderers normally receive a :class:`~datasette.renderer.RowStream`
for one HTTP response.  The helpers in this module are for report workflows
that need both a short preview and a complete ordered delivery, or several
independent observers of the same paginated data.

The important invariants are:

* a preview gets its own reader/cursor and never advances the reader used by
  the formal output;
* every record is delivered once, in the source's stable order;
* pages are materialized one at a time, so a large table does not require
  the whole result set to be resident;
* cancelling or closing one reader releases only that reader's cursor and
  cleanup callback.

The module has no third-party dependencies so the pagination contract can be
exercised directly against SQLite as well as through Datasette's ASGI stack.
"""

from __future__ import annotations

import inspect
import json
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Generic, TypeVar

T = TypeVar("T")

PageLoader = Callable[[str | None, int], Awaitable["ReportPage[T] | Sequence[T] | None"]]
CloseCallback = Callable[[], Awaitable[None] | None]


@dataclass(slots=True)
class ReportPage(Generic[T]):
    """One materialized page and the cursor needed for the next page."""

    rows: list[T]
    next_cursor: str | None = None
    close_callback: CloseCallback | None = None

    async def aclose(self) -> None:
        if self.close_callback is None:
            return
        result = self.close_callback()
        if inspect.isawaitable(result):
            await result


@dataclass(slots=True)
class ReportPreview(Generic[T]):
    """The bounded rows read by a preview and how many pages it consumed."""

    rows: list[T]
    pages_read: int
    rows_read: int

    def replay(self) -> list[T]:
        """Return a copy of the previewed rows."""
        return list(self.rows)


class ReportStream(Generic[T]):
    """An independent, bounded async reader over paginated report pages.

    Instances are single readers.  Create a new :class:`ReportStream` for each
    preview or formal output so cancellation of one consumer cannot move the
    cursor used by another consumer.
    """

    def __init__(
        self,
        load_page: PageLoader[T],
        *,
        page_size: int = 100,
        max_rows: int | None = None,
        max_pages: int | None = None,
        on_close: CloseCallback | None = None,
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        if max_rows is not None and max_rows < 0:
            raise ValueError("max_rows must be non-negative")
        if max_pages is not None and max_pages < 0:
            raise ValueError("max_pages must be non-negative")

        self._load_page = load_page
        self._page_size = page_size
        self._max_rows = max_rows
        self._max_pages = max_pages
        self._on_close = on_close

        self._cursor: str | None = None
        self._closed = False
        self.pages_read = 0
        self.rows_read = 0

    @property
    def closed(self) -> bool:
        return self._closed

    async def pages(self) -> AsyncIterator[list[T]]:
        """Yield pages in source order, applying the reader's bounds."""
        try:
            while not self._closed:
                if self._max_pages is not None and self.pages_read >= self._max_pages:
                    break
                if self._max_rows is not None and self.rows_read >= self._max_rows:
                    break

                page = await self._load_page(self._cursor, self._page_size)
                if page is None:
                    break

                if isinstance(page, ReportPage):
                    rows = list(page.rows)
                    next_cursor = page.next_cursor
                    page_close = page.aclose
                else:
                    rows = list(page)
                    next_cursor = None
                    page_close = None

                self.pages_read += 1

                if self._max_rows is not None:
                    remaining = self._max_rows - self.rows_read
                    if remaining <= 0:
                        break
                    rows = rows[:remaining]

                if rows:
                    self.rows_read += len(rows)
                    try:
                        yield rows
                    finally:
                        # The rows have already been materialized.  Release a
                        # page-level SQLite cursor as soon as this page has
                        # been consumed, including when the consumer cancels.
                        if page_close is not None:
                            await page_close()

                self._cursor = next_cursor
                if next_cursor is None:
                    break
        finally:
            await self.aclose()

    async def rows(self) -> AsyncIterator[T]:
        """Yield individual rows in their true order."""
        try:
            async for page in self.pages():
                for row in page:
                    yield row
        finally:
            # Closing the row iterator (for example when a client disconnects
            # or a preview task is cancelled) releases reader resources even if
            # the nested page generator has not yet been garbage collected.
            await self.aclose()

    def __aiter__(self) -> AsyncIterator[T]:
        return self.rows()

    async def aclose(self) -> None:
        """Release reader-owned resources exactly once."""
        if self._closed:
            return
        self._closed = True
        if self._on_close is None:
            return
        result = self._on_close()
        if inspect.isawaitable(result):
            await result


class PagedReportSource(Generic[T]):
    """A stateless page loader factory.

    The supplied loader receives the opaque cursor returned by the previous
    page.  It must not keep reader position in shared mutable state; each
    :meth:`stream` call gets its own :class:`ReportStream` and cursor.
    """

    def __init__(
        self, load_page: PageLoader[T] | None = None, *, page_size: int = 100
    ) -> None:
        if page_size < 1:
            raise ValueError("page_size must be at least 1")
        self._load_page = load_page
        self.page_size = page_size

    def stream(
        self,
        *,
        page_size: int | None = None,
        max_rows: int | None = None,
        max_pages: int | None = None,
        on_close: CloseCallback | None = None,
    ) -> ReportStream[T]:
        if self._load_page is None:
            raise NotImplementedError("subclasses must provide stream()")
        return ReportStream(
            self._load_page,
            page_size=page_size or self.page_size,
            max_rows=max_rows,
            max_pages=max_pages,
            on_close=on_close,
        )

    async def preview(
        self,
        *,
        max_rows: int | None = 5,
        max_pages: int = 1,
    ) -> ReportPreview[T]:
        """Read one bounded preview without affecting a later formal stream."""
        preview_page_size = self.page_size
        if max_rows is not None:
            preview_page_size = min(preview_page_size, max(max_rows, 1))

        stream = self.stream(
            page_size=preview_page_size,
            max_rows=max_rows,
            max_pages=max_pages,
        )
        rows: list[T] = []
        try:
            async for row in stream:
                rows.append(row)
        finally:
            await stream.aclose()
        return ReportPreview(
            rows=rows,
            pages_read=stream.pages_read,
            rows_read=stream.rows_read,
        )


def quote_identifier(name: str) -> str:
    """Quote a SQLite identifier, doubling embedded double quotes."""
    return '"' + name.replace('"', '""') + '"'


class SqlitePagedReportSource(PagedReportSource[tuple[Any, ...]]):
    """A keyset-paginated SQLite source used by the verification harness.

    Each stream owns its connection and cursor.  The cursor is closed when the
    stream finishes, is bounded, or is cancelled.  Pages are fetched with one
    extra row so callers can distinguish the final page without an extra
    count query.
    """

    def __init__(
        self,
        database: str | sqlite3.Connection,
        table: str,
        *,
        columns: Sequence[str] = ("id",),
        order_columns: Sequence[str] | None = None,
        page_size: int = 100,
        where_sql: str = "",
        parameters: Sequence[Any] = (),
    ) -> None:
        self.database = database
        self.table = table
        self.columns = tuple(columns)
        self.order_columns = tuple(order_columns or columns)
        self.where_sql = where_sql.strip()
        self.parameters = tuple(parameters)

        if not self.columns:
            raise ValueError("columns must not be empty")
        if not self.order_columns:
            raise ValueError("order_columns must not be empty")
        if not set(self.order_columns).issubset(self.columns):
            raise ValueError("order_columns must be included in columns")

        select_columns = ", ".join(quote_identifier(c) for c in self.columns)
        order_by = ", ".join(quote_identifier(c) for c in self.order_columns)
        self._select_base_sql = (
            f"SELECT {select_columns} FROM {quote_identifier(table)}"
        )
        if self.where_sql:
            self._select_base_sql += f" WHERE {self.where_sql}"
        self._select_sql = f"{self._select_base_sql} ORDER BY {order_by}"

        key_placeholders = ", ".join("?" for _ in self.order_columns)
        key_columns = ", ".join(quote_identifier(c) for c in self.order_columns)
        keyset_clause = f"({key_columns}) > ({key_placeholders})"
        if self.where_sql:
            self._keyset_sql = (
                f"{self._select_base_sql} AND {keyset_clause} ORDER BY {order_by}"
            )
        else:
            self._keyset_sql = (
                f"{self._select_base_sql} WHERE {keyset_clause} ORDER BY {order_by}"
            )

        super().__init__(page_size=page_size)

    def _connect(self) -> sqlite3.Connection:
        if isinstance(self.database, sqlite3.Connection):
            return self.database
        return sqlite3.connect(self.database)

    def stream(  # type: ignore[override]
        self,
        *,
        page_size: int | None = None,
        max_rows: int | None = None,
        max_pages: int | None = None,
        on_close: CloseCallback | None = None,
    ) -> ReportStream[tuple[Any, ...]]:
        connection = self._connect()
        cursor = connection.cursor()
        owns_connection = not isinstance(self.database, sqlite3.Connection)

        async def load_page(
            cursor_token: str | None, limit: int
        ) -> ReportPage[tuple[Any, ...]]:
            if cursor_token is None:
                sql = f"{self._select_sql} LIMIT ?"
                params: list[Any] = [*self.parameters, limit + 1]
            else:
                try:
                    key = json.loads(cursor_token)
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ValueError("invalid pagination cursor") from exc
                if not isinstance(key, list) or len(key) != len(self.order_columns):
                    raise ValueError("invalid pagination cursor key")
                sql = f"{self._keyset_sql} LIMIT ?"
                params = [*self.parameters, *key, limit + 1]

            cursor.execute(sql, params)
            fetched = cursor.fetchmany(limit + 1)
            has_next = len(fetched) > limit
            rows = [tuple(row) for row in fetched[:limit]]
            next_cursor = None
            if has_next and rows:
                last_row = rows[-1]
                key_values = [
                    last_row[self.columns.index(column)]
                    for column in self.order_columns
                ]
                next_cursor = json.dumps(key_values, ensure_ascii=False, default=str)
            return ReportPage(rows=rows, next_cursor=next_cursor)

        async def close_resources() -> None:
            try:
                cursor.close()
            finally:
                if owns_connection:
                    connection.close()
            if on_close is not None:
                result = on_close()
                if inspect.isawaitable(result):
                    await result

        return ReportStream(
            load_page,
            page_size=page_size or self.page_size,
            max_rows=max_rows,
            max_pages=max_pages,
            on_close=close_resources,
        )
