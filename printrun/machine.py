"""运行员日常使用的申领/发布/归还状态机。

铁律（来自事故复盘）：

1. **先落盘意图，再发网络请求**。任何阶段崩溃后，台账都能区分
   ``pending``（还未尝试）与 ``in_flight``（已处理、回执在途），
   复查不会再把已取消的印次重新领取。
2. 外部回执逐字保存，已完成的操作凭幂等键只生效一次；任何状态推进
   都必须持有真实、验签通过的外部回执。
3. 发布失败的原始证据进入只追加审计表，失败印次转入归还流程。
4. 归还自身异常（超时）只把印次置为 ``RETURN_IN_FLIGHT``，绝不标记完成；
   晚到的回执进入收件箱，由独立恢复程序核对。
"""

from __future__ import annotations

import uuid
from typing import Any

from .bureau import Receipt, RemoteFault
from .ledger import LocalLedger, new_key
from .transport import TimeoutFault, Transport


class WorkflowError(Exception):
    """工作流状态不允许该操作。"""


class PublishError(Exception):
    """发布阶段失败（原始失败会写入审计表）。"""


class PrintRunMachine:
    def __init__(self, ledger: LocalLedger, transport: Transport, pool: str):
        self.ledger = ledger
        self.transport = transport
        self.pool = pool
        transport.attach_ledger(ledger)

    @staticmethod
    def new_run_id() -> str:
        return f"run_{uuid.uuid4().hex[:16]}"

    # ------------------------------------------------------------------- claim
    def claim(self, *, number: str | None = None) -> str:
        """申领一个印次号，返回本机印次流水号。"""
        run_id = self.new_run_id()
        self.ledger.create_run(run_id, self.pool)

        idem_key = new_key("claim")
        # 第 1 步：意图先落盘（status=pending）。
        self.ledger.register_intent(run_id, "claim", idem_key)
        # 第 2 步：标记在途后发请求；崩溃/超时也留下明确痕迹。
        self.ledger.mark_in_flight(idem_key)
        try:
            receipt = self.transport.claim(self.pool, idem_key, number)
        except TimeoutFault as exc:
            # 服务端可能已生效：保持 in_flight，等待晚回执或恢复核对。
            self.ledger.note_error(idem_key, str(exc))
            return run_id
        except RemoteFault as exc:
            # 服务端明确失败：标记 failed，允许稍后用新幂等键重试。
            self.ledger.mark_failed(idem_key, str(exc))
            raise
        self._accept_claim_receipt(run_id, idem_key, receipt, source="sync")
        return run_id

    def retry_claim(self, run_id: str) -> str:
        """申领得到明确失败（RemoteFault）后的重试：使用全新幂等键。"""
        run = self.ledger.get_run(run_id)
        if run is None:
            raise WorkflowError(f"印次 {run_id} 不存在")
        if run["state"] != "INTENDED":
            raise WorkflowError(f"印次 {run_id} 状态为 {run['state']}，无需重试申领")
        idem_key = new_key("claim")
        self.ledger.register_intent(run_id, "claim", idem_key)
        self.ledger.mark_in_flight(idem_key)
        try:
            receipt = self.transport.claim(self.pool, idem_key)
        except TimeoutFault as exc:
            self.ledger.note_error(idem_key, str(exc))
            return run_id
        except RemoteFault as exc:
            self.ledger.mark_failed(idem_key, str(exc))
            raise
        self._accept_claim_receipt(run_id, idem_key, receipt, source="sync")
        return run_id

    def _accept_claim_receipt(self, run_id: str, idem_key: str,
                              receipt: Receipt, source: str) -> None:
        if not self.transport.bureau.verify(receipt):
            raise WorkflowError("申领回执验签失败，拒绝推进状态")
        self.ledger.save_receipt(idem_key, run_id, "claim", receipt, source)
        self.ledger.mark_done(idem_key)
        self.ledger.update_run_state(run_id, "CLAIMED", number=receipt.number)

    # ----------------------------------------------------------------- publish
    def publish(self, run_id: str, payload: dict[str, Any] | None = None) -> None:
        """发布印次。发布失败时保留原始失败证据并转入待归还流程。"""
        run = self.ledger.get_run(run_id)
        if run is None:
            raise WorkflowError(f"印次 {run_id} 不存在")
        if run["state"] != "CLAIMED":
            raise WorkflowError(f"印次 {run_id} 状态为 {run['state']}，不可发布")

        payload = payload or {"run_id": run_id, "number": run["number"]}
        try:
            self._do_publish(payload)
        except PublishError as exc:
            # 原始失败可查：只追加审计，随后进入归还流程。
            self.ledger.record_publish_failure(run_id, exc, payload)
            self.ledger.update_run_state(run_id, "PUBLISH_FAILED")
            raise

    @staticmethod
    def _do_publish(payload: dict[str, Any]) -> None:
        """发布动作本身（演示中按 payload 的 fail 开关制造原始失败）。"""
        if payload.get("fail"):
            raise PublishError(
                f"发布通道返回 500：印次 {payload.get('run_id')} 发布未完成"
            )

    # ----------------------------------------------------------------- release
    def release(self, run_id: str) -> None:
        """归还印次号。归还自身异常时保持在途，绝不虚报完成。"""
        run = self.ledger.get_run(run_id)
        if run is None:
            raise WorkflowError(f"印次 {run_id} 不存在")
        if run["state"] not in ("PUBLISH_FAILED", "CLAIMED"):
            raise WorkflowError(f"印次 {run_id} 状态为 {run['state']}，无需归还")
        if run["number"] is None:
            raise WorkflowError(f"印次 {run_id} 尚未拿到号码，无法归还")

        idem_key = new_key("release")
        self.ledger.register_intent(run_id, "release", idem_key)
        self.ledger.mark_in_flight(idem_key)
        self.ledger.update_run_state(run_id, "RETURN_IN_FLIGHT")
        try:
            receipt = self.transport.release(self.pool, run["number"], idem_key)
        except TimeoutFault as exc:
            # 归还自身异常：保持 RETURN_IN_FLIGHT + in_flight，等待恢复。
            self.ledger.note_error(idem_key, str(exc))
            return
        except RemoteFault as exc:
            self.ledger.mark_failed(idem_key, str(exc))
            raise
        self._accept_release_receipt(run_id, idem_key, receipt, source="sync")

    def _accept_release_receipt(self, run_id: str, idem_key: str,
                                receipt: Receipt, source: str) -> None:
        if not self.transport.bureau.verify(receipt):
            raise WorkflowError("归还回执验签失败，拒绝推进状态")
        self.ledger.save_receipt(idem_key, run_id, "release", receipt, source)
        self.ledger.mark_done(idem_key)
        self.ledger.update_run_state(run_id, "RETURNED")

    # ---------------------------------------------------------------- cancel
    def cancel_run(self, run_id: str, *, reason: str = "manual-cancel") -> None:
        """显式取消印次。

        取消后号源服务把号码置为 cancelled（不可再申领），台账置 CANCELLED。
        恢复程序对 CANCELLED 印次一律跳过，从机制上杜绝"复查重新领取
        已取消印次"的事故重演。
        """
        run = self.ledger.get_run(run_id)
        if run is None:
            raise WorkflowError(f"印次 {run_id} 不存在")
        if run["state"] == "CANCELLED":
            return  # 取消本身幂等
        if run["number"] is not None:
            self.transport.bureau.mark_cancelled(self.pool, run["number"])
        self.ledger.update_run_state(run_id, "CANCELLED")
        # 给该印次下所有未完成意图留痕，恢复扫描时据此跳过。
        for intent in self.ledger.unresolved_intents():
            if intent["run_id"] == run_id:
                self.ledger.note_error(
                    intent["idem_key"], f"cancelled: {reason}"
                )
