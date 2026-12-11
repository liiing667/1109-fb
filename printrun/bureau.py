"""外部号源服务（权威系统边界）。

号源服务是印次号的唯一权威：号码的可用/已占用/已取消状态以这里为准。
它对外提供三个能力：

``claim(pool, key, number=None)``
    申领一个号码；``key`` 是调用方生成的幂等键，同一个键的重复请求
    只会得到**同一张原始回执**，不会重复占用号码。

``release(pool, number, key)``
    归还号码；同样按幂等键去重。归还一个已经归还的号码不报错，
    返回的仍是首次归还时的那张回执（"完成的操作只出现一次"）。

``receipt_for(key)``
    凭幂等键取回历史回执的逐字副本，供独立恢复程序核对晚回执。

所有回执都带 HMAC-SHA256 签名，台账里保存的是外部服务的真实回执，
恢复程序可以独立验签，防止伪造或被篡改的"晚回执"驱动错误收尾。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class RemoteFault(Exception):
    """号源服务内部故障（服务端 5xx 的模拟）。"""


class ReceiptError(Exception):
    """回执缺失或验签失败。"""


# 号源服务的各阶段故障点；传输层据此制造"局部失败"。
FAULT_POINTS = ("claim", "release")


def _utcnow_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(frozen=True)
class Receipt:
    """外部服务返回的真实回执（不可变）。"""

    receipt_id: str
    key: str
    action: str          # "claim" | "release"
    pool: str
    number: str
    state: str           # 操作后号码在服务端的状态
    at: str
    signature: str

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "key": self.key,
            "action": self.action,
            "pool": self.pool,
            "number": self.number,
            "state": self.state,
            "at": self.at,
            "signature": self.signature,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Receipt":
        return cls(**data)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "Receipt":
        return cls.from_dict(json.loads(raw))

    def unsigned_payload(self) -> bytes:
        body = {k: v for k, v in self.to_dict().items() if k != "signature"}
        return json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")


class Bureau:
    """号源服务。数据落盘在独立的 SQLite 文件里，与本机台账物理隔离。"""

    def __init__(self, db_path: str | Path, *, secret: str = "bureau-shared-secret"):
        self.db_path = str(db_path)
        self._secret = secret.encode("utf-8")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(self.db_path)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    # ------------------------------------------------------------------ schema
    def _init_schema(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS numbers (
                pool      TEXT NOT NULL,
                number    TEXT NOT NULL,
                state     TEXT NOT NULL,            -- available | claimed | cancelled
                claimed_by_key TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (pool, number)
            );

            CREATE TABLE IF NOT EXISTS idempotency (
                idempotency_key TEXT PRIMARY KEY,
                receipt_json     TEXT NOT NULL
            );

            -- 每一次真正到达服务端的网络往返都留痕，供测试断言副作用次数。
            CREATE TABLE IF NOT EXISTS call_log (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                action     TEXT NOT NULL,
                key        TEXT NOT NULL,
                pool       TEXT,
                number     TEXT,
                at         TEXT NOT NULL,
                note       TEXT
            );

            -- 故障注入配置（fail N 次 / 总是失败），按动作+幂等键或仅按动作匹配。
            CREATE TABLE IF NOT EXISTS fault_config (
                id      INTEGER PRIMARY KEY AUTOINCREMENT,
                action  TEXT NOT NULL,
                key     TEXT,
                kind    TEXT NOT NULL,               -- fail_times | always
                times   INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        self._db.commit()

    # ------------------------------------------------------------- housekeeping
    def seed_pool(self, pool: str, numbers: list[str]) -> None:
        for number in numbers:
            self._db.execute(
                "INSERT OR IGNORE INTO numbers(pool, number, state, updated_at) "
                "VALUES (?, ?, 'available', ?)",
                (pool, number, _utcnow_iso()),
            )
        self._db.commit()

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Bureau":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -------------------------------------------------------------- fault rules
    def inject_fault(self, action: str, key: str | None, *, times: int | None = None) -> None:
        """注入故障。

        ``times`` 给整数表示前 N 次命中请求抛 :class:`RemoteFault`，
        给 ``None`` 表示总是失败。
        """
        kind = "always" if times is None else "fail_times"
        self._db.execute(
            "INSERT INTO fault_config(action, key, kind, times) VALUES (?, ?, ?, ?)",
            (action, key, kind, 0 if times is None else times),
        )
        self._db.commit()

    def _consume_fault(self, action: str, key: str) -> bool:
        row = self._db.execute(
            "SELECT id, kind, times FROM fault_config "
            "WHERE action = ? AND (key IS NULL OR key = ?) "
            "ORDER BY key DESC, id LIMIT 1",
            (action, key),
        ).fetchone()
        if row is None:
            return False
        if row["kind"] == "always":
            return True
        if row["times"] > 0:
            self._db.execute(
                "UPDATE fault_config SET times = times - 1 WHERE id = ?", (row["id"],)
            )
            return True
        return False

    # ------------------------------------------------------------------ receipts
    def _sign(self, receipt: Receipt) -> str:
        return hmac.new(
            self._secret, receipt.unsigned_payload(), hashlib.sha256
        ).hexdigest()

    def verify(self, receipt: Receipt) -> bool:
        expected = hmac.new(
            self._secret, receipt.unsigned_payload(), hashlib.sha256
        ).hexdigest()
        return hmac.compare_digest(expected, receipt.signature)

    def require_verified(self, raw: str | bytes | dict[str, Any]) -> Receipt:
        data = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        receipt = Receipt.from_dict(data)
        if not self.verify(receipt):
            raise ReceiptError(f"回执签名校验失败: {receipt.receipt_id}")
        return receipt

    def _store_receipt(self, key: str, receipt: Receipt) -> None:
        self._db.execute(
            "INSERT INTO idempotency(idempotency_key, receipt_json) VALUES (?, ?)",
            (key, receipt.to_json()),
        )

    def receipt_for(self, key: str) -> Receipt | None:
        row = self._db.execute(
            "SELECT receipt_json FROM idempotency WHERE idempotency_key = ?", (key,)
        ).fetchone()
        if row is None:
            return None
        return self.require_verified(row["receipt_json"])

    def _log_call(self, action: str, key: str, pool: str | None, number: str | None,
                  note: str = "") -> None:
        self._db.execute(
            "INSERT INTO call_log(action, key, pool, number, at, note) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (action, key, pool, number, _utcnow_iso(), note),
        )

    # -------------------------------------------------------------------- actions
    def claim(self, pool: str, key: str, number: str | None = None) -> Receipt:
        # 幂等去重：同一个键无论重试多少次，都返回同一张原始回执。
        existing = self.receipt_for(key)
        if existing is not None:
            self._log_call("claim", key, pool, existing.number, note="idempotent-replay")
            return existing

        if self._consume_fault("claim", key):
            self._log_call("claim", key, pool, number, note="remote-fault")
            self._db.commit()
            raise RemoteFault(f"号源服务申领失败（pool={pool}, key={key}）")

        with self._db:  # 服务端事务：号码占用与回执写入原子生效
            if number is None:
                row = self._db.execute(
                    "SELECT number FROM numbers WHERE pool = ? AND state = 'available' "
                    "ORDER BY number LIMIT 1",
                    (pool,),
                ).fetchone()
                if row is None:
                    raise RemoteFault(f"号码池 {pool} 已无可用号码")
                number = row["number"]
            else:
                row = self._db.execute(
                    "SELECT state FROM numbers WHERE pool = ? AND number = ?",
                    (pool, number),
                ).fetchone()
                if row is None:
                    raise RemoteFault(f"号码 {number} 不属于号码池 {pool}")
                if row["state"] != "available":
                    raise RemoteFault(f"号码 {number} 当前状态为 {row['state']}，不可申领")

            self._db.execute(
                "UPDATE numbers SET state = 'claimed', claimed_by_key = ?, "
                "updated_at = ? WHERE pool = ? AND number = ?",
                (key, _utcnow_iso(), pool, number),
            )
            receipt = self._make_receipt("claim", key, pool, number, "claimed")
            self._store_receipt(key, receipt)
            self._log_call("claim", key, pool, number)
        return receipt

    def release(self, pool: str, number: str, key: str) -> Receipt:
        existing = self.receipt_for(key)
        if existing is not None:
            self._log_call("release", key, pool, number, note="idempotent-replay")
            return existing

        if self._consume_fault("release", key):
            self._log_call("release", key, pool, number, note="remote-fault")
            self._db.commit()
            raise RemoteFault(f"号源服务归还失败（number={number}, key={key}）")

        with self._db:
            row = self._db.execute(
                "SELECT state FROM numbers WHERE pool = ? AND number = ?",
                (pool, number),
            ).fetchone()
            if row is None:
                raise RemoteFault(f"号码 {number} 不属于号码池 {pool}")

            if row["state"] != "available":
                # 正常路径：占用中的号码回到可用池。
                self._db.execute(
                    "UPDATE numbers SET state = 'available', claimed_by_key = NULL, "
                    "updated_at = ? WHERE pool = ? AND number = ?",
                    (_utcnow_iso(), pool, number),
                )
            # 已是 available 时不产生任何额外副作用（幂等键丢失的极端兜底）。

            receipt = self._make_receipt("release", key, pool, number, "available")
            self._store_receipt(key, receipt)
            self._log_call("release", key, pool, number)
        return receipt

    def mark_cancelled(self, pool: str, number: str) -> None:
        """运维侧把号码标记为取消（用于"复查重新领取已取消印次"的回归场景）。"""
        with self._db:
            self._db.execute(
                "UPDATE numbers SET state = 'cancelled', updated_at = ? "
                "WHERE pool = ? AND number = ?",
                (_utcnow_iso(), pool, number),
            )

    def _make_receipt(self, action: str, key: str, pool: str, number: str,
                      state: str) -> Receipt:
        receipt = Receipt(
            receipt_id=f"rcpt_{uuid.uuid4().hex}",
            key=key,
            action=action,
            pool=pool,
            number=number,
            state=state,
            at=_utcnow_iso(),
            signature="",
        )
        object.__setattr__(receipt, "signature", self._sign(receipt))
        return receipt

    # ------------------------------------------------------------- introspection
    def number_state(self, pool: str, number: str) -> str | None:
        row = self._db.execute(
            "SELECT state FROM numbers WHERE pool = ? AND number = ?", (pool, number)
        ).fetchone()
        return None if row is None else row["state"]

    def available_numbers(self, pool: str) -> list[str]:
        rows = self._db.execute(
            "SELECT number FROM numbers WHERE pool = ? AND state = 'available' "
            "ORDER BY number",
            (pool,),
        ).fetchall()
        return [r["number"] for r in rows]

    def call_count(self, action: str | None = None) -> int:
        """真正到达服务端的网络往返次数（含故障、含幂等重放请求）。"""
        if action is None:
            return self._db.execute("SELECT COUNT(*) AS n FROM call_log").fetchone()["n"]
        return self._db.execute(
            "SELECT COUNT(*) AS n FROM call_log WHERE action = ?", (action,)
        ).fetchone()["n"]

    def effective_call_count(self, action: str | None = None) -> int:
        """产生实际副作用的请求数（排除故障与幂等重放）。"""
        clause = "note = ''"
        params: tuple[Any, ...] = ()
        if action is not None:
            clause += " AND action = ?"
            params = (action,)
        return self._db.execute(
            f"SELECT COUNT(*) AS n FROM call_log WHERE {clause}", params
        ).fetchone()["n"]
