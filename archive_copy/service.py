"""复制归档材料为新申请的核心业务规则。

需求逐条落实：

1. 仅继承“本次允许”的字段/范围；主记录与附属条目使用范围不同，分别校验。
2. 页面上清空的可选字段必须保持为空，保存时不得再从原申请回填。
3. 附属条目（attachment）与备注（remark）按勾选显式携带；未勾选即明确删除。
4. 来源在提交前可能被另一个流程改动：提交时重新读取并核对状态/版本，
   已撤回的备注、已变化的来源一律拒绝，且失败不产生任何半成品。
5. 对原对象无权限（使用范围不匹配）的部分不允许继承。
6. 原件有很多条目但只带几项时，真实查询用 ``WHERE id IN (...)`` 限定范围，
   加载量随选择数量增长，而不是全表加载后在内存里过滤。
7. 原申请在成功与失败后都保持可复查：来源记录从不修改，
   每次尝试（含失败）都写入 ``copy_batches`` 审计记录并推送边侧通知。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Optional

from . import db


class CopyError(Exception):
    """复制被拒绝时抛出，消息可直接展示给管理员。"""


@dataclass
class CopyFormData:
    """管理表单提交的归一化结果。

    ``title`` / ``body`` 是页面上可编辑字段的当前值——管理员清空可选字段
    后这里就是空字符串，服务层必须原样落库而不是回退到来源值。
    """

    title: str
    body: str
    selected_attachment_ids: list[int] = field(default_factory=list)
    selected_remark_ids: list[int] = field(default_factory=list)


@dataclass
class SourceSnapshot:
    """打开复制页时记录的来源版本，提交时用于检测并发改动。"""

    source_id: int
    status: str
    updated_at: str
    remark_states: dict[int, str]

    def to_json(self) -> str:
        return json.dumps(
            {
                "source_id": self.source_id,
                "status": self.status,
                "updated_at": self.updated_at,
                "remark_states": {
                    str(k): v for k, v in self.remark_states.items()
                },
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str) -> "SourceSnapshot":
        data = json.loads(raw)
        return cls(
            source_id=int(data["source_id"]),
            status=data["status"],
            updated_at=data["updated_at"],
            remark_states={int(k): v for k, v in data["remark_states"].items()},
        )


# ------------------------------------------------------------ 读取与预览

def load_source_for_form(
    conn: sqlite3.Connection, source_id: int, actor: sqlite3.Row
) -> dict:
    """加载复制表单页所需数据，并按当前用户权限逐项标注可继承性。"""
    source = conn.execute(
        "SELECT * FROM applications WHERE id = ?", (source_id,)
    ).fetchone()
    if source is None:
        raise CopyError("原申请不存在或已被删除")

    allowed_scopes = set(db.user_scopes(actor))
    main_inheritable = source["scope"] in allowed_scopes

    attachments = list(conn.execute(
        "SELECT * FROM attachments WHERE application_id = ? ORDER BY id",
        (source_id,),
    ))
    remarks = list(conn.execute(
        "SELECT * FROM remarks WHERE application_id = ? ORDER BY id",
        (source_id,),
    ))

    return {
        "source": source,
        "main_inheritable": main_inheritable,
        "main_forbidden_reason": (
            "" if main_inheritable
            else f"原主记录使用范围 {source['scope']} 不在您的权限内"
        ),
        "attachments": [
            {
                "row": row,
                "inheritable": row["scope"] in allowed_scopes,
                "forbidden_reason": (
                    "" if row["scope"] in allowed_scopes
                    else f"使用范围 {row['scope']} 无权限"
                ),
            }
            for row in attachments
        ],
        "remarks": [
            {
                "row": row,
                # 已撤回的备注在表单页就不允许勾选
                "inheritable": row["state"] == db.REMARK_ACTIVE,
                "forbidden_reason": (
                    "" if row["state"] == db.REMARK_ACTIVE else "备注已撤回"
                ),
            }
            for row in remarks
        ],
        "snapshot": build_snapshot(conn, source),
    }


def build_snapshot(
    conn: sqlite3.Connection, source: sqlite3.Row
) -> SourceSnapshot:
    remark_states = {
        row["id"]: row["state"]
        for row in conn.execute(
            "SELECT id, state FROM remarks WHERE application_id = ?",
            (source["id"],),
        )
    }
    return SourceSnapshot(
        source_id=source["id"],
        status=source["status"],
        updated_at=source["updated_at"],
        remark_states=remark_states,
    )


def fetch_attachments_by_selection(
    conn: sqlite3.Connection, source_id: int, selected_ids: list[int]
) -> list[sqlite3.Row]:
    """按勾选 ID 做真实的范围查询。

    原件附带大量条目而本次只带几项时，SQL 用 ``WHERE id IN (...)`` 限定，
    查询/加载的行数恰好等于选择数（再加归属校验），不会把全部附属条目
    拉进内存后再过滤。
    """
    if not selected_ids:
        return []
    placeholders = ",".join("?" for _ in selected_ids)
    return list(conn.execute(
        f"""SELECT * FROM attachments
            WHERE application_id = ? AND id IN ({placeholders})
            ORDER BY id""",
        [source_id, *selected_ids],
    ))


def fetch_remarks_by_selection(
    conn: sqlite3.Connection, source_id: int, selected_ids: list[int]
) -> list[sqlite3.Row]:
    if not selected_ids:
        return []
    placeholders = ",".join("?" for _ in selected_ids)
    return list(conn.execute(
        f"""SELECT * FROM remarks
            WHERE application_id = ? AND id IN ({placeholders})
            ORDER BY id""",
        [source_id, *selected_ids],
    ))


# ------------------------------------------------------------ 复制主流程

def copy_application(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    actor_id: int,
    form: CopyFormData,
    snapshot: SourceSnapshot,
) -> int:
    """执行复制，返回新申请 ID。

    整个过程在一个事务内：任何一步校验失败都抛出 :class:`CopyError` 触发
    回滚，绝不产生缺少字段或携带越权/撤回内容的半成品新申请。失败审计由
    调用方在回滚后的独立事务里通过 :func:`reject_copy` 写入。
    """
    actor = db.get_user(conn, actor_id)
    if actor is None:
        raise CopyError("操作者不存在")
    allowed_scopes = set(db.user_scopes(actor))

    with db.transaction(conn):
        source = conn.execute(
            "SELECT * FROM applications WHERE id = ?", (source_id,)
        ).fetchone()
        if source is None:
            raise CopyError("原申请不存在或已被删除")

        # (1) 并发改动检测：来源状态或 updated_at 变化即拒绝
        if source["status"] != snapshot.status:
            raise CopyError(
                f"来源状态已变化：打开页面时为 {snapshot.status}，"
                f"提交时为 {source['status']}"
            )
        if source["updated_at"] != snapshot.updated_at:
            raise CopyError(
                "来源档案在您提交前已被其他流程修改，请重新打开复制页"
            )

        # (2) 主记录范围权限
        if source["scope"] not in allowed_scopes:
            raise CopyError(
                f"原主记录使用范围 {source['scope']} 不在您的权限内，"
                "不能复制主记录"
            )

        # (3) 附属条目：范围查询，逐条校验归属/权限
        attachments = fetch_attachments_by_selection(
            conn, source_id, form.selected_attachment_ids
        )
        found_att_ids = {row["id"] for row in attachments}
        missing_att = set(form.selected_attachment_ids) - found_att_ids
        if missing_att:
            raise CopyError(
                f"附属条目不存在或不属于原申请：{sorted(missing_att)}"
            )
        for row in attachments:
            if row["scope"] not in allowed_scopes:
                raise CopyError(
                    f"附属条目 {row['id']} 的使用范围 {row['scope']} "
                    "不在您的权限内"
                )

        # (4) 备注：范围查询 + 撤回检测（打开页面后的并发撤回也能拦住）
        remarks = fetch_remarks_by_selection(
            conn, source_id, form.selected_remark_ids
        )
        found_rem_ids = {row["id"] for row in remarks}
        missing_rem = set(form.selected_remark_ids) - found_rem_ids
        if missing_rem:
            raise CopyError(
                f"备注不存在或不属于原申请：{sorted(missing_rem)}"
            )
        for row in remarks:
            if row["state"] != db.REMARK_ACTIVE:
                raise CopyError(
                    f"备注 {row['id']} 已撤回，不能复制到新申请"
                )
            if snapshot.remark_states.get(row["id"]) != db.REMARK_ACTIVE:
                raise CopyError(
                    f"备注 {row['id']} 在打开页面后被撤回，请刷新后重试"
                )

        # (5) 建新申请。表单值原样使用——清空的可选字段保持为空，
        #     绝不从 source 回填。
        now = db.utcnow()
        cur = conn.execute(
            """INSERT INTO applications
                   (title, body, scope, status, owner_id, source_id,
                    created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                form.title,
                form.body,
                source["scope"],
                db.STATUS_DRAFT,
                actor_id,
                source_id,
                now,
                now,
            ),
        )
        new_id = int(cur.lastrowid)

        # 仅复制勾选且通过校验的附属条目；其余条目对新申请而言即明确不存在
        conn.executemany(
            """INSERT INTO attachments
                   (application_id, name, content, scope, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            [
                (new_id, row["name"], row["content"], row["scope"], now)
                for row in attachments
            ],
        )
        conn.executemany(
            """INSERT INTO remarks
                   (application_id, text, state, created_at)
               VALUES (?, ?, ?, ?)""",
            [
                (new_id, row["text"], db.REMARK_ACTIVE, now)
                for row in remarks
            ],
        )
        conn.execute(
            """INSERT INTO status_events
                   (application_id, old_status, new_status, note, created_at)
               VALUES (?, NULL, ?, 'copied', ?)""",
            (new_id, db.STATUS_DRAFT, now),
        )

        batch_id = _record_batch(
            conn, source_id=source_id, actor_id=actor_id, form=form,
            snapshot=snapshot, result=db.RESULT_SUCCESS, error="",
            new_application_id=new_id,
        )
        conn.execute(
            "UPDATE applications SET copy_batch_id = ? WHERE id = ?",
            (batch_id, new_id),
        )
        db.notify(
            conn, actor_id, "copy_success",
            f"已根据申请 #{source_id} 创建新申请 #{new_id}，"
            f"携带附属条目 {len(attachments)} 项、备注 {len(remarks)} 条",
        )
        return new_id


def reject_copy(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    actor_id: int,
    form: CopyFormData,
    snapshot: SourceSnapshot,
    reason: str,
) -> None:
    """失败路径：业务事务已回滚，在独立事务里登记审计与边侧通知。

    这样即使复制失败，原申请依旧可复查（从未被改动），且失败原因、
    当时勾选了哪些内容、来源快照都会保留下来。
    """
    with db.transaction(conn):
        _record_batch(
            conn, source_id=source_id, actor_id=actor_id, form=form,
            snapshot=snapshot, result=db.RESULT_FAILURE, error=reason,
            new_application_id=None,
        )
        db.notify(
            conn, actor_id, "copy_failure",
            f"复制申请 #{source_id} 失败：{reason}",
        )


def _record_batch(
    conn: sqlite3.Connection,
    *,
    source_id: int,
    actor_id: int,
    form: CopyFormData,
    snapshot: SourceSnapshot,
    result: str,
    error: str,
    new_application_id: Optional[int],
) -> int:
    actor = db.get_user(conn, actor_id)
    cur = conn.execute(
        """INSERT INTO copy_batches
               (source_id, actor_id, allowed_scopes, allowed_attachment_ids,
                allowed_remark_ids, result, error, new_application_id,
                source_snapshot, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            source_id,
            actor_id,
            ",".join(sorted(db.user_scopes(actor))) if actor else "",
            ",".join(str(i) for i in form.selected_attachment_ids),
            ",".join(str(i) for i in form.selected_remark_ids),
            result,
            error,
            new_application_id,
            snapshot.to_json(),
            db.utcnow(),
        ),
    )
    return int(cur.lastrowid)


# ------------------------------------------------------------ 复查辅助

def list_copy_batches(
    conn: sqlite3.Connection, source_id: int
) -> list[sqlite3.Row]:
    """某次原申请的全部复制尝试（成功与失败），供复查。"""
    return list(conn.execute(
        "SELECT * FROM copy_batches WHERE source_id = ? ORDER BY id",
        (source_id,),
    ))


def get_application_detail(
    conn: sqlite3.Connection, application_id: int
) -> Optional[dict]:
    app = conn.execute(
        "SELECT * FROM applications WHERE id = ?", (application_id,)
    ).fetchone()
    if app is None:
        return None
    attachments = list(conn.execute(
        "SELECT * FROM attachments WHERE application_id = ? ORDER BY id",
        (application_id,),
    ))
    remarks = list(conn.execute(
        "SELECT * FROM remarks WHERE application_id = ? ORDER BY id",
        (application_id,),
    ))
    events = list(conn.execute(
        "SELECT * FROM status_events WHERE application_id = ? ORDER BY id",
        (application_id,),
    ))
    return {
        "application": app,
        "attachments": attachments,
        "remarks": remarks,
        "status_events": events,
    }
