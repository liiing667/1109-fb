#!/usr/bin/env python3
"""Verify all/any approval reports against a real Django database.

The script exercises the same URL routes and FilterSets used by the Django
test suite through Django's WSGI HTTP client.  It also builds a large
one-to-many relation dataset and measures the number of database rounds used
by each paginated report request.

Example (using the same local Django/DRF path as the test suite):

    PYTHONPATH=/tmp/djlib79490b:/home/liiing/feedback/uid79508:. \\
        python3 scripts/verify_approval_reports.py --relations 1000000
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tests.settings")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("/tmp/approval_reports_verify.db"))
    parser.add_argument("--relations", type=int, default=1_000_000)
    parser.add_argument("--subjects", type=int, default=20_000)
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument("--output", type=Path, default=ROOT / "artifacts" / "approval_verification_result.json")
    parser.add_argument("--skip-scale", action="store_true")
    return parser.parse_args()


def configure_database(db_path: Path) -> None:
    import django
    from django.conf import settings

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        sidecar = db_path.with_name(db_path.name + suffix)
        if sidecar.exists():
            sidecar.unlink()
    settings.DATABASES["default"]["NAME"] = str(db_path)
    django.setup()

    from django.core.management import call_command

    call_command("migrate", run_syncdb=True, verbosity=0)


def seed_small_scenario():
    from tests.models import ApprovalApplication, ApprovalCategory, ApprovalConfirmation

    primary = ApprovalCategory.objects.create(code="primary", label="Primary")
    specialist = ApprovalCategory.objects.create(code="specialist", label="Specialist")

    first = ApprovalApplication.objects.create(
        reference="SMALL-01", title="Duplicate primary", scope="education", sort_rank=1
    )
    second = ApprovalApplication.objects.create(
        reference="SMALL-02", title="Both categories", scope="education", sort_rank=2
    )
    primary_only = ApprovalApplication.objects.create(
        reference="SMALL-03", title="Primary only", scope="education", sort_rank=3
    )
    specialist_only = ApprovalApplication.objects.create(
        reference="SMALL-04", title="Specialist only", scope="education", sort_rank=4
    )
    other_scope = ApprovalApplication.objects.create(
        reference="SMALL-05", title="Other scope", scope="health", sort_rank=5
    )

    for _ in range(2):
        ApprovalConfirmation.objects.create(
            application=first, category=primary, status=ApprovalConfirmation.Status.VALID
        )
    ApprovalConfirmation.objects.create(
        application=first, category=specialist, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=second, category=primary, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=second, category=specialist, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=primary_only, category=primary, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=specialist_only, category=specialist, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=other_scope, category=primary, status=ApprovalConfirmation.Status.VALID
    )
    ApprovalConfirmation.objects.create(
        application=other_scope, category=specialist, status=ApprovalConfirmation.Status.VALID
    )
    return primary, specialist


def request_report(client, mode, **params):
    response = client.get(f"/approval/{mode}/", params)
    if response.status_code != 200:
        raise AssertionError(f"{mode} report failed: {response.status_code} {response.content!r}")
    return response.json()


def verify_small_reports(primary, specialist) -> dict:
    from django.test import Client

    client = Client()
    common = {
        "scope": "education",
        "categories": [primary.pk, specialist.pk],
        "page_size": 100,
    }
    all_payload = request_report(client, "all", **common)
    any_payload = request_report(client, "any", **common)

    all_refs = [row["reference"] for row in all_payload["results"]]
    any_refs = [row["reference"] for row in any_payload["results"]]
    assert all_refs == ["SMALL-01", "SMALL-02"], all_refs
    assert any_refs == ["SMALL-01", "SMALL-02", "SMALL-03", "SMALL-04"], any_refs
    assert all_payload["count"] == 2
    assert any_payload["count"] == 4

    empty = request_report(client, "all", scope="missing", categories=[primary.pk, specialist.pk])
    assert empty["results"] == [] and empty["count"] == 0

    no_categories = request_report(client, "all", scope="education", page_size=100)
    assert [row["reference"] for row in no_categories["results"]] == [
        "SMALL-01",
        "SMALL-02",
        "SMALL-03",
        "SMALL-04",
    ]

    return {
        "all_references": all_refs,
        "any_references": any_refs,
        "all_count": all_payload["count"],
        "any_count": any_payload["count"],
        "empty_count": empty["count"],
        "no_category_count": no_categories["count"],
    }


def seed_large_relations(db_path: Path, primary_id: int, specialist_id: int, args) -> dict:
    from django.db import connection

    subjects = args.subjects
    primary_copies = args.relations // subjects - 1
    if primary_copies < 1:
        raise ValueError("--relations must provide at least one primary and one specialist row per subject")
    actual_relations = subjects * (primary_copies + 1)
    start_id = 900_000
    now = datetime.now(timezone.utc).isoformat()

    connection.close()
    con = sqlite3.connect(db_path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
        con.executemany(
            """
            INSERT INTO tests_approvalapplication
                (id, reference, title, scope, sort_rank)
            VALUES (?, ?, ?, 'bulk', ?)
            """,
            [
                (start_id + index, f"BULK-{index:05d}", f"Bulk application {index}", index)
                for index in range(1, subjects + 1)
            ],
        )

        batch: list[tuple] = []
        batch_size = 50_000
        inserted = 0
        for index in range(1, subjects + 1):
            application_id = start_id + index
            for _ in range(primary_copies):
                batch.append((application_id, primary_id, "valid", now))
            batch.append((application_id, specialist_id, "valid", now))

            if len(batch) >= batch_size or index == subjects:
                con.executemany(
                    """
                    INSERT INTO tests_approvalconfirmation
                        (application_id, category_id, status, confirmed_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    batch,
                )
                inserted += len(batch)
                batch.clear()

        con.commit()
        con.execute("ANALYZE")
        relation_count = con.execute("SELECT COUNT(*) FROM tests_approvalconfirmation").fetchone()[0]
        bulk_count = con.execute(
            "SELECT COUNT(*) FROM tests_approvalapplication WHERE scope = 'bulk'"
        ).fetchone()[0]
        plan = con.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT m.id
            FROM tests_approvalapplication m
            JOIN tests_approvalconfirmation cp
              ON cp.application_id = m.id AND cp.category_id = ? AND cp.status = 'valid'
            JOIN tests_approvalconfirmation cs
              ON cs.application_id = m.id AND cs.category_id = ? AND cs.status = 'valid'
            WHERE m.scope = 'bulk'
            ORDER BY m.sort_rank, m.id
            LIMIT ?
            """,
            (primary_id, specialist_id, args.page_size),
        ).fetchall()
    finally:
        con.close()

    return {
        "requested_relations": args.relations,
        "actual_relations": relation_count,
        "bulk_subjects": bulk_count,
        "primary_copies_per_subject": primary_copies,
        "raw_join_plan": [row[-1] for row in plan],
        "seeded_relation_rows": inserted,
    }


def verify_large_pages(primary, specialist, args) -> dict:
    from django.db import connection
    from django.test import Client
    from django.test.utils import CaptureQueriesContext

    client = Client()
    page_count = args.subjects // args.page_size
    pages_to_check = sorted({1, 2, page_count})
    page_results = []
    max_query_rounds = 0

    for page_number in pages_to_check:
        with CaptureQueriesContext(connection) as queries:
            started = time.perf_counter()
            payload = request_report(
                client,
                "all",
                scope="bulk",
                categories=[primary.pk, specialist.pk],
                page=page_number,
                page_size=args.page_size,
            )
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)

        ids = [row["id"] for row in payload["results"]]
        expected_size = min(args.page_size, args.subjects - (page_number - 1) * args.page_size)
        assert len(ids) == expected_size, (page_number, len(ids), expected_size)
        assert len(set(ids)) == len(ids), ids
        assert payload["count"] == args.subjects
        assert payload["num_pages"] == page_count

        query_rounds = len(queries.captured_queries)
        max_query_rounds = max(max_query_rounds, query_rounds)
        page_results.append(
            {
                "page": page_number,
                "returned_subjects": len(ids),
                "unique_subjects": len(set(ids)),
                "total_count": payload["count"],
                "query_rounds": query_rounds,
                "elapsed_ms": elapsed_ms,
                "query_sql": [query["sql"] for query in queries.captured_queries],
            }
        )

    # The un-deduplicated join shape expands one subject's duplicate rows.
    with connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT m.id
            FROM tests_approvalapplication m
            JOIN tests_approvalconfirmation cp
              ON cp.application_id = m.id AND cp.category_id = %s AND cp.status = 'valid'
            JOIN tests_approvalconfirmation cs
              ON cs.application_id = m.id AND cs.category_id = %s AND cs.status = 'valid'
            WHERE m.scope = 'bulk'
            ORDER BY m.sort_rank, m.id
            LIMIT %s
            """,
            [primary.pk, specialist.pk, args.page_size],
        )
        naive_ids = [row[0] for row in cursor.fetchall()]

    assert len(naive_ids) == args.page_size
    naive_unique = len(set(naive_ids))
    assert naive_unique == 1, naive_unique

    return {
        "pages_checked": pages_to_check,
        "page_results": page_results,
        "max_query_rounds_per_page": max_query_rounds,
        "query_round_bound": 3,
        "naive_joined_page_rows": len(naive_ids),
        "naive_joined_unique_subjects": naive_unique,
        "report_page_unique_subjects": args.page_size,
    }


def main() -> int:
    args = parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    configure_database(args.db)

    result = {"status": "ok", "db": str(args.db), "transport": "Django WSGI test client"}
    primary, specialist = seed_small_scenario()
    result["small_reports"] = verify_small_reports(primary, specialist)

    if not args.skip_scale:
        result["scale_seed"] = seed_large_relations(args.db, primary.pk, specialist.pk, args)
        result["large_pages"] = verify_large_pages(primary, specialist, args)
        assert result["large_pages"]["max_query_rounds_per_page"] <= result["large_pages"]["query_round_bound"]

    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    print("APPROVAL_VERIFY_RESULT " + json.dumps({
        "status": result["status"],
        "small": result["small_reports"],
        "scale_seed": result.get("scale_seed"),
        "large": {
            key: value
            for key, value in result.get("large_pages", {}).items()
            if key != "page_results"
        },
        "output": str(args.output),
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - verification script reports any failure
        print(f"APPROVAL_VERIFY_FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
        raise
