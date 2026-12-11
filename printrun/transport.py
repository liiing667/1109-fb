"""模拟网络传输层。

真实系统里，调用方发出请求后可能遇到三种情况：

1. 正常收到外部服务回执；
2. 服务端局部失败（:class:`~printrun.bureau.RemoteFault`），操作未生效，可重试；
3. 请求实际已在服务端生效，但响应在网络上丢失/超时——调用方只知道"在途"，
   不知道结果。之后那张**真实回执**会作为"晚回执"进入持久化收件箱。

本模块用方法级故障注入复现这些情况，并把每次网络往返都记入调用统计，
便于测试断言"检索、网络往返随未解决阶段增长，而不是随历史总量增长"。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .bureau import Receipt, RemoteFault

if TYPE_CHECKING:
    from .bureau import Bureau
    from .ledger import LocalLedger


class TransportError(Exception):
    """传输层基础异常。"""


class TimeoutFault(TransportError):
    """请求超时：服务端可能已生效也可能未生效，回执可能晚到。"""


@dataclass
class PendingCall:
    """一次"超时但服务端实际生效"的调用记录，晚回执据此投递。"""

    call_id: str
    action: str
    key: str
    pool: str
    number: str | None


class Transport:
    """号源服务的网络客户端。

    超时注入按"动作 + 幂等键"注册；超时的请求会真实打到服务端并生效，
    回执被暂存起来，之后由 :meth:`deliver_late_receipts` 投递到台账收件箱。
    """

    def __init__(self, bureau: "Bureau", ledger: "LocalLedger | None" = None):
        self._bureau = bureau
        self._ledger = ledger
        self._timeouts: dict[tuple[str, str], int] = {}
        self._pending: dict[str, PendingCall] = {}
        self.network_round_trips = 0

    def attach_ledger(self, ledger: "LocalLedger") -> None:
        self._ledger = ledger

    # ------------------------------------------------------------- fault rules
    def inject_timeout(self, action: str, key: str, *, times: int = 1) -> None:
        """让前 ``times`` 次匹配的调用以超时收场（服务端仍会真实生效）。"""
        self._timeouts[(action, key)] = self._timeouts.get((action, key), 0) + times

    def _take_timeout(self, action: str, key: str) -> bool:
        remaining = self._timeouts.get((action, key), 0)
        if remaining <= 0:
            return False
        self._timeouts[(action, key)] = remaining - 1
        return True

    # ------------------------------------------------------------------ calls
    def claim(self, pool: str, key: str, number: str | None = None) -> Receipt:
        self.network_round_trips += 1
        if self._take_timeout("claim", key):
            # 关键：超时不阻断服务端处理，调用方却只拿到 TimeoutFault。
            receipt = self._bureau.claim(pool, key, number)
            call_id = f"call_{uuid.uuid4().hex}"
            self._pending[call_id] = PendingCall(
                call_id, "claim", key, pool, receipt.number
            )
            raise TimeoutFault(
                f"申领请求超时，状态在途（key={key}）；服务端回执 {receipt.receipt_id} 滞留"
            )
        return self._bureau.claim(pool, key, number)

    def release(self, pool: str, number: str, key: str) -> Receipt:
        self.network_round_trips += 1
        if self._take_timeout("release", key):
            receipt = self._bureau.release(pool, number, key)
            call_id = f"call_{uuid.uuid4().hex}"
            self._pending[call_id] = PendingCall(
                call_id, "release", key, pool, number
            )
            raise TimeoutFault(
                f"归还请求超时，状态在途（key={key}）；服务端回执 {receipt.receipt_id} 滞留"
            )
        return self._bureau.release(pool, number, key)

    def fetch_receipt(self, key: str) -> Receipt | None:
        """恢复程序使用的回执核对接口：一次只读网络往返，不产生任何副作用。"""
        self.network_round_trips += 1
        return self._bureau.receipt_for(key)

    # ------------------------------------------------------------- late replies
    def pending_calls(self) -> list[PendingCall]:
        return list(self._pending.values())

    def deliver_late_receipts(self, *, only: set[str] | None = None) -> list[Receipt]:
        """把滞留的真实回执投递到台账的持久化收件箱。

        ``only`` 给定时只投递指定幂等键的回执（模拟"故障恢复前先到一份"）。
        投递前逐张向号源服务验签，晚回执必须是真实外部回执才会被接受。
        """
        if self._ledger is None:
            raise TransportError("传输层尚未挂接台账，无法投递晚回执")

        delivered: list[Receipt] = []
        for call_id, call in list(self._pending.items()):
            if only is not None and call.key not in only:
                continue
            receipt = self._bureau.receipt_for(call.key)
            if receipt is None:
                continue
            self._bureau.require_verified(receipt.to_dict())
            self._ledger.inbox_enqueue(
                call_id=call_id,
                key=call.key,
                action=call.action,
                receipt_json=receipt.to_json(),
            )
            del self._pending[call_id]
            delivered.append(receipt)
        return delivered

    # -------------------------------------------------------- introspection helpers
    @property
    def bureau(self) -> "Bureau":
        return self._bureau

    @staticmethod
    def is_remote_fault(exc: BaseException) -> bool:
        """RemoteFault 原样上抛，由调用方决定重试/失败落盘策略。"""
        return isinstance(exc, RemoteFault)
