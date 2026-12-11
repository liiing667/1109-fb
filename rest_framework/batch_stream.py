"""
Bounded, item-by-item streaming for batch issuance results.

The protocol is intentionally framework-agnostic at its core: the generator
and account lease registry only depend on the standard library and DRF's
strict JSON helper.  The DRF/Django adapter in :func:`build_drf_response`
imports Django lazily so the same protocol can be exercised by a standalone
real-HTTP verification program without installing Django.

Stream format (``application/x-ndjson``):

* one complete ``item`` frame per business record;
* one terminal ``summary`` frame with the final status and valid ranges.

A client must not treat EOF or a prefix of item frames as a successful whole
artifact.  The terminal summary is the authoritative final state.  The legacy
JSON path buffers the same results and returns one complete document.
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Mapping, Sequence
from urllib.parse import parse_qs

from rest_framework.utils import json as json_utils


PROTOCOL_VERSION = "material-batch-ndjson/1"
LEGACY_PROTOCOL_VERSION = "material-batch-json/1"

MEDIA_NDJSON = "application/x-ndjson"
MEDIA_STREAM_JSON = "application/stream+json"
MEDIA_JSON = "application/json"

ITEM_FRAME = "item"
SUMMARY_FRAME = "summary"

STATUS_OK = "ok"
STATUS_ERROR = "error"

BATCH_COMPLETED = "completed"
BATCH_PARTIAL = "partial_success"
BATCH_FAILED = "failed"
BATCH_CANCELLED = "cancelled"

_CERTIFICATE_RE = re.compile(r"[A-Z0-9][A-Z0-9-]{5,}\Z")


class BatchStreamError(Exception):
    """Base class for batch streaming failures."""


class AccountBusy(BatchStreamError):
    """An account already has an active download or ordinary request slot."""


class BatchCancelled(BatchStreamError):
    """The consumer disconnected or the batch cancellation event was set."""


class BatchItemValidationError(ValueError):
    """A single record has a business/field validation error."""

    def __init__(
        self,
        *,
        index: int,
        item_id: str,
        field_name: str,
        message: str,
        code: str = "field_error",
    ) -> None:
        self.index = index
        self.item_id = item_id
        self.field_name = field_name
        self.message = message
        self.code = code
        super().__init__(f"{field_name} for {item_id} (#{index}): {message}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "field": self.field_name,
            "message": self.message,
        }


@dataclass(frozen=True)
class MaterialRecord:
    """One issuance record in a material batch."""

    index: int
    id: str
    account_id: str
    material_code: str
    certificate_no: str | None
    issued_at: str
    detail: str = ""


def default_material_records(
    account_id: str = "acct-1",
    total: int = 24,
    *,
    bad_index: int | None = None,
    padding_size: int = 0,
) -> list[MaterialRecord]:
    """Create deterministic records used by tests and the reference demo."""

    if total < 1:
        raise ValueError("total must be positive")
    if bad_index is None:
        bad_index = total - 1
    if not 0 <= bad_index < total:
        raise ValueError("bad_index is outside the batch")

    records: list[MaterialRecord] = []
    for index in range(total):
        certificate_no = f"CERT-{100000 + index:06d}"
        if index == bad_index:
            # Deliberately invalid: spaces and punctuation cannot satisfy the
            # external material system's certificate-number contract.
            certificate_no = "INVALID CERT!"
        records.append(
            MaterialRecord(
                index=index,
                id=f"MAT-{index + 1:04d}",
                account_id=account_id,
                material_code=f"MAT-CODE-{index + 1:04d}",
                certificate_no=certificate_no,
                issued_at=f"2026-12-12T00:{index % 60:02d}:00+08:00",
                detail="P" * padding_size,
            )
        )
    return records


def validate_material(record: MaterialRecord) -> dict[str, Any]:
    """Validate and project one record into the stable issued-item shape."""

    if not record.material_code or not record.material_code.strip():
        raise BatchItemValidationError(
            index=record.index,
            item_id=record.id,
            field_name="material_code",
            message="material_code is required",
        )

    certificate_no = record.certificate_no
    if not isinstance(certificate_no, str) or not _CERTIFICATE_RE.fullmatch(certificate_no):
        raise BatchItemValidationError(
            index=record.index,
            item_id=record.id,
            field_name="certificate_no",
            message=(
                "certificate_no must contain at least six uppercase letters, "
                "digits, or hyphens"
            ),
        )

    data: dict[str, Any] = {
        "id": record.id,
        "account_id": record.account_id,
        "material_code": record.material_code,
        "certificate_no": certificate_no,
        "issued_at": record.issued_at,
    }
    if record.detail:
        data["detail"] = record.detail
    return data


class MaterialBatchRepository:
    """
    Deterministic chunked association/query source.

    Each chunk represents one bounded batch correlation query.  The source
    never loads the complete batch before yielding its first chunk.  The delay
    uses ``Event.wait`` so cancellation is observed between chunks.
    """

    def __init__(
        self,
        records: Sequence[MaterialRecord] | None = None,
        *,
        chunk_size: int = 4,
        first_chunk_delay: float = 0.0,
        chunk_delay: float = 0.0,
    ) -> None:
        self._records = list(records) if records is not None else default_material_records()
        self.chunk_size = max(1, int(chunk_size))
        self.first_chunk_delay = max(0.0, float(first_chunk_delay))
        self.chunk_delay = max(0.0, float(chunk_delay))
        self.chunk_queries: list[dict[str, int | float]] = []
        self.cancelled_queries = 0

    def count(self, account_id: str | None = None) -> int:
        if account_id is None:
            return len(self._records)
        return sum(record.account_id == account_id for record in self._records)

    def records_for(self, account_id: str) -> list[MaterialRecord]:
        return [record for record in self._records if record.account_id == account_id]

    def iter_chunks(
        self,
        account_id: str,
        cancel_event: threading.Event,
        *,
        chunk_size: int | None = None,
    ) -> Iterator[tuple[MaterialRecord, ...]]:
        records = self.records_for(account_id)
        size = max(1, int(chunk_size or self.chunk_size))

        for start in range(0, len(records), size):
            if cancel_event.is_set():
                self.cancelled_queries += 1
                raise BatchCancelled("batch stream was cancelled")

            delay = self.first_chunk_delay if start == 0 else self.chunk_delay
            if delay:
                if cancel_event.wait(delay):
                    self.cancelled_queries += 1
                    raise BatchCancelled("batch stream was cancelled")

            chunk = tuple(records[start : start + size])
            self.chunk_queries.append(
                {"start": start, "end": start + len(chunk), "at": time.monotonic()}
            )
            yield chunk


class AccountLease:
    """An exclusive account slot owned by one streaming or ordinary request."""

    __slots__ = (
        "account_id",
        "batch_id",
        "role",
        "request_id",
        "acquired_at",
        "cancel_event",
        "released",
        "_registry",
    )

    def __init__(
        self,
        registry: "AccountRegistry",
        account_id: str,
        *,
        batch_id: str | None,
        role: str,
        request_id: str | None,
    ) -> None:
        self._registry = registry
        self.account_id = account_id
        self.batch_id = batch_id
        self.role = role
        self.request_id = request_id
        self.acquired_at = time.monotonic()
        self.cancel_event = threading.Event()
        self.released = False

    def cancel(self) -> None:
        self.cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def release(self) -> None:
        self._registry.release(self)

    def as_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "batch_id": self.batch_id,
            "role": self.role,
            "request_id": self.request_id,
            "active": not self.released,
            "cancelled": self.cancelled,
        }


class AccountRegistry:
    """
    Small in-process account connection registry.

    The important guarantee is deterministic release from ``finally`` blocks:
    a cancelled download cannot leave an account slot occupied, and the next
    ordinary request does not wait on a dead generator.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition(threading.RLock())
        self._leases: dict[str, AccountLease] = {}

    def acquire(
        self,
        account_id: str,
        *,
        role: str = "download",
        batch_id: str | None = None,
        request_id: str | None = None,
        wait_timeout: float | None = None,
    ) -> AccountLease:
        if not account_id:
            raise ValueError("account_id is required")

        with self._condition:
            existing = self._leases.get(account_id)
            if existing is not None and not existing.released:
                if wait_timeout is None:
                    raise AccountBusy(f"account {account_id!r} has an active {existing.role}")

                deadline = time.monotonic() + max(0.0, wait_timeout)
                while existing is not None and not existing.released:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AccountBusy(
                            f"timed out waiting for account {account_id!r}"
                        )
                    self._condition.wait(min(0.05, remaining))

            lease = AccountLease(
                self,
                account_id,
                batch_id=batch_id,
                role=role,
                request_id=request_id,
            )
            self._leases[account_id] = lease
            self._condition.notify_all()
            return lease

    def release(self, lease: AccountLease) -> None:
        with self._condition:
            current = self._leases.get(lease.account_id)
            if current is lease:
                del self._leases[lease.account_id]
            lease.released = True
            self._condition.notify_all()

    def wait_until_free(self, account_id: str, timeout: float) -> float:
        """Wait for an account slot; return elapsed seconds."""

        started = time.monotonic()
        with self._condition:
            if account_id not in self._leases:
                return 0.0
            self._condition.wait(max(0.0, timeout))
            return time.monotonic() - started

    def active_download_count(self, account_id: str | None = None) -> int:
        with self._condition:
            leases = self._leases.values()
            if account_id is not None:
                leases = [lease for lease in leases if lease.account_id == account_id]
            return sum(
                not lease.released and lease.role == "download" for lease in leases
            )

    def status(self) -> dict[str, Any]:
        with self._condition:
            accounts = {
                account_id: lease.as_dict()
                for account_id, lease in self._leases.items()
                if not lease.released
            }
            return {
                "active_downloads": sum(
                    item["role"] == "download" for item in accounts.values()
                ),
                "accounts": accounts,
            }


class BatchSummaryBuilder:
    """Accumulate terminal counts and compressed valid ranges."""

    def __init__(self, total: int, batch_id: str) -> None:
        self.total = total
        self.batch_id = batch_id
        self.emitted = 0
        self.succeeded = 0
        self.failed = 0
        self.invalid_items: list[dict[str, Any]] = []
        self.valid_ranges: list[dict[str, int]] = []
        self._range_start: int | None = None
        self._range_end: int | None = None

    def _close_valid_range(self) -> None:
        if self._range_start is not None and self._range_end is not None:
            self.valid_ranges.append(
                {
                    "start": self._range_start,
                    "end": self._range_end,
                    "count": self._range_end - self._range_start + 1,
                }
            )
        self._range_start = None
        self._range_end = None

    def add_success(self, index: int) -> None:
        self.emitted += 1
        self.succeeded += 1
        if self._range_start is None:
            self._range_start = index
            self._range_end = index
        elif self._range_end == index - 1:
            self._range_end = index
        else:
            self._close_valid_range()
            self._range_start = index
            self._range_end = index

    def add_failure(self, frame: Mapping[str, Any]) -> None:
        self.emitted += 1
        self.failed += 1
        self._close_valid_range()
        error = frame.get("error") or {}
        self.invalid_items.append(
            {
                "index": frame.get("index"),
                "id": frame.get("id"),
                "code": error.get("code", "field_error"),
                "field": error.get("field"),
                "message": error.get("message"),
            }
        )

    def finish(self) -> dict[str, Any]:
        self._close_valid_range()
        if self.failed and self.succeeded:
            status = BATCH_PARTIAL
        elif self.failed:
            status = BATCH_FAILED
        else:
            status = BATCH_COMPLETED

        primary_range = self.valid_ranges[0] if len(self.valid_ranges) == 1 else None
        return {
            "type": SUMMARY_FRAME,
            "protocol": PROTOCOL_VERSION,
            "batch_id": self.batch_id,
            "status": status,
            "total": self.total,
            "emitted": self.emitted,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "valid_count": self.succeeded,
            "invalid_count": self.failed,
            "valid_ranges": self.valid_ranges,
            "valid_range": primary_range,
            "invalid_items": self.invalid_items,
            "terminal": True,
        }


def encode_frame(frame: Mapping[str, Any]) -> bytes:
    return (
        json_utils.dumps(
            frame,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )


def decode_frame(line: bytes | str) -> dict[str, Any]:
    if isinstance(line, bytes):
        line = line.decode("utf-8")
    return json_utils.loads(line)


class BatchStreamService:
    """Coordinates chunked sources, account leases, frames and legacy output."""

    def __init__(
        self,
        repository: MaterialBatchRepository | None = None,
        registry: AccountRegistry | None = None,
    ) -> None:
        self.repository = repository or MaterialBatchRepository()
        self.registry = registry or AccountRegistry()

    @staticmethod
    def new_batch_id() -> str:
        return "BATCH-" + uuid.uuid4().hex[:12].upper()

    def build_item_frame(
        self, record: MaterialRecord, builder: BatchSummaryBuilder
    ) -> dict[str, Any]:
        try:
            data = validate_material(record)
        except BatchItemValidationError as exc:
            frame: dict[str, Any] = {
                "type": ITEM_FRAME,
                "protocol": PROTOCOL_VERSION,
                "index": record.index,
                "id": record.id,
                "status": STATUS_ERROR,
                "error": exc.to_dict(),
            }
            builder.add_failure(frame)
            return frame

        frame = {
            "type": ITEM_FRAME,
            "protocol": PROTOCOL_VERSION,
            "index": record.index,
            "id": record.id,
            "status": STATUS_OK,
            "data": data,
        }
        builder.add_success(record.index)
        return frame

    def stream_frames(
        self,
        account_id: str,
        *,
        batch_id: str | None = None,
        request_id: str | None = None,
    ) -> Iterator[bytes]:
        """Yield encoded NDJSON frames and release the account lease on exit."""

        batch_id = batch_id or self.new_batch_id()
        lease = self.registry.acquire(
            account_id,
            role="download",
            batch_id=batch_id,
            request_id=request_id,
        )
        builder = BatchSummaryBuilder(self.repository.count(account_id), batch_id)

        try:
            for chunk in self.repository.iter_chunks(account_id, lease.cancel_event):
                for record in chunk:
                    frame = self.build_item_frame(record, builder)
                    yield encode_frame(frame)
            yield encode_frame(builder.finish())
        except BaseException:
            # Covers GeneratorExit from a disconnected WSGI consumer as well as
            # an explicit cancellation event.  The finally block releases the
            # account slot for the next ordinary request.
            lease.cancel()
            raise
        finally:
            lease.release()

    def legacy_payload(
        self, account_id: str, *, batch_id: str | None = None
    ) -> dict[str, Any]:
        """Buffer and return the complete old-style JSON document."""

        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        summary: dict[str, Any] | None = None

        for raw_frame in self.stream_frames(account_id, batch_id=batch_id):
            frame = decode_frame(raw_frame)
            if frame["type"] == SUMMARY_FRAME:
                summary = frame
            elif frame.get("status") == STATUS_OK:
                results.append(frame["data"])
            else:
                errors.append(
                    {
                        "index": frame.get("index"),
                        "id": frame.get("id"),
                        **(frame.get("error") or {}),
                    }
                )

        return {
            "protocol": LEGACY_PROTOCOL_VERSION,
            "account_id": account_id,
            "batch_id": (summary or {}).get("batch_id", batch_id),
            "status": (summary or {}).get("status", BATCH_CANCELLED),
            "results": results,
            "errors": errors,
            "count": len(results),
            "total": (summary or {}).get("total", len(results) + len(errors)),
            "valid_ranges": (summary or {}).get("valid_ranges", []),
        }

    def _json_response(
        self,
        start_response: Callable[..., None],
        payload: Mapping[str, Any],
        status: str = "200 OK",
    ) -> list[bytes]:
        body = json_utils.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        start_response(
            status,
            [
                ("Content-Type", f"{MEDIA_JSON}; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
            ],
        )
        return [body]

    def _ordinary_request(self, account_id: str) -> tuple[int, dict[str, Any]]:
        started = time.perf_counter()
        lease: AccountLease | None = None
        try:
            lease = self.registry.acquire(
                account_id, role="ordinary", wait_timeout=5.0
            )
            waited_ms = (time.perf_counter() - started) * 1000
            return 200, {
                "ok": True,
                "account_id": account_id,
                "waited_ms": round(waited_ms, 3),
                "active_downloads": self.registry.active_download_count(account_id),
            }
        except AccountBusy as exc:
            return 503, {"ok": False, "account_id": account_id, "error": str(exc)}
        finally:
            if lease is not None:
                lease.release()

    def wsgi_app(self, environ: dict[str, Any], start_response: Callable[..., None]):
        """A small real-WSGI entry point used by the HTTP verification program."""

        path = environ.get("PATH_INFO", "/")
        query = parse_qs(environ.get("QUERY_STRING", ""))

        def first_query(name: str, default: str = "") -> str:
            return query.get(name, [default])[0]

        if path == "/healthz":
            return self._json_response(start_response, {"ok": True})

        if path in {"/materials/issue", "/materials"}:
            account_id = first_query("account", "material-account")
            wants_stream = _wants_stream(
                format_value=first_query("format", ""),
                stream_value=first_query("stream", ""),
                accept=environ.get("HTTP_ACCEPT", ""),
            )
            if wants_stream:
                start_response(
                    "200 OK",
                    [
                        ("Content-Type", f"{MEDIA_NDJSON}; charset=utf-8"),
                        ("Cache-Control", "no-cache"),
                        ("X-Accel-Buffering", "no"),
                        ("X-Batch-Protocol", PROTOCOL_VERSION),
                    ],
                )
                return self.stream_frames(account_id)
            return self._json_response(
                start_response, self.legacy_payload(account_id)
            )

        status_match = re.fullmatch(r"/accounts/(?P<account>[^/]+)/status", path)
        if status_match:
            account_id = status_match.group("account")
            return self._json_response(
                start_response, self.registry.status() | {"account_id": account_id}
            )

        ordinary_match = re.fullmatch(r"/accounts/(?P<account>[^/]+)/ordinary", path)
        if ordinary_match:
            status_code, payload = self._ordinary_request(
                ordinary_match.group("account")
            )
            status_text = "200 OK" if status_code == 200 else "503 Service Unavailable"
            return self._json_response(start_response, payload, status=status_text)

        return self._json_response(
            start_response,
            {"ok": False, "error": "not_found", "path": path},
            status="404 Not Found",
        )


def _wants_stream(
    *, format_value: str, stream_value: str, accept: str
) -> bool:
    if stream_value.lower() in {"1", "true", "yes", "on"}:
        return True
    if format_value.lower() in {"ndjson", "jsonl", "stream"}:
        return True
    accept_lower = accept.lower()
    if MEDIA_NDJSON in accept_lower or MEDIA_STREAM_JSON in accept_lower:
        return True
    return "application/x-jsonlines" in accept_lower


def drf_request_wants_stream(request: Any) -> bool:
    query_params = getattr(request, "query_params", {})
    headers = getattr(request, "headers", {})
    return _wants_stream(
        format_value=query_params.get("format", "") or "",
        stream_value=query_params.get("stream", "") or "",
        accept=headers.get("Accept", "") or "",
    )


def build_drf_response(service: BatchStreamService, request: Any) -> Any:
    """
    Build either a DRF legacy ``Response`` or a Django streaming response.

    Imported lazily so ``rest_framework.batch_stream`` remains importable in
    the standard-library-only HTTP verification harness.
    """

    from django.http import StreamingHttpResponse

    from rest_framework.response import Response

    query_params = getattr(request, "query_params", {})
    account_id = query_params.get("account", "material-account")

    if drf_request_wants_stream(request):
        response = StreamingHttpResponse(
            service.stream_frames(account_id),
            content_type=f"{MEDIA_NDJSON}; charset=utf-8",
        )
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        response["X-Batch-Protocol"] = PROTOCOL_VERSION
        return response

    return Response(service.legacy_payload(account_id), status=200)
