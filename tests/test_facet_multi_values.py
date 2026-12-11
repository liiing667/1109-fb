from urllib.parse import parse_qsl

import pytest_asyncio

from datasette.app import Datasette
from datasette.facets import (
    facet_selection_is_multi_value,
)
from datasette.utils.asgi import Request


AUDIT_SCHEMA = """
CREATE TABLE audit_sources (
    id INTEGER PRIMARY KEY,
    name TEXT
);

CREATE TABLE audit_categories (
    id INTEGER PRIMARY KEY,
    name TEXT
);

CREATE TABLE audit_logs (
    id INTEGER PRIMARY KEY,
    source_id INTEGER,
    message TEXT
);

CREATE TABLE audit_log_categories (
    log_id INTEGER,
    category_id INTEGER,
    PRIMARY KEY (log_id, category_id)
);

CREATE VIEW log_audit_report AS
SELECT
    l.id AS log_id,
    s.name AS source,
    c.name AS category,
    l.message AS message
FROM audit_logs l
LEFT JOIN audit_sources s ON s.id = l.source_id
LEFT JOIN audit_log_categories lc ON lc.log_id = l.id
LEFT JOIN audit_categories c ON c.id = lc.category_id;
"""

AUDIT_DATA = """
INSERT INTO audit_sources (id, name) VALUES
    (1, 'source-a'),
    (2, 'source-b'),
    (3, 'source-c');

INSERT INTO audit_categories (id, name) VALUES
    (1, 'cat-x'),
    (2, 'cat-y'),
    (3, 'cat-z');

INSERT INTO audit_logs (id, source_id, message) VALUES
    (1, 1, 'one'),
    (2, 1, 'two'),
    (3, 1, 'three'),
    (4, 2, 'four'),
    (5, 2, 'five'),
    (6, 2, 'six'),
    (7, 3, 'seven'),
    (8, 3, 'eight'),
    (9, 1, 'without category a'),
    (10, 2, 'without category b');

-- Several logs have multiple category associations; log 5 contributes two
-- rows to the y,z scope and the report view therefore repeats that business log.
INSERT INTO audit_log_categories (log_id, category_id) VALUES
    (1, 1), (1, 2),
    (2, 1),
    (3, 2),
    (4, 1),
    (5, 2), (5, 3),
    (6, 3),
    (7, 1),
    (8, 2), (8, 3);
"""


MULTI_PATH = (
    "/logaudit/log_audit_report.json"
    "?_facet=source&_facet=category"
    "&source__in=source-a,source-b"
    "&category__in=cat-y,cat-z"
    "&_size=2"
)


@pytest_asyncio.fixture
async def audit_ds():
    ds = Datasette()
    db = ds.add_memory_database("logaudit")
    await db.execute_write_script(AUDIT_SCHEMA + AUDIT_DATA)
    try:
        yield ds
    finally:
        ds.close()


async def fetch_all_rows(client, url):
    path = url.replace("http://localhost", "")
    rows = []
    while path:
        response = await client.get(path)
        assert response.status_code == 200, response.text
        data = response.json()
        rows.extend(data["rows"])
        next_url = data.get("next_url")
        path = next_url.replace("http://localhost", "") if next_url else None
    return rows


def facet_counts(facet_results, name):
    return {
        result["value"]: result["count"]
        for result in facet_results["results"][name]["results"]
    }


def test_multi_value_detection_distinguishes_repeated_equivalent_values():
    pairs = Request.fake(
        "/?source__in=source-a,source-b&source=source-a"
    ).query_string
    assert facet_selection_is_multi_value(parse_qsl(pairs), "source") is True

    pairs = Request.fake("/?source=source-a&source=source-a").query_string
    assert facet_selection_is_multi_value(parse_qsl(pairs), "source") is False

    pairs = Request.fake("/?source__in=source-a").query_string
    assert facet_selection_is_multi_value(parse_qsl(pairs), "source") is False


async def test_multi_value_facet_counts_scope_nulls_duplicates_and_pagination(
    audit_ds, monkeypatch
):
    grouped_queries = []
    original_execute = audit_ds.execute

    async def counting_execute(database, sql, *args, **kwargs):
        if "group by" in sql.lower():
            grouped_queries.append(sql)
        return await original_execute(database, sql, *args, **kwargs)

    monkeypatch.setattr(audit_ds, "execute", counting_execute)

    first_response = await audit_ds.client.get(MULTI_PATH)
    assert first_response.status_code == 200, first_response.text
    first_page = first_response.json()
    assert first_page["next_url"]

    facets = first_page["facet_results"]["results"]

    # The source facet ignores its own source__in selection, but keeps the
    # category multi-value filter. Source c is therefore still visible even
    # though the request only selected a and b.
    assert facet_counts(first_page["facet_results"], "source") == {
        "source-a": 2,
        "source-b": 3,
        "source-c": 2,
    }
    source_results = facets["source"]["results"]
    assert {r["value"]: r["selected"] for r in source_results} == {
        "source-a": True,
        "source-b": True,
        "source-c": False,
    }

    # The category facet ignores its own category__in selection, keeps the
    # source multi-value filter, and includes the NULL category bucket.
    assert facet_counts(first_page["facet_results"], "category") == {
        "cat-x": 3,
        "cat-y": 3,
        None: 2,
        "cat-z": 2,
    }
    category_results = facets["category"]["results"]
    assert {r["value"]: r["selected"] for r in category_results} == {
        "cat-x": False,
        "cat-y": True,
        None: False,
        "cat-z": True,
    }

    # One grouped aggregation per requested facet, never one scan per value.
    assert len(grouped_queries) == 2
    assert all("count(*) as count" in sql for sql in grouped_queries)

    # Following the paginated next URL must not change the facet totals.
    second_response = await audit_ds.client.get(
        first_page["next_url"].replace("http://localhost", "")
    )
    assert second_response.status_code == 200, second_response.text
    second_page = second_response.json()
    assert second_page["rows"] != first_page["rows"]
    assert facet_counts(second_page["facet_results"], "source") == facet_counts(
        first_page["facet_results"], "source"
    )
    assert facet_counts(second_page["facet_results"], "category") == facet_counts(
        first_page["facet_results"], "category"
    )

    # Every switchable candidate link reopens the same scoped business rows
    # used by its count. Fetch all pages because the test URL keeps _size=2.
    for facet_name in ("source", "category"):
        for result in facets[facet_name]["results"]:
            if result["selected"]:
                continue
            rows = await fetch_all_rows(audit_ds.client, result["toggle_url"])
            assert len(rows) == result["count"], (
                facet_name,
                result["value"],
                result["count"],
                rows,
            )

    # The source-c switch keeps category__in=(y,z). Log 8 has both y and z
    # associations, so the reopened report has two association rows for one
    # underlying log; COUNT(*) must match those visible report objects.
    source_c = next(
        r for r in facets["source"]["results"] if r["value"] == "source-c"
    )
    source_c_rows = await fetch_all_rows(audit_ds.client, source_c["toggle_url"])
    assert len(source_c_rows) == 2
    assert {row["log_id"] for row in source_c_rows} == {8}
    assert {row["category"] for row in source_c_rows} == {"cat-y", "cat-z"}

    # The NULL candidate link uses Datasette's IS NULL filter and reaches the
    # two logs without a category association under sources a and b.
    null_category = next(
        r for r in facets["category"]["results"] if r["value"] is None
    )
    assert "category__isnull=1" in null_category["toggle_url"]
    null_rows = await fetch_all_rows(audit_ds.client, null_category["toggle_url"])
    assert len(null_rows) == 2
    assert {row["log_id"] for row in null_rows} == {9, 10}


async def test_single_value_facet_path_keeps_existing_scope(audit_ds):
    # The old single-select path deliberately narrows its own facet to the
    # selected value; the multi-value scoping change must not alter it.
    response = await audit_ds.client.get(
        "/logaudit/log_audit_report.json?_facet=source&source=source-a"
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert facet_counts(data["facet_results"], "source") == {"source-a": 5}
    source_result = data["facet_results"]["results"]["source"]["results"][0]
    assert source_result["selected"] is True
    assert source_result["toggle_url"].endswith("_facet=source")
