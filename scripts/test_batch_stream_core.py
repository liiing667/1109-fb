"""Socket-free unit tests for the DRF batch stream core.

The end-to-end TCP consumer is ``scripts/feedback_validation.py``.  This file
keeps the protocol and cancellation invariants fast and runnable in the
restricted agent sandbox where loopback sockets are unavailable.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from rest_framework.batch_stream import (  # noqa: E402
    AccountRegistry,
    BatchStreamService,
    MaterialBatchRepository,
    default_material_records,
    decode_frame,
)


def make_service(*, total: int = 12, bad_index: int | None = None, **repo_kwargs):
    records = default_material_records(
        "core-account", total, bad_index=bad_index if bad_index is not None else total - 1
    )
    return BatchStreamService(
        MaterialBatchRepository(records, **repo_kwargs), AccountRegistry()
    )


def consume(service: BatchStreamService, account: str = "core-account"):
    return [decode_frame(frame) for frame in service.stream_frames(account)]


def test_stream_emits_each_item_then_authoritative_summary():
    frames = consume(make_service(chunk_size=3))
    items = [frame for frame in frames if frame["type"] == "item"]
    summaries = [frame for frame in frames if frame["type"] == "summary"]

    assert len(items) == 12
    assert [item["index"] for item in items] == list(range(12))
    assert [item["id"] for item in items] == [f"MAT-{i + 1:04d}" for i in range(12)]
    assert len(summaries) == 1
    summary = summaries[0]
    assert summary["status"] == "partial_success"
    assert summary["succeeded"] == 11
    assert summary["failed"] == 1
    assert summary["valid_range"] == {"start": 0, "end": 10, "count": 11}
    assert summary["invalid_items"][0]["index"] == 11
    assert summary["invalid_items"][0]["field"] == "certificate_no"


def test_successful_batch_has_completed_summary():
    records = default_material_records("ok-account", 4, bad_index=None)
    # Replace the intentionally invalid final record with valid data.
    records[-1] = records[-1].__class__(
        index=records[-1].index,
        id=records[-1].id,
        account_id=records[-1].account_id,
        material_code=records[-1].material_code,
        certificate_no="CERT-099999",
        issued_at=records[-1].issued_at,
    )
    service = BatchStreamService(
        MaterialBatchRepository(records, chunk_size=2), AccountRegistry()
    )
    summary = consume(service, "ok-account")[-1]
    assert summary["status"] == "completed"
    assert summary["valid_range"] == {"start": 0, "end": 3, "count": 4}


def test_generator_close_releases_account_lease():
    registry = AccountRegistry()
    service = BatchStreamService(
        MaterialBatchRepository(default_material_records("cancel-account", 4)),
        registry,
    )
    generator = service.stream_frames("cancel-account")
    first = next(generator)
    assert decode_frame(first)["index"] == 0
    assert registry.active_download_count("cancel-account") == 1

    generator.close()

    assert registry.active_download_count("cancel-account") == 0
    assert registry.status()["accounts"] == {}


def test_ordinary_request_can_acquire_after_cancel():
    registry = AccountRegistry()
    service = BatchStreamService(
        MaterialBatchRepository(default_material_records("same-account", 2)),
        registry,
    )
    generator = service.stream_frames("same-account")
    next(generator)
    generator.close()

    status, payload = service._ordinary_request("same-account")
    assert status == 200
    assert payload["ok"] is True
    assert payload["active_downloads"] == 0


def test_legacy_payload_contains_complete_document_and_errors():
    service = make_service(total=6, chunk_size=2)
    payload = service.legacy_payload("core-account")

    assert payload["protocol"] == "material-batch-json/1"
    assert payload["status"] == "partial_success"
    assert payload["count"] == 5
    assert [result["id"] for result in payload["results"]] == [
        f"MAT-{i + 1:04d}" for i in range(5)
    ]
    assert payload["errors"][0]["index"] == 5
    assert payload["errors"][0]["field"] == "certificate_no"


def test_wsgi_health_and_stream_routing_without_sockets():
    service = make_service(total=2, chunk_size=1)
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = headers

    health = b"".join(
        service.wsgi_app(
            {"PATH_INFO": "/healthz", "QUERY_STRING": "", "HTTP_ACCEPT": ""},
            start_response,
        )
    )
    assert captured["status"] == "200 OK"
    assert json.loads(health) == {"ok": True}

    stream = service.wsgi_app(
        {
            "PATH_INFO": "/materials/issue",
            "QUERY_STRING": "account=core-account&stream=1",
            "HTTP_ACCEPT": "application/x-ndjson",
        },
        start_response,
    )
    body = b"".join(stream)
    stream.close()
    assert captured["status"] == "200 OK"
    assert captured["headers"][0] == (
        "Content-Type",
        "application/x-ndjson; charset=utf-8",
    )
    frames = [json.loads(line) for line in body.splitlines()]
    assert frames[-1]["terminal"] is True


def test_first_chunk_does_not_wait_for_later_chunks():
    # The first chunk has a small delay; later chunks have a larger total
    # delay.  The first frame must be available before the final summary.
    repository = MaterialBatchRepository(
        default_material_records("timing-account", 6),
        chunk_size=1,
        first_chunk_delay=0.01,
        chunk_delay=0.05,
    )
    service = BatchStreamService(repository, AccountRegistry())
    generator = service.stream_frames("timing-account")
    first = decode_frame(next(generator))
    assert first["type"] == "item" and first["index"] == 0
    rest = list(generator)
    assert decode_frame(rest[-1])["type"] == "summary"
    assert len(repository.chunk_queries) == 6


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
