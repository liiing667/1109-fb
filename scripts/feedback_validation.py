#!/usr/bin/env python3
"""
Real-loopback HTTP validation for the DRF bounded batch stream.

This program starts the standard-library WSGI entry point from
``rest_framework.batch_stream`` and uses ``http.client`` as a real HTTP
consumer.  It checks:

* first-item arrival before the terminal summary;
* every complete item and the terminal status/range;
* a genuine field error and partial-success summary;
* client cancellation releasing the account slot;
* the next same-account ordinary request;
* the buffered legacy JSON format;
* bounded Python/RSS memory and slow-reader write timeout release.

The final stdout line is the machine-readable result consumed by the Feedback
platform validation runner:

    FEEDBACK_CHECK_RESULT {...}
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import resource
import sys
import time
import tracemalloc
from pathlib import Path
from socketserver import ThreadingMixIn
from threading import Thread
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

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


FUNCTIONAL_FIRST_DELAY_S = 0.20
FUNCTIONAL_CHUNK_DELAY_S = 0.05
CANCEL_CHUNK_DELAY_S = 0.25
SLOW_WRITE_TIMEOUT_S = 1.5
MEMORY_PEAK_BUDGET_KB = 16 * 1024
RSS_BUDGET_KB = 128 * 1024
FRAME_BUDGET_BYTES = 16 * 1024


class QuietThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # noqa: ANN001
        exc = sys.exc_info()[1]
        if isinstance(exc, (TimeoutError, BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


class QuietWSGIRequestHandler(WSGIRequestHandler):
    timeout = 5

    def log_message(self, format, *args):  # noqa: A002
        return


@contextlib.contextmanager
def start_server(service: BatchStreamService, handler_timeout: float = 5):
    handler = type(
        "ConfiguredWSGIRequestHandler",
        (QuietWSGIRequestHandler,),
        {"timeout": handler_timeout},
    )
    httpd = QuietThreadingWSGIServer(("127.0.0.1", 0), handler)
    httpd.app = service.wsgi_app
    thread = Thread(target=httpd.serve_forever, name="batch-http-server", daemon=True)
    thread.start()
    port = httpd.server_address[1]
    try:
        yield httpd, port
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=2)


def http_request(
    port: int, path: str, *, headers: dict[str, str] | None = None, timeout: float = 10
):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    connection.request("GET", path, headers=headers or {})
    response = connection.getresponse()
    return connection, response


def get_json(port: int, path: str, *, timeout: float = 5):
    connection, response = http_request(port, path, timeout=timeout)
    body = response.read()
    status = response.status
    content_type = response.getheader("Content-Type") or ""
    connection.close()
    return status, content_type, json.loads(body.decode("utf-8"))


def read_ndjson(response) -> tuple[list[dict], float]:
    first_started = time.perf_counter()
    first_line = response.readline()
    first_latency_ms = (time.perf_counter() - first_started) * 1000
    frames = [decode_frame(first_line)]
    for line in response:
        if line.strip():
            frames.append(decode_frame(line))
    return frames, first_latency_ms


def run_protocol_check() -> dict:
    total = 12
    bad_index = total - 1
    records = default_material_records(
        "func-account", total, bad_index=bad_index
    )
    repository = MaterialBatchRepository(
        records,
        chunk_size=3,
        first_chunk_delay=FUNCTIONAL_FIRST_DELAY_S,
        chunk_delay=FUNCTIONAL_CHUNK_DELAY_S,
    )
    service = BatchStreamService(repository, AccountRegistry())
    result: dict = {}

    with start_server(service) as (_, port):
        started = time.perf_counter()
        connection, response = http_request(
            port,
            "/materials/issue?account=func-account&stream=1",
            headers={"Accept": "application/x-ndjson"},
        )
        first_line = response.readline()
        first_item_latency_ms = (time.perf_counter() - started) * 1000
        frames = [decode_frame(first_line)]
        max_frame_bytes = len(first_line)
        for line in response:
            if line.strip():
                max_frame_bytes = max(max_frame_bytes, len(line))
                frames.append(decode_frame(line))
        total_latency_ms = (time.perf_counter() - started) * 1000
        connection.close()

        item_frames = [frame for frame in frames if frame["type"] == "item"]
        summary_frames = [frame for frame in frames if frame["type"] == "summary"]
        summary = summary_frames[-1] if summary_frames else {}
        actual_ids = [frame["id"] for frame in item_frames]
        expected_ids = [f"MAT-{index + 1:04d}" for index in range(total)]
        complete_frames = all(
            isinstance(frame.get("index"), int)
            and frame.get("id")
            and frame.get("status") in {"ok", "error"}
            for frame in item_frames
        )

        legacy_status, legacy_content_type, legacy = get_json(
            port, "/materials/issue?account=func-account&format=json"
        )

    result.update(
        real_http=True,
        functional_ok=(
            len(frames) == total + 1
            and len(item_frames) == total
            and len(summary_frames) == 1
            and actual_ids == expected_ids
            and complete_frames
            and summary.get("status") == "partial_success"
            and summary.get("failed") == 1
            and summary.get("succeeded") == total - 1
            and summary.get("valid_count") == total - 1
            and summary.get("invalid_items", [{}])[0].get("index") == bad_index
            and summary.get("invalid_items", [{}])[0].get("field")
            == "certificate_no"
            and summary.get("valid_range")
            == {"start": 0, "end": bad_index - 1, "count": total - 1}
            and first_item_latency_ms < total_latency_ms - 80
            and first_item_latency_ms < 2000
            and legacy_status == 200
            and legacy_content_type.startswith("application/json")
            and legacy.get("status") == "partial_success"
            and legacy.get("count") == total - 1
            and len(legacy.get("errors", [])) == 1
            and legacy["errors"][0]["index"] == bad_index
        ),
        first_item_latency_ms=round(first_item_latency_ms, 2),
        total_stream_latency_ms=round(total_latency_ms, 2),
        first_before_final_ms=round(total_latency_ms - first_item_latency_ms, 2),
        item_frame_count=len(item_frames),
        summary_frame_count=len(summary_frames),
        expected_item_ids=expected_ids,
        actual_item_ids=actual_ids,
        complete_each_frame=complete_frames,
        summary_status=summary.get("status"),
        failed_index=(summary.get("invalid_items") or [{}])[0].get("index"),
        failed_field=(summary.get("invalid_items") or [{}])[0].get("field"),
        valid_range=summary.get("valid_range"),
        max_frame_bytes=max_frame_bytes,
        legacy_status=legacy_status,
        legacy_content_type=legacy_content_type,
        legacy_result_count=legacy.get("count"),
        legacy_error_index=(legacy.get("errors") or [{}])[0].get("index"),
    )
    return result


def run_cancellation_check() -> dict:
    total = 8
    records = default_material_records("cancel-account", total, bad_index=total - 1)
    repository = MaterialBatchRepository(
        records,
        chunk_size=1,
        first_chunk_delay=0.05,
        chunk_delay=CANCEL_CHUNK_DELAY_S,
    )
    service = BatchStreamService(repository, AccountRegistry())
    result: dict = {}

    with start_server(service, handler_timeout=5) as (_, port):
        connection, response = http_request(
            port,
            "/materials/issue?account=cancel-account&stream=1",
            headers={"Accept": "application/x-ndjson"},
        )
        first_frame = decode_frame(response.readline())
        close_started = time.perf_counter()
        connection.close()

        release_ms = None
        status_payload = {}
        for _ in range(250):
            time.sleep(0.02)
            try:
                _, _, status_payload = get_json(
                    port, "/accounts/cancel-account/status", timeout=2
                )
            except Exception:
                continue
            if "cancel-account" not in status_payload.get("accounts", {}):
                release_ms = (time.perf_counter() - close_started) * 1000
                break

        ordinary_status, _, ordinary = get_json(
            port, "/accounts/cancel-account/ordinary", timeout=5
        )

    result.update(
        cancel_first_index=first_frame.get("index"),
        cancel_release_ms=round(release_ms, 2) if release_ms is not None else None,
        ordinary_status=ordinary_status,
        ordinary_waited_ms=ordinary.get("waited_ms"),
        ordinary_active_downloads=ordinary.get("active_downloads"),
        registry_free_after_cancel=release_ms is not None,
        cancel_release_ok=(
            first_frame.get("index") == 0
            and release_ms is not None
            and release_ms < 3000
            and ordinary_status == 200
            and ordinary.get("ok") is True
            and ordinary.get("active_downloads") == 0
        ),
    )
    return result


def run_large_memory_check() -> dict:
    total = 200
    chunk_size = 16
    records = default_material_records("large-account", total, bad_index=total - 1)
    repository = MaterialBatchRepository(records, chunk_size=chunk_size)
    service = BatchStreamService(repository, AccountRegistry())
    result: dict = {}

    tracemalloc.start()
    try:
        if hasattr(tracemalloc, "reset_peak"):
            tracemalloc.reset_peak()
        with start_server(service) as (_, port):
            started = time.perf_counter()
            connection, response = http_request(
                port,
                "/materials/issue?account=large-account&stream=1",
                headers={"Accept": "application/x-ndjson"},
                timeout=15,
            )
            first_line = response.readline()
            first_latency_ms = (time.perf_counter() - started) * 1000
            lines = [first_line] + list(response)
            total_ms = (time.perf_counter() - started) * 1000
            connection.close()

        frames = [decode_frame(line) for line in lines if line.strip()]
        summary = frames[-1]
        item_frames = [frame for frame in frames if frame["type"] == "item"]
        _, peak_trace = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_python_kb = peak_trace / 1024
    max_frame_bytes = max(len(line) for line in lines)
    result.update(
        large_total=total,
        large_chunk_size=chunk_size,
        large_query_chunks=len(repository.chunk_queries),
        large_item_frames=len(item_frames),
        large_summary_status=summary.get("status"),
        large_first_latency_ms=round(first_latency_ms, 2),
        large_total_ms=round(total_ms, 2),
        peak_python_kb=round(peak_python_kb, 1),
        peak_python_budget_kb=MEMORY_PEAK_BUDGET_KB,
        peak_rss_kb=rss_kb,
        rss_budget_kb=RSS_BUDGET_KB,
        max_frame_bytes=max_frame_bytes,
        frame_budget_bytes=FRAME_BUDGET_BYTES,
        bounded_memory_ok=(
            len(item_frames) == total
            and summary.get("status") == "partial_success"
            and len(repository.chunk_queries) == (total + chunk_size - 1) // chunk_size
            and peak_python_kb <= MEMORY_PEAK_BUDGET_KB
            and rss_kb <= RSS_BUDGET_KB
            and max_frame_bytes <= FRAME_BUDGET_BYTES
        ),
    )
    return result


def run_slow_reader_check() -> dict:
    total = 160
    records = default_material_records(
        "slow-account", total, bad_index=total - 1, padding_size=4096
    )
    repository = MaterialBatchRepository(records, chunk_size=8)
    service = BatchStreamService(repository, AccountRegistry())
    result: dict = {}

    with start_server(service, handler_timeout=SLOW_WRITE_TIMEOUT_S) as (_, port):
        connection, response = http_request(
            port,
            "/materials/issue?account=slow-account&stream=1",
            headers={"Accept": "application/x-ndjson"},
            timeout=10,
        )
        first_line = response.readline()
        stall_started = time.perf_counter()
        released = False
        release_ms = None

        # Deliberately keep the consumer connection open without reading the
        # rest.  The server's socket write timeout must close the generator
        # and release the account slot instead of holding it indefinitely.
        for _ in range(120):
            time.sleep(0.05)
            try:
                _, _, status_payload = get_json(
                    port, "/accounts/slow-account/status", timeout=2
                )
            except Exception:
                continue
            if "slow-account" not in status_payload.get("accounts", {}):
                released = True
                release_ms = (time.perf_counter() - stall_started) * 1000
                break

        connection.close()

    result.update(
        slow_first_frame_bytes=len(first_line),
        slow_write_timeout_s=SLOW_WRITE_TIMEOUT_S,
        slow_stall_released=released,
        slow_stall_release_ms=round(release_ms, 2) if release_ms is not None else None,
        slow_stall_release_ok=(
            len(first_line) > 4096
            and released
            and release_ms is not None
            and release_ms < 6000
        ),
    )
    return result


def run_logic_checks() -> int:
    records = default_material_records("logic-account", 5, bad_index=4)
    service = BatchStreamService(
        MaterialBatchRepository(records, chunk_size=2), AccountRegistry()
    )
    frames = list(service.stream_frames("logic-account"))
    parsed = [decode_frame(frame) for frame in frames]
    summary = parsed[-1]
    assert len(parsed) == 6, parsed
    assert summary["status"] == "partial_success", summary
    assert summary["valid_range"] == {"start": 0, "end": 3, "count": 4}, summary

    registry = AccountRegistry()
    cancel_service = BatchStreamService(
        MaterialBatchRepository(default_material_records("cancel-logic", 2)),
        registry,
    )
    generator = cancel_service.stream_frames("cancel-logic")
    first = next(generator)
    assert decode_frame(first)["index"] == 0
    assert registry.active_download_count("cancel-logic") == 1
    generator.close()
    assert registry.active_download_count("cancel-logic") == 0

    captured: dict[str, Any] = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = headers

    health = b"".join(
        service.wsgi_app(
            {"PATH_INFO": "/healthz", "QUERY_STRING": "", "HTTP_ACCEPT": ""},
            start_response,
        )
    )
    assert captured["status"] == "200 OK", captured
    assert json.loads(health) == {"ok": True}, health
    print("logic checks passed: protocol, summary, generator close, WSGI health")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--mode",
        choices=("all", "functional", "quality"),
        default="all",
        help="run all HTTP checks or only one evidence group",
    )
    parser.add_argument(
        "--logic",
        action="store_true",
        help="run socket-free protocol/cleanup checks for restricted sandboxes",
    )
    args = parser.parse_args()

    if args.logic:
        return run_logic_checks()

    result: dict[str, Any] = {"script": "scripts/feedback_validation.py", "mode": args.mode}
    try:
        if args.mode in {"all", "functional"}:
            result.update(run_protocol_check())
            result.update(run_cancellation_check())
        if args.mode in {"all", "quality"}:
            result.update(run_large_memory_check())
            result.update(run_slow_reader_check())
    except Exception as exc:  # noqa: BLE001
        result["runner_error"] = repr(exc)
        import traceback

        result["traceback"] = traceback.format_exc()[-4000:]

    ok_fields = [
        value
        for key, value in result.items()
        if key.endswith("_ok") and isinstance(value, bool)
    ]
    result["all_ok"] = bool(ok_fields) and all(ok_fields) and "runner_error" not in result
    print("FEEDBACK_CHECK_RESULT " + json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
