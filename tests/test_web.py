"""端到端：实际 Flask 表单提交、数据库落库与边侧通知。"""
from __future__ import annotations

import re
from html import unescape

from archive_copy import db


def _login(client, user_id: int):
    return client.post(f"/login/{user_id}", follow_redirects=True)


def _open_copy_page(client, source_id: int) -> tuple[str, str]:
    resp = client.get(f"/applications/{source_id}/copy")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    match = re.search(
        r'name="snapshot" value="([^"]+)"', html
    )
    assert match, "表单必须携带来源快照隐藏字段"
    return html, unescape(match.group(1))


def test_login_required_for_copy(client, seed_ids):
    resp = client.get(f"/applications/{seed_ids['source_id']}/copy",
                      follow_redirects=True)
    assert "请先选择一位管理员登录" in resp.get_data(as_text=True)


def test_full_flow_form_submit_creates_draft_and_sidebar_notice(
    client, conn, seed_ids
):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])

    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={
            "snapshot": snapshot,
            "title": "新申请（页面编辑）",
            "body": "保留的正文",
            "attachment_ids": [str(seed_ids["att_by_name"]["项目摘要"])],
            "remark_ids": [str(seed_ids["remark_by_text"]["评审意见：同意归档（有效）"])],
        },
        follow_redirects=True,
    )
    html = resp.get_data(as_text=True)
    assert "复制成功" in html

    # 数据库核对：新申请只含本次允许/勾选的内容
    new = conn.execute(
        "SELECT * FROM applications WHERE source_id=? ORDER BY id DESC LIMIT 1",
        (seed_ids["source_id"],),
    ).fetchone()
    assert new["status"] == db.STATUS_DRAFT
    assert new["title"] == "新申请（页面编辑）"
    atts = conn.execute(
        "SELECT name FROM attachments WHERE application_id=?", (new["id"],)
    ).fetchall()
    assert [r["name"] for r in atts] == ["项目摘要"]
    rems = conn.execute(
        "SELECT text FROM remarks WHERE application_id=?", (new["id"],)
    ).fetchall()
    assert len(rems) == 1

    # 边侧通知出现在页面侧栏
    assert "copy_success" in html or "已根据申请" in html


def test_cleared_optional_field_submitted_empty_is_saved_empty(
    client, conn, seed_ids
):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])

    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={"snapshot": snapshot, "title": "清空正文的申请", "body": ""},
        follow_redirects=True,
    )
    assert "复制成功" in resp.get_data(as_text=True)
    new = conn.execute(
        "SELECT body FROM applications WHERE title='清空正文的申请'"
    ).fetchone()
    assert new["body"] == ""  # 没有从原件回填


def test_required_title_validation(client, seed_ids):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])
    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={"snapshot": snapshot, "title": "", "body": "x"},
    )
    assert resp.status_code == 400
    assert "标题不能为空" in resp.get_data(as_text=True)


def test_withdrawn_remark_selection_fails_with_notice_and_no_new_app(
    client, conn, seed_ids
):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])
    before = conn.execute("SELECT COUNT(*) c FROM applications").fetchone()["c"]

    # 页面上撤回备注的勾选框是 disabled 的；直接提交也要被服务层拦下
    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={
            "snapshot": snapshot,
            "title": "想带撤回备注",
            "body": "",
            "remark_ids": [str(seed_ids["remark_by_text"]["旧版意见（已撤回）"])],
        },
        follow_redirects=True,
    )
    html = resp.get_data(as_text=True)
    assert "复制被拒绝" in html and "已撤回" in html
    assert conn.execute("SELECT COUNT(*) c FROM applications").fetchone()["c"] == before

    # 失败边侧通知
    notices = db.list_notifications(conn, seed_ids["alice"])
    assert any(n["category"] == "copy_failure" for n in notices)

    # 失败审计批次可在原件的 batches 页面复查
    audit = client.get(
        f"/applications/{seed_ids['source_id']}/batches"
    ).get_data(as_text=True)
    assert "failure" in audit and "已撤回" in audit


def test_concurrent_status_change_rejected_through_form(client, conn, seed_ids):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])

    # 另一个流程在提交前改变档案状态
    db.change_status(conn, seed_ids["source_id"], db.STATUS_WITHDRAWN,
                     note="外部流程撤回")
    conn.commit()

    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={"snapshot": snapshot, "title": "并发场景", "body": ""},
        follow_redirects=True,
    )
    html = resp.get_data(as_text=True)
    assert "来源状态已变化" in html
    # 没有新申请
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (seed_ids["source_id"],),
    ).fetchone()["c"] == 0


def test_out_of_scope_attachment_disabled_in_page_and_rejected_on_submit(
    client, conn, seed_ids
):
    # bob 只有 main 范围，att 范围条目在页面上应禁用
    _login(client, seed_ids["bob"])
    html, snapshot = _open_copy_page(client, seed_ids["source_id"])
    raw_id = seed_ids["att_by_name"]["原始数据集"]
    # 找到该条目所在行并确认 checkbox 被禁用、标注无权限
    row_pattern = re.compile(
        r'name="attachment_ids" value="' + str(raw_id) + r'"[^>]*disabled'
    )
    assert row_pattern.search(html)
    assert "无权限" in html

    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={
            "snapshot": snapshot,
            "title": "越权尝试",
            "body": "",
            "attachment_ids": [str(raw_id)],
        },
        follow_redirects=True,
    )
    assert "不在您的权限内" in resp.get_data(as_text=True)
    assert conn.execute(
        "SELECT COUNT(*) c FROM applications WHERE source_id=?",
        (seed_ids["source_id"],),
    ).fetchone()["c"] == 0


def test_source_remains_reviewable_after_success_and_failure(client, conn, seed_ids):
    _login(client, seed_ids["alice"])
    source_id = seed_ids["source_id"]

    # 一次失败
    _, snap1 = _open_copy_page(client, source_id)
    client.post(
        f"/applications/{source_id}/copy",
        data={
            "snapshot": snap1, "title": "失败的尝试", "body": "",
            "remark_ids": [str(seed_ids["remark_by_text"]["旧版意见（已撤回）"])],
        },
        follow_redirects=True,
    )
    # 一次成功
    _, snap2 = _open_copy_page(client, source_id)
    client.post(
        f"/applications/{source_id}/copy",
        data={"snapshot": snap2, "title": "成功的新申请", "body": "b"},
        follow_redirects=True,
    )

    # 原件详情仍可复查，内容与条目数量没变
    resp = client.get(f"/applications/{source_id}")
    assert resp.status_code == 200
    detail_html = resp.get_data(as_text=True)
    assert "原件正文：包含完整实验记录。" in detail_html
    assert conn.execute(
        "SELECT COUNT(*) c FROM attachments WHERE application_id=?", (source_id,)
    ).fetchone()["c"] == 3

    # 审计页同时列出失败与成功两条
    audit = client.get(f"/applications/{source_id}/batches").get_data(as_text=True)
    assert audit.count("failure") >= 1
    assert "success" in audit


def test_invalid_snapshot_is_rejected(client, seed_ids):
    _login(client, seed_ids["alice"])
    resp = client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={"snapshot": "not-json", "title": "x", "body": ""},
    )
    assert resp.status_code == 400
    assert "来源快照无效" in resp.get_data(as_text=True)


def test_sidebar_notifications_page_lists_events(client, conn, seed_ids):
    _login(client, seed_ids["alice"])
    _, snapshot = _open_copy_page(client, seed_ids["source_id"])
    client.post(
        f"/applications/{seed_ids['source_id']}/copy",
        data={"snapshot": snapshot, "title": "通知验证", "body": ""},
        follow_redirects=True,
    )
    resp = client.get("/notifications")
    assert resp.status_code == 200
    assert "copy_success" in resp.get_data(as_text=True)
