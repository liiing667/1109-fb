"""真实查询与加载范围：只带几项时，SQL 用 IN 限定，加载量随选择增长。"""
from __future__ import annotations

from archive_copy import db
from archive_copy.service import (
    CopyFormData,
    build_snapshot,
    copy_application,
    fetch_attachments_by_selection,
)


class RecordingConnection:
    """代理 sqlite3.Connection，记录执行过的 SQL；支持按需注入故障。

    sqlite3 原生连接的 C 方法不能在实例上 monkeypatch，因此用代理对象。
    """

    def __init__(self, real, on_attachments_execute=None):
        self._real = real
        self.executed: list[tuple[str, tuple]] = []
        self._on_attachments_execute = on_attachments_execute

    def __getattr__(self, name):
        return getattr(self._real, name)

    def execute(self, sql, params=()):
        self.executed.append((sql, tuple(params)))
        if "FROM attachments" in sql and self._on_attachments_execute:
            self._on_attachments_execute(sql, params)
        return self._real.execute(sql, params)

    def executemany(self, sql, params):
        return self._real.executemany(sql, params)


def _bulk_source(conn, owner_id: int, n_attachments: int) -> int:
    source_id = db.create_application(
        conn, title=f"带 {n_attachments} 个条目的原件", body="bulk",
        scope=db.SCOPE_MAIN, status=db.STATUS_SUBMITTED, owner_id=owner_id,
    )
    for i in range(n_attachments):
        db.add_attachment(
            conn, source_id, f"条目-{i:04d}", f"content-{i}",
            scope=db.SCOPE_MAIN,
        )
    conn.commit()
    return source_id


def test_in_query_loads_only_selected_rows(conn, seed_ids):
    source_id = _bulk_source(conn, seed_ids["alice"], 200)
    all_ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM attachments WHERE application_id=? ORDER BY id",
            (source_id,),
        )
    ]
    selected = all_ids[:5]  # 200 项里只带 5 项

    recorder = RecordingConnection(conn)
    rows = fetch_attachments_by_selection(recorder, source_id, selected)

    assert len(rows) == 5
    assert {r["id"] for r in rows} == set(selected)
    # 真实 SQL 必须是带 IN 占位符的范围查询，而不是全表 SELECT
    sqls = [sql for sql, _ in recorder.executed if "FROM attachments" in sql]
    assert sqls and "IN (" in sqls[0]
    # 参数只有 source_id + 5 个勾选 ID，而不是 200 个
    params = [p for sql, p in recorder.executed if "FROM attachments" in sql][0]
    assert len(params) == 6


def test_loaded_row_count_grows_with_selection_not_total(conn, seed_ids):
    source_id = _bulk_source(conn, seed_ids["alice"], 100)
    all_ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM attachments WHERE application_id=? ORDER BY id",
            (source_id,),
        )
    ]

    def count_loaded_for(pick: int) -> int:
        selected = all_ids[:pick]
        loaded_rows = []

        def observe(sql, params):
            if "IN (" in sql:
                # 用独立游标统计该范围查询真实返回的行数
                cursor = conn.execute(sql, params)
                loaded_rows.extend(cursor.fetchall())

        recorder = RecordingConnection(conn, on_attachments_execute=observe)
        source = conn.execute(
            "SELECT * FROM applications WHERE id=?", (source_id,)
        ).fetchone()
        copy_application(
            recorder, source_id=source_id, actor_id=seed_ids["alice"],
            form=CopyFormData(
                title="t", body="", selected_attachment_ids=selected
            ),
            snapshot=build_snapshot(conn, source),
        )
        return len(loaded_rows)

    # 选 3 项就只加载 3 行，选 20 项加载 20 行——随选择数增长，与总数 100 无关
    assert count_loaded_for(3) == 3
    assert count_loaded_for(20) == 20


def test_empty_selection_issues_no_query(conn, seed_ids):
    source_id = _bulk_source(conn, seed_ids["alice"], 50)
    recorder = RecordingConnection(conn)
    assert fetch_attachments_by_selection(recorder, source_id, []) == []
    assert not any("FROM attachments" in sql for sql, _ in recorder.executed)
