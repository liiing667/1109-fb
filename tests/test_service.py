"""服务层业务规则：允许继承范围、清空字段、撤回备注、并发变化、失败回滚。"""
from __future__ import annotations

import pytest

from archive_copy import db
from archive_copy.service import (
    CopyError,
    CopyFormData,
    SourceSnapshot,
    build_snapshot,
    copy_application,
    get_application_detail,
    list_copy_batches,
    load_source_for_form,
    reject_copy,
)


def _form_data(conn, ids, *, title=None, body="复制正文", atts=None, remarks=None):
    source = conn.execute(
        "SELECT * FROM applications WHERE id=?", (ids["source_id"],)
    ).fetchone()
    return CopyFormData(
        title=title if title is not None else source["title"],
        body=body,
        selected_attachment_ids=atts or [],
        selected_remark_ids=remarks or [],
    )


def _snapshot(conn, ids):
    source = conn.execute(
        "SELECT * FROM applications WHERE id=?", (ids["source_id"],)
    ).fetchone()
    return build_snapshot(conn, source)


def test_success_copies_only_allowed_fields_and_selected_rows(conn, seed_ids):
    ids = seed_ids
    form = _form_data(
        conn, ids,
        atts=[ids["att_by_name"]["项目摘要"]],
        remarks=[ids["remark_by_text"]["评审意见：同意归档（有效）"]],
    )
    new_id = copy_application(
        conn, source_id=ids["source_id"], actor_id=ids["alice"],
        form=form, snapshot=_snapshot(conn, ids),
    )

    detail = get_application_detail(conn, new_id)
    app = detail["application"]
    assert app["status"] == db.STATUS_DRAFT
    assert app["source_id"] == ids["source_id"]
    # 只带了 1 项附属条目、1 条备注，其余明确不存在
    assert [a["name"] for a in detail["attachments"]] == ["项目摘要"]
    assert len(detail["remarks"]) == 1
    assert detail["remarks"][0]["state"] == db.REMARK_ACTIVE

    # 原件完全没动，仍可复查
    source_detail = get_application_detail(conn, ids["source_id"])
    assert len(source_detail["attachments"]) == 3
    assert len(source_detail["remarks"]) == 2
    assert source_detail["application"]["status"] == db.STATUS_SUBMITTED


def test_cleared_optional_field_stays_empty_never_refilled(conn, seed_ids):
    """页面清空可选字段 body，保存后不得从原申请填回。"""
    ids = seed_ids
    source_body = conn.execute(
        "SELECT body FROM applications WHERE id=?", (ids["source_id"],)
    ).fetchone()["body"]
    assert source_body  # 原件正文非空

    form = _form_data(conn, ids, body="")  # 管理员在页面上清空
    new_id = copy_application(
        conn, source_id=ids["source_id"], actor_id=ids["alice"],
        form=form, snapshot=_snapshot(conn, ids),
    )
    new = conn.execute(
        "SELECT body, title FROM applications WHERE id=?", (new_id,)
    ).fetchone()
    assert new["body"] == ""  # 保持为空，没有回填原件正文
    assert new["title"]  # 标题仍按表单值保存


def test_unchecked_attachments_are_explicitly_absent(conn, seed_ids):
    ids = seed_ids
    form = _form_data(conn, ids, atts=[], remarks=[])
    new_id = copy_application(
        conn, source_id=ids["source_id"], actor_id=ids["alice"],
        form=form, snapshot=_snapshot(conn, ids),
    )
    detail = get_application_detail(conn, new_id)
    assert detail["attachments"] == []
    assert detail["remarks"] == []
    # 原件条目数量不变
    assert conn.execute(
        "SELECT COUNT(*) c FROM attachments WHERE application_id=?",
        (ids["source_id"],),
    ).fetchone()["c"] == 3


def test_withdrawn_remark_is_rejected_even_if_selected(conn, seed_ids):
    ids = seed_ids
    withdrawn = ids["remark_by_text"]["旧版意见（已撤回）"]
    form = _form_data(conn, ids, remarks=[withdrawn])
    with pytest.raises(CopyError, match="已撤回"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=_snapshot(conn, ids),
        )
    # 回滚：没有产生新申请
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (ids["source_id"],),
    ).fetchone()["c"] == 0


def test_concurrent_status_change_before_submit_is_rejected(conn, seed_ids):
    """另一个流程在提交前改变档案状态，复制必须被拒绝。"""
    ids = seed_ids
    snapshot = _snapshot(conn, ids)
    # 模拟另一个流程：状态从 submitted 变为 withdrawn
    db.change_status(conn, ids["source_id"], db.STATUS_WITHDRAWN, note="外部撤回")
    conn.commit()

    form = _form_data(conn, ids)
    with pytest.raises(CopyError, match="来源状态已变化"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=snapshot,
        )
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (ids["source_id"],),
    ).fetchone()["c"] == 0


def test_concurrent_remark_withdrawal_after_page_open_is_rejected(conn, seed_ids):
    """打开页面后备注被并发撤回：快照里是 active，提交时实际已 withdrawn。"""
    ids = seed_ids
    remark_id = ids["remark_by_text"]["评审意见：同意归档（有效）"]
    snapshot = _snapshot(conn, ids)
    assert snapshot.remark_states[remark_id] == db.REMARK_ACTIVE

    db.withdraw_remark(conn, remark_id)
    conn.commit()

    form = _form_data(conn, ids, remarks=[remark_id])
    with pytest.raises(CopyError, match="已撤回"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=snapshot,
        )


def test_concurrent_content_update_changes_updated_at_and_rejects(conn, seed_ids):
    ids = seed_ids
    snapshot = _snapshot(conn, ids)
    # 另一个流程改正文，updated_at 随之变化
    conn.execute(
        "UPDATE applications SET body='被外部修改', updated_at=? WHERE id=?",
        (db.utcnow(), ids["source_id"]),
    )
    conn.commit()
    with pytest.raises(CopyError, match="已被其他流程修改"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=_form_data(conn, ids), snapshot=snapshot,
        )


def test_actor_without_main_scope_cannot_copy(conn, seed_ids):
    """无权限的原对象：bob 只有 main 范围时能复制 main 主记录，
    但带 att 范围附属条目必须被拒绝。"""
    ids = seed_ids
    # bob 对 main 主记录有权限，但对 att 附属条目无权限
    form = _form_data(conn, ids, atts=[ids["att_by_name"]["原始数据集"]])
    with pytest.raises(CopyError, match="不在您的权限内"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["bob"],
            form=form, snapshot=_snapshot(conn, ids),
        )

    # 只带 main 范围的摘要则成功
    form_ok = _form_data(conn, ids, atts=[ids["att_by_name"]["项目摘要"]])
    new_id = copy_application(
        conn, source_id=ids["source_id"], actor_id=ids["bob"],
        form=form_ok, snapshot=_snapshot(conn, ids),
    )
    detail = get_application_detail(conn, new_id)
    assert [a["name"] for a in detail["attachments"]] == ["项目摘要"]


def test_main_record_out_of_scope_is_rejected(conn, seed_ids):
    ids = seed_ids
    # 新建一个 att 范围的原件，bob（仅 main）无权复制其主记录
    other = db.create_application(
        conn, title="受限原件", body="x", scope=db.SCOPE_ATTACHMENT,
        status=db.STATUS_SUBMITTED, owner_id=ids["alice"],
    )
    conn.commit()
    source = conn.execute(
        "SELECT * FROM applications WHERE id=?", (other,)
    ).fetchone()
    with pytest.raises(CopyError, match="原主记录使用范围"):
        copy_application(
            conn, source_id=other, actor_id=ids["bob"],
            form=CopyFormData(title="新", body=""),
            snapshot=build_snapshot(conn, source),
        )


def test_attachment_not_belonging_to_source_is_rejected(conn, seed_ids):
    ids = seed_ids
    # 另一份申请的附属条目 ID 混进勾选列表
    other_app = db.create_application(
        conn, title="另一份", body="", scope=db.SCOPE_MAIN,
        status=db.STATUS_SUBMITTED, owner_id=ids["alice"],
    )
    foreign = db.add_attachment(conn, other_app, "外来条目", "z")
    conn.commit()
    form = _form_data(conn, ids, atts=[foreign])
    with pytest.raises(CopyError, match="不存在或不属于原申请"):
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=_snapshot(conn, ids),
        )


def test_failure_rolls_back_partial_inserts(conn, seed_ids):
    """校验在插入新申请之后才失败时，半成品也必须随事务回滚。"""
    ids = seed_ids
    # 用 monkeypatch 思路：直接构造“插入后撤回备注”的场景——
    # 这里通过在 executemany 后抛错的包装连接验证回滚语义。
    form = _form_data(
        conn, ids,
        atts=[ids["att_by_name"]["项目摘要"]],
        remarks=[ids["remark_by_text"]["评审意见：同意归档（有效）"]],
    )

    class FlakyConnection:
        """第二次 executemany（写备注）时注入故障，验证事务回滚。"""

        def __init__(self, real):
            self._real = real
            self._calls = 0

        def __getattr__(self, name):
            return getattr(self._real, name)

        def execute(self, sql, params=()):
            return self._real.execute(sql, params)

        def executemany(self, sql, params):
            self._calls += 1
            if self._calls == 2:
                raise RuntimeError("simulated disk failure")
            return self._real.executemany(sql, params)

    with pytest.raises(RuntimeError, match="simulated disk failure"):
        copy_application(
            FlakyConnection(conn), source_id=ids["source_id"],
            actor_id=ids["alice"], form=form, snapshot=_snapshot(conn, ids),
        )

    # 没有留下半成品申请、附属条目或审计批次
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (ids["source_id"],),
    ).fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM copy_batches").fetchone()["c"] == 0
    # 原件依旧完整可复查
    assert get_application_detail(conn, ids["source_id"]) is not None


def test_reject_copy_records_audit_and_notification_without_business_rows(
    conn, seed_ids
):
    """失败路径：回滚后独立写审计批次 + 边侧通知，原件保持可复查。"""
    ids = seed_ids
    withdrawn = ids["remark_by_text"]["旧版意见（已撤回）"]
    form = _form_data(conn, ids, remarks=[withdrawn])
    snapshot = _snapshot(conn, ids)

    try:
        copy_application(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=snapshot,
        )
    except CopyError as exc:
        reject_copy(
            conn, source_id=ids["source_id"], actor_id=ids["alice"],
            form=form, snapshot=snapshot, reason=str(exc),
        )

    batches = list_copy_batches(conn, ids["source_id"])
    assert len(batches) == 1
    assert batches[0]["result"] == db.RESULT_FAILURE
    assert batches[0]["new_application_id"] is None
    assert "已撤回" in batches[0]["error"]
    # 审计里保留了当时勾选了什么
    assert batches[0]["allowed_remark_ids"] == str(withdrawn)

    notes = db.list_notifications(conn, ids["alice"])
    assert any(n["category"] == "copy_failure" for n in notes)
    # 没有新申请产生
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (ids["source_id"],),
    ).fetchone()["c"] == 0


def test_success_batch_and_notification_recorded(conn, seed_ids):
    ids = seed_ids
    form = _form_data(
        conn, ids, atts=[ids["att_by_name"]["项目摘要"]],
    )
    new_id = copy_application(
        conn, source_id=ids["source_id"], actor_id=ids["alice"],
        form=form, snapshot=_snapshot(conn, ids),
    )
    batches = list_copy_batches(conn, ids["source_id"])
    assert len(batches) == 1
    assert batches[0]["result"] == db.RESULT_SUCCESS
    assert batches[0]["new_application_id"] == new_id
    snap = SourceSnapshot.from_json(batches[0]["source_snapshot"])
    assert snap.source_id == ids["source_id"]
    notes = db.list_notifications(conn, ids["alice"])
    assert any(n["category"] == "copy_success" for n in notes)


def test_form_page_marks_permission_and_withdrawn_state(conn, seed_ids):
    ids = seed_ids
    bob = db.get_user(conn, ids["bob"])
    page = load_source_for_form(conn, ids["source_id"], bob)
    assert page["main_inheritable"] is True  # 主记录是 main，bob 有权限
    by_name = {item["row"]["name"]: item for item in page["attachments"]}
    assert by_name["项目摘要"]["inheritable"] is True
    assert by_name["原始数据集"]["inheritable"] is False
    assert "无权限" in by_name["原始数据集"]["forbidden_reason"]
    by_text = {item["row"]["text"]: item for item in page["remarks"]}
    assert by_text["旧版意见（已撤回）"]["inheritable"] is False


def test_source_missing_raises_copy_error(conn, seed_ids):
    ids = seed_ids
    actor = db.get_user(conn, ids["alice"])
    with pytest.raises(CopyError, match="原申请不存在"):
        load_source_for_form(conn, 99999, actor)
