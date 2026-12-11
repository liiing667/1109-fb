#!/usr/bin/env python3
"""事故全流程演示。

复现叙事：
  三份单独可归还的印次号陆续领取 → 最后一次发布失败 → 两份成功归还 →
  第三份归还回执在故障恢复前发出（请求超时、服务端已生效）→
  运行员在独立进程里做恢复清理 → 晚回执核对、最终三个号码全部重新可用。

运行：``python3 demo/run_incident.py``
"""

from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printrun import (  # noqa: E402
    Bureau,
    LocalLedger,
    OperatorRecovery,
    PrintRunMachine,
    Transport,
)

POOL = "print-run-pool"
NUMBERS = [f"PR-{i:04d}" for i in range(1, 11)]


def line(title: str) -> None:
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def main() -> None:
    tmp = tempfile.mkdtemp(prefix="printrun-demo-")
    bureau_db = os.path.join(tmp, "bureau.db")
    ledger_db = os.path.join(tmp, "ledger.db")
    print(f"台账数据库:   {ledger_db}")
    print(f"号源服务数据库: {bureau_db}")

    bureau = Bureau(bureau_db)
    bureau.seed_pool(POOL, NUMBERS)
    ledger = LocalLedger(ledger_db)
    transport = Transport(bureau)
    machine = PrintRunMachine(ledger, transport, POOL)

    # 1) 三份印次号陆续申领 ----------------------------------------------
    line("阶段 1：三份单独可归还的印次号陆续申领")
    runs = [machine.claim() for _ in range(3)]
    numbers = [ledger.get_run(r)["number"] for r in runs]
    for r, n in zip(runs, numbers):
        receipt = ledger.all_receipts(r)[0]
        print(f"  {r} 领取号码 {n}，真实外部回执 {receipt.receipt_id} "
              f"（签名校验: {'通过' if bureau.verify(receipt) else '失败'}）")

    # 2) 发布：前两份成功，最后一次原始失败 -------------------------------
    line("阶段 2：发布——前两份成功，最后一次发布失败（原始失败可查）")
    machine.publish(runs[0], {"run_id": runs[0], "number": numbers[0]})
    machine.publish(runs[1], {"run_id": runs[1], "number": numbers[1]})
    try:
        machine.publish(
            runs[2], {"run_id": runs[2], "number": numbers[2], "fail": True}
        )
    except Exception as exc:
        print(f"  发布失败: {exc}")
    audit = ledger.publish_audit_rows(runs[2])[0]
    print(f"  只追加审计记录: {audit['error_class']} | {audit['message']}")
    print(f"  印次 {runs[2]} 状态 -> {ledger.get_run(runs[2])['state']}")

    # 3) 归还：两份成功，第三份归还自身异常（晚回执） ----------------------
    line("阶段 3：归还——两份成功；第三份请求超时，回执在故障恢复前发出")
    third_key: dict[str, str] = {}
    original_register = ledger.register_intent

    def spy_register(run, stage, idem_key):
        if stage == "release" and run == runs[2]:
            third_key["k"] = idem_key
            transport.inject_timeout("release", idem_key)
        return original_register(run, stage, idem_key)

    ledger.register_intent = spy_register  # type: ignore[method-assign]
    machine.release(runs[0])
    machine.release(runs[1])
    machine.release(runs[2])
    ledger.register_intent = original_register  # type: ignore[method-assign]

    for r in runs:
        print(f"  {r}（号码 {ledger.get_run(r)['number']}）台账状态 -> "
              f"{ledger.get_run(r)['state']}")
    intent = ledger.get_intent(third_key["k"])
    print(f"  第三份归还意图 status={intent['status']}（明确区分"
          f"'已处理、回执在途'，而非'还未尝试'）")
    print(f"  号源服务侧号码 {numbers[2]} 实际状态: "
          f"{bureau.number_state(POOL, numbers[2])}（服务端已归还）")

    # 4) 晚回执到达持久化收件箱 -------------------------------------------
    line("阶段 4：故障恢复前，第三份的真实回执晚到并进入持久化收件箱")
    delivered = transport.deliver_late_receipts(only={third_key["k"]})
    for receipt in delivered:
        print(f"  收到晚回执 {receipt.receipt_id}（action={receipt.action}, "
              f"number={receipt.number}），已验签并入收件箱")

    # 5) 运行员独立恢复（全新进程，只凭台账 + 只读核对） -------------------
    line("阶段 5：运行员独立恢复程序在全新进程中执行清理")
    recovery_ledger = LocalLedger(ledger_db)
    recovery = OperatorRecovery(recovery_ledger, Transport(bureau), POOL)
    report = recovery.run_once()
    print(f"  恢复批次:       {report.recovery_id}")
    print(f"  扫描未解决意图: {report.scanned}（上千条已完成记录不参与检索）")
    print(f"  收件箱对账:     {report.resolved_via_inbox}")
    print(f"  只读核对收尾:   {report.resolved_via_fetch}")
    print(f"  安全重放收尾:   {report.resolved_via_retry}")
    print(f"  仍未解决:       {report.still_pending}")
    print(f"  本次网络往返:   {report.network_round_trips}")
    for detail in report.details:
        print(f"    - {detail}")
    recovery_ledger.close()

    # 6) 最终核对 ----------------------------------------------------------
    line("阶段 6：最终核对——完成的操作只出现一次，号码全部重新可用")
    for r in runs:
        row = ledger.get_run(r)
        print(f"  {r} 号码 {row['number']} 最终状态: {row['state']}")
    print(f"  服务端申领副作用次数: {bureau.effective_call_count('claim')}")
    print(f"  服务端归还副作用次数: {bureau.effective_call_count('release')}（"
          f"晚回执没有触发第二次归还）")
    print(f"  号码池当前可用编号:   {', '.join(bureau.available_numbers(POOL))}")

    ledger.close()
    bureau.close()


if __name__ == "__main__":
    main()
