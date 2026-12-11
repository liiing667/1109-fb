"""构造演示数据：主记录与附属条目使用范围不同、含已撤回备注。"""
from __future__ import annotations

import sqlite3

from . import db


def seed_demo(conn: sqlite3.Connection) -> dict:
    # 两位管理员：alice 拥有全部范围；bob 只有主记录范围，碰不到 att 范围条目
    alice = db.create_user(conn, "alice", [db.SCOPE_MAIN, db.SCOPE_ATTACHMENT])
    bob = db.create_user(conn, "bob", [db.SCOPE_MAIN])

    # 一份已归档的原申请：主记录是 main 范围
    source_id = db.create_application(
        conn,
        title="2026 年度科研归档（原件）",
        body="原件正文：包含完整实验记录。",
        scope=db.SCOPE_MAIN,
        status=db.STATUS_SUBMITTED,
        owner_id=alice,
    )

    # 附属条目范围不同：main 范围的摘要 + att 范围的原始数据
    att_summary = db.add_attachment(
        conn, source_id, "项目摘要", "摘要内容", scope=db.SCOPE_MAIN
    )
    att_raw = db.add_attachment(
        conn, source_id, "原始数据集", "RAW-BYTES...", scope=db.SCOPE_ATTACHMENT
    )
    att_extra = db.add_attachment(
        conn, source_id, "补充附件", "附件内容", scope=db.SCOPE_ATTACHMENT
    )

    remark_keep = db.add_remark(conn, source_id, "评审意见：同意归档（有效）")
    remark_old = db.add_remark(conn, source_id, "旧版意见（已撤回）")
    db.withdraw_remark(conn, remark_old)

    return {
        "alice": alice,
        "bob": bob,
        "source_id": source_id,
        "attachments": {
            "summary": att_summary,
            "raw": att_raw,
            "extra": att_extra,
        },
        "remarks": {"keep": remark_keep, "withdrawn": remark_old},
    }
