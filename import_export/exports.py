"""
Paged, snapshot-consistent exports.

The regular :meth:`import_export.resources.Resource.export` method returns a
complete ``tablib.Dataset``.  That is convenient, but it also means that the
whole result is held in memory and that a lazily evaluated queryset can observe
changes which happen while the export is being consumed.

This module adds an opt-in paged export API.  An :class:`ExportSnapshot`
captures the exported rows once, under a read transaction, and stores complete
pages in a bounded temporary spool.  Pages can then be delivered one at a time,
verified independently (each page carries a token which is chained to the
previous page), and combined into an :class:`ExportArtifact`.  An artifact only
becomes ``complete`` after every page and every row has been received and
verified; a client which stops early leaves a partial artifact which can never
be mistaken for a complete one.
"""

import hashlib
import logging
import pickle
import tempfile
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone

import tablib
from django.db import connections, transaction
from django.db.models.query import QuerySet

from .exceptions import (
    ExportError,
    ExportIntegrityError,
    ExportSequenceError,
    IncompleteExportError,
)

logger = logging.getLogger(__name__)

_PICKLE_PROTOCOL = pickle.HIGHEST_PROTOCOL


def _now():
    return datetime.now(timezone.utc)


def _rows_checksum(rows):
    digest = hashlib.sha256()
    for row in rows:
        digest.update(pickle.dumps(list(row), protocol=_PICKLE_PROTOCOL))
        digest.update(b"\x00")
    return digest.hexdigest()


def _headers_checksum(headers):
    return hashlib.sha256(
        pickle.dumps(list(headers), protocol=_PICKLE_PROTOCOL)
    ).hexdigest()


def _page_token(snapshot_id, index, previous_token, checksum):
    value = f"{snapshot_id}|{index}|{previous_token or ''}|{checksum}"
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _payload_checksum(payload):
    if payload is None:
        return None
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _coerce_format(file_format):
    """Accept a Format instance, class or a tablib format name."""
    if hasattr(file_format, "export_data"):
        return file_format
    if isinstance(file_format, type) and hasattr(file_format, "export_data"):
        return file_format()
    if isinstance(file_format, str):
        from .formats.base_formats import get_default_formats

        requested = file_format.lower()
        for format_class in get_default_formats():
            instance = format_class()
            names = {
                str(instance.get_title()).lower(),
                instance.get_extension().lower(),
            }
            if requested in names:
                return instance
        raise ExportError(f"unknown export format: {file_format}")
    raise TypeError("file_format must be a Format instance or format name")


@dataclass
class ExportManifest:
    """
    Immutable description of a paged export.

    The manifest is produced from the same capture pass as the rows.  Its
    ``total_rows`` and ``headers`` therefore describe exactly the rows which
    can be read from the snapshot, even if the underlying tables change later.
    """

    snapshot_id: str
    headers: tuple
    page_size: int
    total_rows: int
    page_count: int
    created_at: datetime = field(default_factory=_now)
    headers_checksum: str = ""

    def __post_init__(self):
        self.headers = tuple(self.headers)
        if not self.headers_checksum:
            self.headers_checksum = _headers_checksum(self.headers)

    def as_dict(self):
        return {
            "snapshot_id": self.snapshot_id,
            "headers": list(self.headers),
            "page_size": self.page_size,
            "total_rows": self.total_rows,
            "page_count": self.page_count,
            "created_at": self.created_at.isoformat(),
            "headers_checksum": self.headers_checksum,
        }

    to_dict = as_dict

    @property
    def row_count(self):
        return self.total_rows

    @property
    def pages(self):
        return self.page_count

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)


@dataclass
class ExportPage:
    """
    One complete page of an export.

    ``rows`` are the already rendered export values.  The page token is a hash
    of the snapshot id, the one-based page index, the previous page token and
    the page checksum.  A receiver can therefore verify both the contents and
    the order of pages without access to the producer's process.
    """

    snapshot_id: str
    index: int
    total_rows: int
    page_count: int
    headers: tuple
    rows: list
    previous_token: str | None = None
    checksum: str = ""
    token: str = ""
    first_row: int = 0
    last_row: int = 0
    payload_checksum: str | None = None

    def __post_init__(self):
        self.headers = tuple(self.headers)
        self.rows = [list(row) for row in self.rows]
        if not self.checksum:
            self.checksum = _rows_checksum(self.rows)
        if not self.token:
            self.token = _page_token(
                self.snapshot_id, self.index, self.previous_token, self.checksum
            )
        if not self.first_row:
            self.first_row = (self.index - 1) * len(self.rows) + 1 if self.rows else 0
        if not self.last_row:
            self.last_row = self.first_row + len(self.rows) - 1 if self.rows else 0

    @property
    def row_count(self):
        return len(self.rows)

    @property
    def sequence(self):
        return self.index

    @property
    def page_number(self):
        return self.index

    @property
    def is_last(self):
        return self.index == self.page_count

    @property
    def is_complete(self):
        """
        A page is complete in itself, but not necessarily part of a complete
        artifact.  ``ExportArtifact.is_complete`` describes the latter.
        """
        return True

    def verify(self, previous_token=None, expected_checksum=None):
        """Return ``True`` when the page contents and chain token are valid."""
        if _rows_checksum(self.rows) != self.checksum:
            return False
        if expected_checksum is not None and self.checksum != expected_checksum:
            return False
        if previous_token is not None and self.previous_token != previous_token:
            return False
        expected = _page_token(
            self.snapshot_id, self.index, self.previous_token, self.checksum
        )
        return self.token == expected

    def verify_token(self, previous_token=None):
        return self.verify(previous_token=previous_token)

    def dataset(self):
        return tablib.Dataset(
            headers=list(self.headers), *[list(row) for row in self.rows]
        )

    @property
    def data(self):
        return self.dataset()

    def to_bytes(self, file_format, include_headers=True):
        """
        Serialize the page using a :class:`~import_export.formats.base_formats.Format`.
        """
        file_format = _coerce_format(file_format)
        if include_headers:
            dataset = self.dataset()
        else:
            dataset = tablib.Dataset(*[list(row) for row in self.rows])
        return file_format.export_data(dataset)

    def as_dict(self, include_rows=True):
        data = {
            "snapshot_id": self.snapshot_id,
            "index": self.index,
            "page_count": self.page_count,
            "total_rows": self.total_rows,
            "row_count": self.row_count,
            "first_row": self.first_row,
            "last_row": self.last_row,
            "previous_token": self.previous_token,
            "token": self.token,
            "checksum": self.checksum,
            "headers": list(self.headers),
            "is_last": self.is_last,
            "payload_checksum": self.payload_checksum,
        }
        if include_rows:
            data["rows"] = [list(row) for row in self.rows]
        return data

    def to_dict(self, include_rows=True):
        return self.as_dict(include_rows=include_rows)

    def __iter__(self):
        return iter(self.rows)

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)


@dataclass
class ExportReceipt:
    """Proof that a complete, verified export artifact was received."""

    snapshot_id: str
    total_rows: int
    page_count: int
    page_size: int
    checksum: str
    completed_at: datetime = field(default_factory=_now)
    is_complete: bool = True
    status: str = "complete"

    def as_dict(self):
        return {
            "snapshot_id": self.snapshot_id,
            "total_rows": self.total_rows,
            "page_count": self.page_count,
            "page_size": self.page_size,
            "checksum": self.checksum,
            "completed_at": self.completed_at.isoformat(),
            "is_complete": True,
            "status": "complete",
        }

    to_dict = as_dict

    @property
    def row_count(self):
        return self.total_rows

    def __getitem__(self, key):
        return self.as_dict()[key]

    def get(self, key, default=None):
        return self.as_dict().get(key, default)


class ExportArtifact:
    """
    Receiver-side accumulator for pages of a paged export.

    Pages must be added in order.  A partially received artifact reports
    ``is_complete == False`` and :meth:`finalize` raises
    :class:`~import_export.exceptions.IncompleteExportError`, so a download
    prefix can never be treated as a complete artifact.
    """

    def __init__(self, manifest=None, on_page=None):
        self.manifest = manifest
        self._pages = OrderedDict()
        self._tokens = []
        self._row_count = 0
        self._next_index = 1
        self._status = "open"
        self._receipt = None
        self._on_page = on_page
        self._payload_checksums = []

    @property
    def is_complete(self):
        return self._status == "complete"

    @property
    def status(self):
        return self._status

    @property
    def row_count(self):
        return self._row_count

    @property
    def page_count(self):
        return len(self._pages)

    @property
    def receipt(self):
        return self._receipt

    @property
    def last_token(self):
        return self._tokens[-1] if self._tokens else None

    def add_page(self, page, payload=None):
        """Add and verify the next page, optionally with its serialized bytes."""
        if self._status not in ("open", "receiving"):
            raise ExportError(f"artifact is already {self._status}")
        if not isinstance(page, ExportPage):
            raise TypeError("page must be an ExportPage")
        if page.index != self._next_index:
            raise ExportSequenceError(
                f"expected page {self._next_index}, got {page.index}"
            )
        if self.manifest is not None:
            if page.snapshot_id != self.manifest.snapshot_id:
                raise ExportIntegrityError("page belongs to a different snapshot")
            if page.total_rows != self.manifest.total_rows:
                raise ExportIntegrityError(
                    "page row count metadata does not match the manifest"
                )
            if tuple(page.headers) != tuple(self.manifest.headers):
                raise ExportIntegrityError("page headers do not match the manifest")
        if page.previous_token != self.last_token:
            raise ExportSequenceError("page token chain is broken")
        if not page.verify(previous_token=self.last_token):
            raise ExportIntegrityError("page token or checksum is invalid")
        if payload is not None:
            expected = _payload_checksum(payload)
            provided = getattr(page, "payload_checksum", None)
            if provided is not None and provided != expected:
                raise ExportIntegrityError("page payload checksum is invalid")
            page.payload_checksum = expected
            self._payload_checksums.append(expected)
        self._pages[page.index] = page
        self._tokens.append(page.token)
        self._row_count += page.row_count
        self._next_index += 1
        self._status = "receiving"
        if self._on_page is not None:
            self._on_page(page, payload)
        return page

    def add_bytes(self, page, payload, file_format=None):
        """
        Add serialized page data.

        When ``file_format`` is supplied the received bytes are compared with
        the bytes produced from the page's rows, so a corrupted or truncated
        download is rejected before it can contribute to a completion receipt.
        """
        if file_format is not None:
            expected = page.to_bytes(file_format)
            if payload != expected:
                raise ExportIntegrityError(
                    "received bytes do not match the exported page"
                )
        return self.add_page(page, payload=payload)

    receive_page = add_page
    receive = add_page
    append = add_page

    @property
    def rows(self):
        rows = []
        for page in self._pages.values():
            rows.extend(page.rows)
        return rows

    def to_bytes(self, file_format, include_headers=True):
        """Serialize all received pages with the given format."""
        file_format = _coerce_format(file_format)
        if not self._pages:
            if include_headers and self.manifest is not None:
                return file_format.export_data(
                    tablib.Dataset(headers=list(self.manifest.headers))
                )
            return file_format.export_data(tablib.Dataset())
        headers = (
            list(self.manifest.headers)
            if include_headers and self.manifest
            else None
        )
        combined = tablib.Dataset(headers=headers)
        for page in self._pages.values():
            for row in page.rows:
                combined.append(row)
        return file_format.export_data(combined)

    def finalize(self):
        """Return a completion receipt only for a fully received artifact."""
        if self._status == "complete":
            return self._receipt
        if self._status == "open" and self.manifest is not None:
            if self.manifest.page_count != 0 or self.manifest.total_rows != 0:
                raise IncompleteExportError("no pages have been received")
        elif self._status != "receiving":
            raise IncompleteExportError("no pages have been received")
        expected_pages = (
            self.manifest.page_count
            if self.manifest is not None
            else self._next_index - 1
        )
        expected_rows = (
            self.manifest.total_rows
            if self.manifest is not None
            else self._row_count
        )
        if self.page_count != expected_pages or self._next_index - 1 != expected_pages:
            raise IncompleteExportError(
                f"received {self.page_count} of {expected_pages} pages"
            )
        if self._row_count != expected_rows:
            raise IncompleteExportError(
                f"received {self._row_count} of {expected_rows} rows"
            )
        if self.manifest is not None and self._tokens:
            for page in self._pages.values():
                if not page.is_last and page.row_count != self.manifest.page_size:
                    # Non-final pages must be full.  The last page may be short.
                    raise ExportIntegrityError("non-final page is not full")
        digest = hashlib.sha256()
        for token in self._tokens:
            digest.update(token.encode("ascii"))
        if self._payload_checksums:
            for checksum in self._payload_checksums:
                digest.update((checksum or "").encode("ascii"))
        manifest = self.manifest
        self._receipt = ExportReceipt(
            snapshot_id=manifest.snapshot_id if manifest else "",
            total_rows=self._row_count,
            page_count=self.page_count,
            page_size=manifest.page_size if manifest else self._row_count,
            checksum=digest.hexdigest(),
        )
        self._status = "complete"
        return self._receipt

    complete = finalize

    def abort(self):
        if self._status != "complete":
            self._status = "partial"
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.abort()
        return False

    def __len__(self):
        return self.page_count


class ExportSnapshot:
    """
    A materialized, immutable view of an export.

    The export is captured once when the snapshot is created.  The rows are
    written a page at a time to a temporary spool, so the active memory stays
    proportional to the page size (plus a small bounded cache of delivered
    pages), not to the total number of rows.
    """

    def __init__(
        self,
        resource,
        queryset=None,
        *,
        page_size=None,
        export_fields=None,
        max_buffered_pages=2,
        **kwargs,
    ):
        self.resource = resource
        self.queryset = queryset
        self.export_fields = export_fields
        self.kwargs = kwargs
        self.page_size = resource.get_export_page_size(page_size)
        if max_buffered_pages is None:
            max_buffered_pages = 1
        if int(max_buffered_pages) < 1:
            raise ValueError("max_buffered_pages must be at least 1")
        self.max_buffered_pages = int(max_buffered_pages)
        self.snapshot_id = uuid.uuid4().hex
        self._started_at = _now()
        self.status = "open"
        # Keep captured rows out of the process heap.  Only the page being
        # built (and a small LRU of delivered pages) is held in memory.
        self._spool = tempfile.TemporaryFile(mode="w+b")
        self._records = []
        self._records_by_index = {}
        self._cache = OrderedDict()
        self._delivered = 0
        self._delivered_rows = 0
        self._lock = threading.RLock()
        self._manifest = None
        self._receipt = None
        self._closed = False
        self._capture()

    def _capture(self):
        resource = self.resource
        resource.before_export(self.queryset, **self.kwargs)

        queryset = self.queryset
        if queryset is None:
            queryset = resource.get_queryset()
        queryset = resource.filter_export(queryset, **self.kwargs)
        self.queryset = queryset

        headers = tuple(
            resource.get_export_headers(selected_fields=self.export_fields)
        )
        self._headers = headers

        if isinstance(queryset, QuerySet):
            db_alias = queryset.db
            ordered = queryset.ordered
        else:
            db_alias = None
            ordered = True

        page_rows = []
        total_rows = 0
        previous_token = None

        def flush_page():
            nonlocal page_rows, previous_token
            if not page_rows:
                return
            index = len(self._records) + 1
            rows = page_rows
            checksum = _rows_checksum(rows)
            token = _page_token(
                self.snapshot_id, index, previous_token, checksum
            )
            first_row = total_rows - len(rows) + 1
            last_row = total_rows
            record = {
                "index": index,
                "rows": rows,
                "checksum": checksum,
                "token": token,
                "previous_token": previous_token,
                "first_row": first_row,
                "last_row": last_row,
            }
            data = pickle.dumps(record, protocol=_PICKLE_PROTOCOL)
            offset = self._spool.tell()
            self._spool.write(data)
            record_meta = {
                "index": index,
                "offset": offset,
                "length": len(data),
                "row_count": len(rows),
                "checksum": checksum,
                "token": token,
                "previous_token": previous_token,
                "first_row": first_row,
                "last_row": last_row,
            }
            self._records.append(record_meta)
            self._records_by_index[index] = record_meta
            previous_token = token
            page_rows = []

        def consume(iterable):
            nonlocal total_rows
            for obj in iterable:
                row = resource.export_resource(
                    obj, selected_fields=self.export_fields, **self.kwargs
                )
                page_rows.append(list(row))
                total_rows += 1
                if len(page_rows) >= self.page_size:
                    flush_page()

        try:
            if isinstance(queryset, QuerySet):
                with transaction.atomic(using=db_alias):
                    connection = connections[db_alias]
                    if connection.vendor == "postgresql":
                        # Capture every page from one MVCC snapshot.  This is
                        # already the SQLite / MySQL default, and on
                        # PostgreSQL READ COMMITTED each page query could
                        # otherwise observe a different snapshot.
                        try:
                            with connection.cursor() as cursor:
                                cursor.execute(
                                    "SET TRANSACTION ISOLATION LEVEL "
                                    "REPEATABLE READ"
                                )
                        except Exception:
                            logger.debug(
                                "could not set export snapshot isolation",
                                exc_info=True,
                            )
                    # A stable primary key order is required for a resumable
                    # page sequence.  It is also what ``iter_queryset`` uses
                    # internally for prefetched querysets.
                    if not ordered:
                        queryset = queryset.order_by("pk")
                    consume(resource.iter_queryset(queryset))
            else:
                consume(queryset)
            flush_page()
            page_count = len(self._records)
            self._manifest = ExportManifest(
                snapshot_id=self.snapshot_id,
                headers=headers,
                page_size=self.page_size,
                total_rows=total_rows,
                page_count=page_count,
                created_at=self._started_at,
            )
            self.status = "ready"
        except Exception:
            self.status = "failed"
            self._spool.close()
            raise

    @property
    def manifest(self):
        return self._manifest

    @property
    def headers(self):
        return self._headers

    @property
    def total_rows(self):
        return self._manifest.total_rows

    @property
    def row_count(self):
        return self.total_rows

    @property
    def rows_total(self):
        return self.total_rows

    @property
    def created_at(self):
        return self._manifest.created_at

    @property
    def page_count(self):
        return self._manifest.page_count

    @property
    def is_complete(self):
        return self.status == "complete"

    @property
    def receipt(self):
        return self._receipt

    @property
    def page_tokens(self):
        return tuple(record["token"] for record in self._records)

    def expected_token(self, index):
        if index < 1 or index > self.page_count:
            raise ExportSequenceError(
                f"page {index} is outside 1..{self.page_count}"
            )
        return self._records[index - 1]["token"]

    def verify_page(self, page, previous_token=None):
        """Verify a page belongs to this snapshot and to the expected chain."""
        if page.snapshot_id != self.snapshot_id:
            return False
        if page.index < 1 or page.index > self.page_count:
            return False
        if page.token != self.expected_token(page.index):
            return False
        if previous_token is not None and page.previous_token != previous_token:
            return False
        return page.verify(previous_token=page.previous_token)

    def _read_record(self, index):
        meta = self._records_by_index.get(index)
        if meta is None:
            raise ExportSequenceError(f"unknown page {index}")
        self._spool.seek(meta["offset"])
        data = self._spool.read(meta["length"])
        if len(data) != meta["length"]:
            raise ExportIntegrityError("export page spool is truncated")
        record = pickle.loads(data)
        if record["checksum"] != meta["checksum"]:
            raise ExportIntegrityError("export page checksum mismatch")
        return record

    def get_page(self, index):
        """
        Return page ``index`` (one-based).  Pages must be requested in order.
        """
        with self._lock:
            if not isinstance(index, int):
                raise TypeError("page index must be an int")
            if index < 1 or index > self.page_count:
                raise ExportSequenceError(
                    f"page {index} is outside 1..{self.page_count}"
                )
            if index in self._cache:
                page = self._cache[index]
                self._cache.move_to_end(index)
                return page
            if self._closed:
                raise ExportError("export snapshot is closed")
            if index != self._delivered + 1:
                raise ExportSequenceError(
                    f"expected page {self._delivered + 1}, got {index}"
                )
            record = self._read_record(index)
            page = ExportPage(
                snapshot_id=self.snapshot_id,
                index=record["index"],
                total_rows=self.total_rows,
                page_count=self.page_count,
                headers=self._headers,
                rows=record["rows"],
                previous_token=record["previous_token"],
                checksum=record["checksum"],
                token=record["token"],
                first_row=record["first_row"],
                last_row=record["last_row"],
            )
            if not page.verify(previous_token=record["previous_token"]):
                raise ExportIntegrityError("export page token is invalid")
            self._cache[index] = page
            while len(self._cache) > self.max_buffered_pages:
                self._cache.popitem(last=False)
            self._delivered = index
            self._delivered_rows += page.row_count
            if (
                self._delivered == self.page_count
                and self._delivered_rows == self.total_rows
            ):
                self._mark_complete()
            return page

    # common aliases used by callers
    page = get_page
    get_export_page = get_page

    def next_page(self):
        """Return the next undelivered page."""
        if self._delivered >= self.page_count:
            raise ExportSequenceError("all pages have already been delivered")
        return self.get_page(self._delivered + 1)

    def pages(self, start=1):
        """Yield pages from ``start`` to the end, in order."""
        for index in range(start, self.page_count + 1):
            yield self.get_page(index)

    iter_pages = pages
    export_pages = pages
    iter_export_pages = pages
    chunks = pages
    iter_chunks = pages

    def byte_pages(self, file_format, start=1, include_headers=True):
        """Yield ``(page, serialized_bytes)`` pairs for a downloader."""
        for page in self.pages(start=start):
            yield page, page.to_bytes(
                file_format, include_headers=include_headers
            )

    def new_artifact(self, on_page=None):
        """Return a receiver-side :class:`ExportArtifact` for this snapshot."""
        return ExportArtifact(self.manifest, on_page=on_page)

    def as_artifact(self, on_page=None):
        return self.new_artifact(on_page=on_page)

    def finish(self):
        """
        Mark the snapshot complete and return a receipt.

        This deliberately fails when only a prefix of the pages has been
        consumed.  This is what prevents an aborted client download from being
        recorded as a complete artifact.
        """
        with self._lock:
            if self.status == "complete":
                return self._receipt
            if self.status != "ready":
                raise IncompleteExportError(
                    f"export snapshot is {self.status}, not complete"
                )
            if self.page_count and self._delivered != self.page_count:
                raise IncompleteExportError(
                    f"received {self._delivered} of {self.page_count} pages"
                )
            if self._delivered_rows != self.total_rows:
                raise IncompleteExportError(
                    f"received {self._delivered_rows} of {self.total_rows} rows"
                )
            return self._mark_complete()

    def _mark_complete(self):
        if self.status == "complete":
            return self._receipt
        digest = hashlib.sha256()
        for record in self._records:
            digest.update(record["token"].encode("ascii"))
        self._receipt = ExportReceipt(
            snapshot_id=self.snapshot_id,
            total_rows=self.total_rows,
            page_count=self.page_count,
            page_size=self.page_size,
            checksum=digest.hexdigest(),
        )
        self.status = "complete"
        self._close_spool()
        return self._receipt

    finalize = finish
    complete = finish

    def abort(self):
        with self._lock:
            if self.status != "complete":
                self.status = "aborted"
            self._close_spool()
        return self.status

    def close(self):
        with self._lock:
            if self.status == "ready":
                if (
                    self._delivered == self.page_count
                    and self._delivered_rows == self.total_rows
                ):
                    return self.finish()
                # The consumer stopped before the end.  Keep the result
                # explicitly partial; a download prefix is not an artifact.
                self.status = "partial"
            elif self.status == "open":
                self.status = "partial"
            self._close_spool()
        return self.status

    def _close_spool(self):
        self._closed = True
        try:
            self._spool.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.abort()
        else:
            self.close()
        return False

    def __iter__(self):
        return self.pages()

    def __next__(self):
        return self.next_page()

    def __len__(self):
        return self.page_count


# Names which describe the same concept.  Keeping these aliases makes the API
# pleasant to consume from different application layers (a "session"/"job" in
# the web layer, an "artifact" in storage code, a "chunk" in a downloader).
ExportSession = ExportSnapshot
PagedExport = ExportSnapshot
ExportJob = ExportSnapshot
ExportChunk = ExportPage
ExportPageChunk = ExportPage
ExportAcknowledgement = ExportReceipt


def create_export_snapshot(resource, queryset=None, **kwargs):
    """Module-level convenience wrapper for ``resource.export_snapshot()``."""
    return resource.export_snapshot(queryset=queryset, **kwargs)


def export_pages(resource, queryset=None, **kwargs):
    """Module-level convenience wrapper for ``resource.export_pages()``."""
    return resource.export_pages(queryset=queryset, **kwargs)


def iter_export_pages(resource, queryset=None, **kwargs):
    return export_pages(resource, queryset=queryset, **kwargs)


__all__ = [
    "ExportAcknowledgement",
    "ExportArtifact",
    "ExportChunk",
    "ExportError",
    "ExportIntegrityError",
    "ExportJob",
    "ExportManifest",
    "ExportPage",
    "ExportPageChunk",
    "ExportReceipt",
    "ExportSequenceError",
    "ExportSession",
    "ExportSnapshot",
    "IncompleteExportError",
    "PagedExport",
    "create_export_snapshot",
    "export_pages",
    "iter_export_pages",
]
