"""运行员独立恢复程序。

恢复程序可以在**全新进程**里只凭两样东西收尾：

1. 本机持久化台账（意图、收件箱、真实回执留痕）；
2. 号源服务的只读回执核对接口（:meth:`Transport.fetch_receipt`）。

恢复顺序（每一步都只认真实外部回执）：

1. 先排空持久化收件箱——故障恢复前/后到达的晚回执，验签后直接对账；
2. 扫描未解决意图（部分索引，只含 pending/in_flight），逐笔向号源服务
   核对幂等键：服务端有回执就取回本地并推进状态；
3. 服务端查无此键，才说明请求从未生效，允许用**同一个幂等键**安全重放；
4. 已取消的印次一律跳过，绝不重新申领。

上千条已完成的恢复记录落在独立流水表中，恢复检索与网络往返只随
"未解决阶段"的数量增长。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .bureau import Receipt, RemoteFault
from .ledger import LocalLedger, new_key
from .transport import TimeoutFault, Transport


@dataclass
class RecoveryReport:
    recovery_id: str
    scanned: int = 0
    resolved_via_inbox: int = 0
    resolved_via_fetch: int = 0
    resolved_via_retry: int = 0
    skipped_cancelled: int = 0
    still_pending: int = 0
    network_round_trips: int = 0
    details: list[str] = field(default_factory=list)

    @property
    def resolved(self) -> int:
        return (
            self.resolved_via_inbox
            + self.resolved_via_fetch
            + self.resolved_via_retry
        )


class OperatorRecovery:
    def __init__(self, ledger: LocalLedger, transport: Transport, pool: str):
        self.ledger = ledger
        self.transport = transport
        self.pool = pool
        transport.attach_ledger(ledger)

    def run_once(self) -> RecoveryReport:
        recovery_id = new_key("rec")
        self.ledger.start_recovery_run(recovery_id)
        trips_before = self.transport.network_round_trips
        report = RecoveryReport(recovery_id=recovery_id)

        # 第 1 步：晚回执优先——收件箱里是服务端已生效的真实回执。
        report.resolved_via_inbox = self._drain_inbox(recovery_id, report)

        # 第 2 步：只扫描未解决意图（部分索引），历史已完成记录不参与。
        unresolved = self.ledger.unresolved_intents()
        report.scanned = len(unresolved)

        for intent in unresolved:
            key = intent["idem_key"]
            stage = intent["stage"]
            run = self.ledger.get_run(intent["run_id"])

            # 收件箱对账可能已经把这笔解决了。
            if self.ledger.get_intent(key)["status"] == "done":
                continue

            # 已取消印次：跳过，绝不重新申领（事故回归红线）。
            if run is not None and run["state"] == "CANCELLED":
                report.skipped_cancelled += 1
                report.still_pending += 1
                self.ledger.add_resolution(
                    recovery_id, run["id"], stage, key, "cancelled_run_skipped"
                )
                report.details.append(f"跳过已取消印次 {run['id']}（号码 {run['number']}）")
                continue

            # 第 3 步：只读核对，不产生任何副作用。
            receipt = self.transport.fetch_receipt(key)
            if receipt is not None:
                self._apply_remote_receipt(recovery_id, intent, receipt,
                                           "recovery_fetch", report)
                report.resolved_via_fetch += 1
                continue

            # 第 4 步：服务端确认从未收到该键，才用同一幂等键安全重放。
            self._safe_retry(recovery_id, intent, report)

        self.ledger.finish_recovery_run(
            recovery_id,
            scanned=report.scanned,
            resolved=report.resolved,
            inbox_used=report.resolved_via_inbox,
            fetch_used=report.resolved_via_fetch,
            retries_left=report.still_pending,
        )
        report.network_round_trips = (
            self.transport.network_round_trips - trips_before
        )
        return report

    # --------------------------------------------------------------- inbox
    def _drain_inbox(self, recovery_id: str, report: RecoveryReport) -> int:
        resolved = 0
        for message in self.ledger.unapplied_inbox():
            receipt = self.transport.bureau.require_verified(
                message["receipt_json"]
            )
            intent = self.ledger.get_intent(message["idem_key"])

            if intent is not None and intent["status"] != "done":
                self._apply_remote_receipt(
                    recovery_id, intent, receipt, "inbox", report,
                    record_outcome=True,
                )
                resolved += 1
            # 无论意图当前状态如何，消息都标记已处理，但消息本身保留可审计。
            self.ledger.mark_inbox_applied(message["id"])
        return resolved

    # ------------------------------------------------------------- applying
    def _apply_remote_receipt(self, recovery_id: str, intent, receipt: Receipt,
                              source: str, report: RecoveryReport, *,
                              record_outcome: bool = True) -> None:
        run_id = intent["run_id"]
        self.ledger.save_receipt(
            receipt.key, run_id, receipt.action, receipt, source
        )
        self.ledger.mark_done(receipt.key)

        run = self.ledger.get_run(run_id)
        if receipt.action == "claim":
            self.ledger.update_run_state(run_id, "CLAIMED", number=receipt.number)
        elif receipt.action == "release":
            self.ledger.update_run_state(run_id, "RETURNED")

        if record_outcome:
            outcome = (
                "resolved_via_inbox" if source == "inbox"
                else "resolved_via_fetch"
            )
            self.ledger.add_resolution(
                recovery_id, run_id, intent["stage"], receipt.key,
                outcome, receipt.receipt_id,
            )
        report.details.append(
            f"{run_id} 凭{source}回执 {receipt.receipt_id} 完成 {receipt.action}"
        )

    # ---------------------------------------------------------------- retry
    def _safe_retry(self, recovery_id: str, intent, report: RecoveryReport) -> None:
        key = intent["idem_key"]
        stage = intent["stage"]
        run = self.ledger.get_run(intent["run_id"])
        # 归还意图但号码尚未落盘（网络调用前崩溃）：不具备重放条件，
        # 保持未解决，等待人工或上游补偿，绝不发出盲请求。
        if stage == "release" and (run is None or run["number"] is None):
            report.still_pending += 1
            self.ledger.add_resolution(
                recovery_id, intent["run_id"], stage, key, "still_pending"
            )
            report.details.append(
                f"{intent['run_id']} 缺少号码，归还重放被安全拦截"
            )
            return
        try:
            if stage == "release":
                receipt = self.transport.release(
                    self.pool, run["number"], key
                )
            elif stage == "claim":
                # 注意：恢复只重放已有意图，绝不会为已取消印次发起新的申领。
                receipt = self.transport.claim(self.pool, key)
            else:
                report.still_pending += 1
                return
        except (TimeoutFault, RemoteFault) as exc:
            # 仍未解决：保留在途/失败状态，留下本次恢复的错误说明，等下一轮。
            self.ledger.note_error(key, f"recovery: {exc}")
            report.still_pending += 1
            self.ledger.add_resolution(
                recovery_id, run["id"], stage, key, "still_pending"
            )
            report.details.append(f"{run['id']} 重放仍未解决：{exc}")
            return

        self.ledger.save_receipt(
            key, run["id"], stage, receipt, "recovery_retry"
        )
        self.ledger.mark_done(key)
        if stage == "claim":
            self.ledger.update_run_state(run["id"], "CLAIMED",
                                         number=receipt.number)
        else:
            self.ledger.update_run_state(run["id"], "RETURNED")
        self.ledger.add_resolution(
            recovery_id, run["id"], stage, key,
            "resolved_via_retry", receipt.receipt_id,
        )
        report.resolved_via_retry += 1
        report.details.append(
            f"{run['id']} 重放成功，回执 {receipt.receipt_id}"
        )
