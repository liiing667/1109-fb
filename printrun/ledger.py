"""本机持久化台账（SQLite）。

台账是事故复盘的核心整改对象。旧台账只记"待归还/已归还"两个粗状态，
崩溃后无法区分一个待归还编号是**还没尝试**还是**已经处理过、回执在途**，
于是复查会把已经取消的印次重新领取。

新台账为每个阶段保存：

* ``intent``           —— 操作意图与幂等键，**在发起网络调用之前**落盘；
* ``external_receipt`` —— 号源服务返回的真实回执原文（逐字、可验签）；
* ``inbox_message``    —— 晚到回执的持久化收件箱；
* ``publish_audit``    —— 发布阶段的原始失败记录，只追加、不可修改；
* ``recovery_run`` / ``recovery_resolution`` —— 独立恢复的流水与逐笔收尾。

在途项通过部分索引 ``idx_intent_unresolved`` 精确定位，恢复检索只与
"未解决阶段"数量相关，与上千条已完成历史无关。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from .bureau import Receipt


class LedgerError(Exception):
    """台账状态不允许该操作。"""


# 印次在本机视角的生命周期状态。
STATES = (
    "INTENDED",          # 已登记申领意图，尚未成功拿到外部回执
    "CLAIMED",           # 已持有号源服务的申领回执
    "PUBLISH_FAILED",    # 发布阶段原始失败（有审计记录），等待归还
    "RETURN_IN_FLIGHT",  # 归还请求已发出，回执在途（超时/崩溃）
    "RETURNED",          # 已凭真实外部回执确认归还
    "CANCELLED",         # 号码被取消，禁止再次申领
)

TERMINAL_STATES = {"RETURNED", "CANCELLED"}


def _utcnow_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def new_key(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


class LocalLedger:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "LocalLedger":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS print_run (
                id           TEXT PRIMARY KEY,
                pool         TEXT NOT NULL,
                number       TEXT,
                state        TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                updated_at   TEXT NOT NULL
            );

            -- 每个阶段的操作意图；幂等键在网络调用前就持久化。
            CREATE TABLE IF NOT EXISTS intent (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id        TEXT NOT NULL REFERENCES print_run(id),
                stage         TEXT NOT NULL,
                idem_key      TEXT NOT NULL UNIQUE,
                status        TEXT NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 0,
                last_error    TEXT,
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            );

            -- 真实外部回执逐字保存；一张幂等键只对应一张回执（完成只出现一次）。
            CREATE TABLE IF NOT EXISTS external_receipt (
                idem_key     TEXT PRIMARY KEY,
                run_id       TEXT NOT NULL REFERENCES print_run(id),
                action       TEXT NOT NULL,
                receipt_id   TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                source       TEXT NOT NULL,
                received_at  TEXT NOT NULL
            );

            -- 晚回执持久化收件箱；applied 后保留消息本身用于审计。
            CREATE TABLE IF NOT EXISTS inbox_message (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                call_id      TEXT NOT NULL UNIQUE,
                idem_key     TEXT NOT NULL,
                action       TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                received_at  TEXT NOT NULL,
                applied      INTEGER NOT NULL DEFAULT 0,
                applied_at   TEXT
            );

            -- 发布阶段原始失败：只追加，永不更新、永不删除。
            CREATE TABLE IF NOT EXISTS publish_audit (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id       TEXT NOT NULL REFERENCES print_run(id),
                error_class  TEXT NOT NULL,
                message      TEXT NOT NULL,
                raw_payload  TEXT NOT NULL,
                created_at   TEXT NOT NULL
            );

            -- 恢复程序的每次独立运行。
            CREATE TABLE IF NOT EXISTS recovery_run (
                id            TEXT PRIMARY KEY,
                started_at    TEXT NOT NULL,
                finished_at   TEXT,
                scanned       INTEGER NOT NULL DEFAULT 0,
                resolved      INTEGER NOT NULL DEFAULT 0,
                inbox_used    INTEGER NOT NULL DEFAULT 0,
                fetch_used    INTEGER NOT NULL DEFAULT 0,
                retries_left  INTEGER NOT NULL DEFAULT 0
            );

            -- 恢复流水：已完成的上千条恢复记录都在这里，不参与在途检索。
            CREATE TABLE IF NOT EXISTS recovery_resolution (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id        TEXT NOT NULL REFERENCES recovery_run(id),
                run_id_print  TEXT NOT NULL,
                stage         TEXT NOT NULL,
                idem_key      TEXT NOT NULL,
                outcome       TEXT NOT NULL,
                receipt_id    TEXT,
                at            TEXT NOT NULL
            );

            -- 关键部分索引：只有未解决的意图会被恢复扫描。
            CREATE INDEX IF NOT EXISTS idx_intent_unresolved
                ON intent(stage, idem_key)
                WHERE status IN ('pending', 'in_flight', 'failed');
            CREATE INDEX IF NOT EXISTS idx_run_state ON print_run(state);
            CREATE INDEX IF NOT EXISTS idx_receipt_run ON external_receipt(run_id);
            """
        )
        self._db.commit()

    # ------------------------------------------------------------ print runs
    def create_run(self, run_id: str, pool: str) -> None:
        now = _utcnow_iso()
        self._db.execute(
            "INSERT INTO print_run(id, pool, state, created_at, updated_at) "
            "VALUES (?, ?, 'INTENDED', ?, ?)",
            (run_id, pool, now, now),
        )
        self._db.commit()

    def get_run(self, run_id: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM print_run WHERE id = ?", (run_id,)
        ).fetchone()

    def list_runs(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM print_run ORDER BY created_at, id"
        ).fetchall()

    def update_run_state(self, run_id: str, state: str, *,
                         number: str | None = None) -> None:
        if state not in STATES:
            raise LedgerError(f"未知状态: {state}")
        if number is not None:
            self._db.execute(
                "UPDATE print_run SET state = ?, number = ?, updated_at = ? WHERE id = ?",
                (state, number, _utcnow_iso(), run_id),
            )
        else:
            self._db.execute(
                "UPDATE print_run SET state = ?, updated_at = ? WHERE id = ?",
                (state, _utcnow_iso(), run_id),
            )
        self._db.commit()

    def runs_in_state(self, state: str) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM print_run WHERE state = ? ORDER BY id", (state,)
        ).fetchall()

    # ----------------------------------------------------------------- intents
    def register_intent(self, run_id: str, stage: str, idem_key: str) -> None:
        """网络调用**之前**调用：先落盘意图，崩溃后也能区分未尝试/在途。"""
        now = _utcnow_iso()
        try:
            self._db.execute(
                "INSERT INTO intent(run_id, stage, idem_key, status, created_at, "
                "updated_at) VALUES (?, ?, ?, 'pending', ?, ?)",
                (run_id, stage, idem_key, now, now),
            )
            self._db.commit()
        except sqlite3.IntegrityError as exc:
            raise LedgerError(f"幂等键已存在: {idem_key}") from exc

    def get_intent(self, idem_key: str) -> sqlite3.Row | None:
        return self._db.execute(
            "SELECT * FROM intent WHERE idem_key = ?", (idem_key,)
        ).fetchone()

    def mark_in_flight(self, idem_key: str, *, error: str | None = None) -> None:
        self._db.execute(
            "UPDATE intent SET status = 'in_flight', attempts = attempts + 1, "
            "last_error = ?, updated_at = ? WHERE idem_key = ?",
            (error, _utcnow_iso(), idem_key),
        )
        self._db.commit()

    def mark_failed(self, idem_key: str, error: str) -> None:
        self._db.execute(
            "UPDATE intent SET status = 'failed', attempts = attempts + 1, "
            "last_error = ?, updated_at = ? WHERE idem_key = ?",
            (error, _utcnow_iso(), idem_key),
        )
        self._db.commit()

    def note_error(self, idem_key: str, error: str) -> None:
        """记录一次在途错误（如超时），不改变 status、不重复计尝试次数。"""
        self._db.execute(
            "UPDATE intent SET last_error = ?, updated_at = ? WHERE idem_key = ?",
            (error, _utcnow_iso(), idem_key),
        )
        self._db.commit()

    def mark_done(self, idem_key: str) -> None:
        self._db.execute(
            "UPDATE intent SET status = 'done', updated_at = ? WHERE idem_key = ?",
            (_utcnow_iso(), idem_key),
        )
        self._db.commit()

    def unresolved_intents(self, stage: str | None = None) -> list[sqlite3.Row]:
        """恢复扫描入口：走部分索引，只命中 pending/in_flight 的未解决项。"""
        if stage is None:
            return self._db.execute(
                "SELECT * FROM intent WHERE status IN ('pending', 'in_flight', 'failed') "
                "ORDER BY id"
            ).fetchall()
        return self._db.execute(
            "SELECT * FROM intent WHERE stage = ? "
            "AND status IN ('pending', 'in_flight', 'failed') ORDER BY id",
            (stage,),
        ).fetchall()

    def count_unresolved(self) -> int:
        return self._db.execute(
            "SELECT COUNT(*) AS n FROM intent "
            "WHERE status IN ('pending', 'in_flight', 'failed')"
        ).fetchone()["n"]

    # ---------------------------------------------------------------- receipts
    def save_receipt(self, idem_key: str, run_id: str, action: str,
                     receipt: Receipt, source: str) -> None:
        """逐字保存真实外部回执。重复键必须是同一张回执，否则报错。"""
        existing = self._db.execute(
            "SELECT receipt_id FROM external_receipt WHERE idem_key = ?",
            (idem_key,),
        ).fetchone()
        if existing is not None:
            if existing["receipt_id"] != receipt.receipt_id:
                raise LedgerError(
                    f"幂等键 {idem_key} 出现了两张不同回执，拒绝写入"
                )
            return  # 同一张回执，保存动作天然幂等
        self._db.execute(
            "INSERT INTO external_receipt(idem_key, run_id, action, receipt_id, "
            "receipt_json, source, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (idem_key, run_id, action, receipt.receipt_id, receipt.to_json(),
             source, _utcnow_iso()),
        )
        self._db.commit()

    def get_receipt(self, idem_key: str) -> Receipt | None:
        row = self._db.execute(
            "SELECT receipt_json FROM external_receipt WHERE idem_key = ?",
            (idem_key,),
        ).fetchone()
        return None if row is None else Receipt.from_json(row["receipt_json"])

    def all_receipts(self, run_id: str) -> list[Receipt]:
        rows = self._db.execute(
            "SELECT receipt_json FROM external_receipt WHERE run_id = ? ORDER BY received_at",
            (run_id,),
        ).fetchall()
        return [Receipt.from_json(r["receipt_json"]) for r in rows]

    # ------------------------------------------------------------------- inbox
    def inbox_enqueue(self, call_id: str, key: str, action: str,
                      receipt_json: str) -> None:
        try:
            self._db.execute(
                "INSERT INTO inbox_message(call_id, idem_key, action, receipt_json, "
                "received_at) VALUES (?, ?, ?, ?, ?)",
                (call_id, key, action, receipt_json, _utcnow_iso()),
            )
            self._db.commit()
        except sqlite3.IntegrityError:
            # 同一次网络调用的晚回执重复投递：收件箱去重，不产生第二条消息。
            pass

    def unapplied_inbox(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM inbox_message WHERE applied = 0 ORDER BY id"
        ).fetchall()

    def mark_inbox_applied(self, message_id: int) -> None:
        self._db.execute(
            "UPDATE inbox_message SET applied = 1, applied_at = ? WHERE id = ?",
            (_utcnow_iso(), message_id),
        )
        self._db.commit()

    # ----------------------------------------------------------- publish audit
    def record_publish_failure(self, run_id: str, error: BaseException,
                               raw_payload: dict[str, Any]) -> None:
        """发布失败原始证据，只追加；审计表没有任何 UPDATE/DELETE 路径。"""
        self._db.execute(
            "INSERT INTO publish_audit(run_id, error_class, message, raw_payload, "
            "created_at) VALUES (?, ?, ?, ?, ?)",
            (run_id, type(error).__name__, str(error),
             json.dumps(raw_payload, ensure_ascii=False, sort_keys=True),
             _utcnow_iso()),
        )
        self._db.commit()

    def publish_audit_rows(self, run_id: str | None = None) -> list[sqlite3.Row]:
        if run_id is None:
            return self._db.execute(
                "SELECT * FROM publish_audit ORDER BY id"
            ).fetchall()
        return self._db.execute(
            "SELECT * FROM publish_audit WHERE run_id = ? ORDER BY id", (run_id,)
        ).fetchall()

    # -------------------------------------------------------------- recovery log
    def start_recovery_run(self, run_id: str) -> None:
        self._db.execute(
            "INSERT INTO recovery_run(id, started_at) VALUES (?, ?)",
            (run_id, _utcnow_iso()),
        )
        self._db.commit()

    def finish_recovery_run(self, run_id: str, *, scanned: int, resolved: int,
                            inbox_used: int, fetch_used: int,
                            retries_left: int) -> None:
        self._db.execute(
            "UPDATE recovery_run SET finished_at = ?, scanned = ?, resolved = ?, "
            "inbox_used = ?, fetch_used = ?, retries_left = ? WHERE id = ?",
            (_utcnow_iso(), scanned, resolved, inbox_used, fetch_used,
             retries_left, run_id),
        )
        self._db.commit()

    def add_resolution(self, recovery_run_id: str, print_run_id: str, stage: str,
                       idem_key: str, outcome: str,
                       receipt_id: str | None = None) -> None:
        self._db.execute(
            "INSERT INTO recovery_resolution(run_id, run_id_print, stage, idem_key, "
            "outcome, receipt_id, at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (recovery_run_id, print_run_id, stage, idem_key, outcome,
             receipt_id, _utcnow_iso()),
        )
        self._db.commit()

    def recovery_runs(self) -> list[sqlite3.Row]:
        return self._db.execute(
            "SELECT * FROM recovery_run ORDER BY started_at"
        ).fetchall()

    def resolution_count(self) -> int:
        return self._db.execute(
            "SELECT COUNT(*) AS n FROM recovery_resolution"
        ).fetchone()["n"]

    # ------------------------------------------------------------ introspection
    def counts_by_state(self) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT state, COUNT(*) AS n FROM print_run GROUP BY state"
        ).fetchall()
        return {r["state"]: r["n"] for r in rows}

    def explain_query_plan_unresolved(self) -> list[str]:
        """暴露查询计划，测试可断言恢复扫描确实走部分索引而非全表。"""
        rows = self._db.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM intent "
            "WHERE status IN ('pending', 'in_flight', 'failed')"
        ).fetchall()
        return [str(r[-1]) for r in rows]
