"""归档材料复制为新申请 —— 领域模型与数据库层。

只依赖标准库 ``sqlite3``，用显式的连接与事务保证复制流程的原子性。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator, Optional

# 档案/申请状态
STATUS_DRAFT = "draft"          # 草稿（新申请的初始状态）
STATUS_SUBMITTED = "submitted"  # 已提交/已归档
STATUS_APPROVED = "approved"    # 已批准
STATUS_WITHDRAWN = "withdrawn"  # 已撤回

# 备注的生命周期状态（撤回的备注不得再被继承）
REMARK_ACTIVE = "active"
REMARK_WITHDRAWN = "withdrawn"

# 使用范围
SCOPE_MAIN = "main"      # 主记录级
SCOPE_ATTACHMENT = "att"  # 附属条目级

# 复制动作结果
RESULT_SUCCESS = "success"
RESULT_FAILURE = "failure"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    username    TEXT NOT NULL UNIQUE,
    scopes      TEXT NOT NULL DEFAULT ''   -- 逗号分隔，可访问的使用范围
);

CREATE TABLE IF NOT EXISTS applications (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL DEFAULT '',
    scope         TEXT NOT NULL DEFAULT 'main',
    status        TEXT NOT NULL DEFAULT 'draft',
    owner_id      INTEGER NOT NULL REFERENCES users(id),
    source_id     INTEGER REFERENCES applications(id),  -- 由哪份申请复制而来
    copy_batch_id INTEGER REFERENCES copy_batches(id),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    name        TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    scope       TEXT NOT NULL DEFAULT 'att',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remarks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    text        TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT 'active',  -- active / withdrawn
    created_at  TEXT NOT NULL,
    withdrawn_at TEXT
);

CREATE TABLE IF NOT EXISTS status_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    application_id INTEGER NOT NULL REFERENCES applications(id),
    old_status  TEXT,
    new_status  TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS copy_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id     INTEGER NOT NULL REFERENCES applications(id),
    actor_id      INTEGER NOT NULL REFERENCES users(id),
    allowed_scopes TEXT NOT NULL DEFAULT '',      -- 本次批准允许继承的范围
    allowed_attachment_ids TEXT NOT NULL DEFAULT '',  -- 允许携带的附属条目
    allowed_remark_ids TEXT NOT NULL DEFAULT '',
    result        TEXT NOT NULL,
    error         TEXT NOT NULL DEFAULT '',
    new_application_id INTEGER REFERENCES applications(id),
    source_snapshot TEXT NOT NULL DEFAULT '',     -- 提交时来源的状态快照
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id),
    category    TEXT NOT NULL,
    message     TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(db_path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：成功才提交，异常一律回滚。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------- 基础辅助

def create_user(conn: sqlite3.Connection, username: str, scopes: list[str]) -> int:
    cur = conn.execute(
        "INSERT INTO users (username, scopes) VALUES (?, ?)",
        (username, ",".join(scopes)),
    )
    return int(cur.lastrowid)


def get_user(conn: sqlite3.Connection, user_id: int) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM users WHERE id = ?", (user_id,)
    ).fetchone()


def user_scopes(user: sqlite3.Row) -> list[str]:
    return [s for s in user["scopes"].split(",") if s]


def create_application(
    conn: sqlite3.Connection,
    *,
    title: str,
    body: str,
    scope: str,
    status: str,
    owner_id: int,
) -> int:
    now = utcnow()
    cur = conn.execute(
        """INSERT INTO applications (title, body, scope, status, owner_id,
                                     created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (title, body, scope, status, owner_id, now, now),
    )
    app_id = int(cur.lastrowid)
    conn.execute(
        """INSERT INTO status_events (application_id, old_status, new_status,
                                      note, created_at)
           VALUES (?, NULL, ?, 'initial', ?)""",
        (app_id, status, now),
    )
    return app_id


def add_attachment(
    conn: sqlite3.Connection, application_id: int, name: str,
    content: str, scope: str = SCOPE_ATTACHMENT,
) -> int:
    cur = conn.execute(
        """INSERT INTO attachments (application_id, name, content, scope,
                                    created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (application_id, name, content, scope, utcnow()),
    )
    return int(cur.lastrowid)


def add_remark(
    conn: sqlite3.Connection, application_id: int, text: str
) -> int:
    cur = conn.execute(
        """INSERT INTO remarks (application_id, text, state, created_at)
           VALUES (?, ?, ?, ?)""",
        (application_id, text, REMARK_ACTIVE, utcnow()),
    )
    return int(cur.lastrowid)


def withdraw_remark(conn: sqlite3.Connection, remark_id: int) -> None:
    conn.execute(
        """UPDATE remarks SET state = ?, withdrawn_at = ? WHERE id = ?""",
        (REMARK_WITHDRAWN, utcnow(), remark_id),
    )


def change_status(
    conn: sqlite3.Connection, application_id: int, new_status: str,
    note: str = "",
) -> None:
    row = conn.execute(
        "SELECT status FROM applications WHERE id = ?", (application_id,)
    ).fetchone()
    now = utcnow()
    conn.execute(
        """INSERT INTO status_events (application_id, old_status, new_status,
                                      note, created_at)
           VALUES (?, ?, ?, ?, ?)""",
        (application_id, row["status"] if row else None, new_status, note, now),
    )
    conn.execute(
        "UPDATE applications SET status = ?, updated_at = ? WHERE id = ?",
        (new_status, now, application_id),
    )


def notify(
    conn: sqlite3.Connection, user_id: int, category: str, message: str
) -> int:
    cur = conn.execute(
        """INSERT INTO notifications (user_id, category, message, created_at)
           VALUES (?, ?, ?, ?)""",
        (user_id, category, message, utcnow()),
    )
    return int(cur.lastrowid)


def list_notifications(conn: sqlite3.Connection, user_id: int) -> list[sqlite3.Row]:
    return list(conn.execute(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY id", (user_id,)
    ))
