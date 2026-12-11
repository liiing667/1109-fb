"""端到端测试：申领、局部失败、归还自身异常、晚回执、独立恢复与最终可用编号。

运行：``python3 -m unittest tests.test_workflow -v``
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from printrun import (  # noqa: E402
    Bureau,
    LocalLedger,
    OperatorRecovery,
    PrintRunMachine,
    Transport,
    WorkflowError,
)
from printrun.bureau import ReceiptError, RemoteFault  # noqa: E402
from printrun.transport import TimeoutFault  # noqa: E402

POOL = "print-run-pool"
NUMBERS = [f"PR-{i:04d}" for i in range(1, 21)]


class WorkflowTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.bureau_db = os.path.join(self.tmp.name, "bureau.db")
        self.ledger_db = os.path.join(self.tmp.name, "ledger.db")
        self.bureau = Bureau(self.bureau_db)
        self.bureau.seed_pool(POOL, NUMBERS)
        self.ledger = LocalLedger(self.ledger_db)
        self.transport = Transport(self.bureau)
        self.machine = PrintRunMachine(self.ledger, self.transport, POOL)

    def tearDown(self) -> None:
        self.ledger.close()
        self.bureau.close()
        self.tmp.cleanup()

    # ------------------------------------------------ 1. 完整 happy path
    def test_01_happy_path_keeps_real_receipts(self) -> None:
        run_id = self.machine.claim()
        run = self.ledger.get_run(run_id)
        self.assertEqual(run["state"], "CLAIMED")
        number = run["number"]

        # 申领回执是真实外部回执：逐字保存且可独立验签。
        receipts = self.ledger.all_receipts(run_id)
        self.assertEqual(len(receipts), 1)
        self.assertTrue(self.bureau.verify(receipts[0]))
        self.assertEqual(receipts[0].action, "claim")
        self.assertEqual(receipts[0].number, number)

        self.machine.publish(run_id, {"run_id": run_id, "number": number})
        self.assertEqual(self.ledger.get_run(run_id)["state"], "CLAIMED")

        self.machine.release(run_id)
        self.assertEqual(self.ledger.get_run(run_id)["state"], "RETURNED")
        self.assertEqual(self.bureau.number_state(POOL, number), "available")

        # 申领+归还各只有一次产生副作用的服务端调用。
        self.assertEqual(self.bureau.effective_call_count("claim"), 1)
        self.assertEqual(self.bureau.effective_call_count("release"), 1)

        # 两个阶段各自留下真实回执。
        receipts = self.ledger.all_receipts(run_id)
        self.assertEqual([r.action for r in receipts], ["claim", "release"])
        self.assertTrue(all(self.bureau.verify(r) for r in receipts))

    # -------------------------------- 2. 事故主场景：三份申领、发布失败、两份归还、
    # ------------------------------------------------ 第三份晚回执、独立恢复
    def test_02_incident_scenario_late_receipt_and_independent_recovery(self) -> None:
        runs = [self.machine.claim() for _ in range(3)]
        numbers = [self.ledger.get_run(r)["number"] for r in runs]
        self.assertEqual(len(set(numbers)), 3)

        # 最后一次发布失败（原始失败可查），前两份正常发布。
        self.machine.publish(runs[0])
        self.machine.publish(runs[1])
        with self.assertRaises(Exception):
            self.machine.publish(
                runs[2], {"run_id": runs[2], "number": numbers[2], "fail": True}
            )
        self.assertEqual(
            self.ledger.get_run(runs[2])["state"], "PUBLISH_FAILED"
        )
        audit = self.ledger.publish_audit_rows(runs[2])
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["error_class"], "PublishError")
        self.assertIn("500", audit[0]["message"])

        # 第三份归还的回执在故障恢复前发出：归还请求超时，服务端却已生效。
        third_release_key = None
        original_register = self.ledger.register_intent

        def spy_register(run, stage, idem_key):
            nonlocal third_release_key
            if stage == "release" and run == runs[2]:
                third_release_key = idem_key
                self.transport.inject_timeout("release", idem_key)
            return original_register(run, stage, idem_key)

        self.ledger.register_intent = spy_register  # type: ignore[method-assign]
        self.machine.release(runs[0])
        self.machine.release(runs[1])
        self.machine.release(runs[2])  # 超时（服务端实际已归还）
        self.ledger.register_intent = original_register  # type: ignore[method-assign]
        self.assertIsNotNone(third_release_key)

        self.assertEqual(self.ledger.get_run(runs[0])["state"], "RETURNED")
        self.assertEqual(self.ledger.get_run(runs[1])["state"], "RETURNED")
        self.assertEqual(
            self.ledger.get_run(runs[2])["state"], "RETURN_IN_FLIGHT"
        )
        # 服务端视角：第三份其实已经归还（晚回执真实存在）。
        self.assertEqual(
            self.bureau.number_state(POOL, numbers[2]), "available"
        )

        # 台账能区分"还未尝试"与"已经处理过"：第三份意图明确是 in_flight。
        intent = self.ledger.get_intent(third_release_key)
        self.assertEqual(intent["status"], "in_flight")
        self.assertEqual(self.ledger.count_unresolved(), 1)

        # 故障恢复前，晚回执先到达收件箱（只投递第三份）。
        delivered = self.transport.deliver_late_receipts(only={third_release_key})
        self.assertEqual(len(delivered), 1)
        self.assertEqual(len(self.ledger.unapplied_inbox()), 1)

        # 运行员独立恢复：全新对象（模拟新进程），只凭台账与只读核对收尾。
        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        report = recovery.run_once()
        recovery.ledger.close()

        self.assertEqual(report.resolved_via_inbox, 1)
        self.assertEqual(report.resolved, 1)
        self.assertEqual(report.still_pending, 0)
        self.assertEqual(
            self.ledger.get_run(runs[2])["state"], "RETURNED"
        )

        # 完成的操作只出现一次：归还副作用总数仍是 3（晚回执没有触发二次归还）。
        self.assertEqual(self.bureau.effective_call_count("release"), 3)
        # 三个号码最终全部重新可用。
        self.assertEqual(sorted(self.bureau.available_numbers(POOL)), sorted(NUMBERS))

        # 收件箱消息保留并标记已处理，恢复流水里留有一条 inbox 收尾记录。
        self.assertEqual(len(self.ledger.unapplied_inbox()), 0)
        self.assertEqual(self.ledger.resolution_count(), 1)
        row = self.ledger._db.execute(
            "SELECT outcome FROM recovery_resolution"
        ).fetchone()
        self.assertEqual(row["outcome"], "resolved_via_inbox")

    # --------------------------------------- 3. 局部失败：明确 RemoteFault 可重试
    def test_03_remote_fault_then_retry_succeeds_once(self) -> None:
        # 申领第一次在服务端明确失败（未生效），第二次成功。
        # 故障键需要先知道幂等键，因此用自定义键的方式：先注册意图再注入。
        run_id = self.machine.new_run_id()
        self.ledger.create_run(run_id, POOL)
        from printrun.ledger import new_key

        key = new_key("claim")
        self.ledger.register_intent(run_id, "claim", key)
        self.bureau.inject_fault("claim", key, times=1)

        self.ledger.mark_in_flight(key)
        with self.assertRaises(RemoteFault):
            self.transport.claim(POOL, key)
        self.ledger.mark_failed(key, "simulated remote fault")

        # 用新幂等键走状态机重试，成功且只占用一个号码。
        run_id2 = self.machine.retry_claim(run_id)
        self.assertEqual(run_id2, run_id)
        self.assertEqual(self.ledger.get_run(run_id)["state"], "CLAIMED")
        self.assertEqual(self.bureau.effective_call_count("claim"), 1)

    # -------------------------- 4. 幂等：同键重放不产生第二次副作用
    def test_04_idempotent_replay_returns_same_receipt(self) -> None:
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        claim_key = next(
            r["idem_key"] for r in self.ledger._db.execute(
                "SELECT idem_key FROM intent WHERE run_id = ? AND stage='claim'",
                (run_id,),
            )
        )
        # 服务端视角重复请求：返回同一张原始回执。
        again = self.bureau.claim(POOL, claim_key)
        first = self.ledger.all_receipts(run_id)[0]
        self.assertEqual(again.receipt_id, first.receipt_id)
        self.assertEqual(self.bureau.effective_call_count("claim"), 1)
        # 号码仍然只被占用一个。
        self.assertEqual(self.bureau.number_state(POOL, number), "claimed")

    # -------------------- 5. 归还自身异常：服务端从未收到，恢复时安全重放
    def test_05_release_never_reached_server_recovery_retries_safely(self) -> None:
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        self.machine.publish(run_id, {"run_id": run_id, "number": number})

        # 走正常归还路径，但注入服务端故障：RemoteFault 表示请求到达却被拒绝，
        # 服务端不会写入任何成功回执。
        release_key = None
        original_register = self.ledger.register_intent

        def spy_register(run, stage, idem_key):
            nonlocal release_key
            if stage == "release":
                release_key = idem_key
                self.bureau.inject_fault("release", idem_key, times=1)
            return original_register(run, stage, idem_key)

        self.ledger.register_intent = spy_register  # type: ignore[method-assign]
        with self.assertRaises(RemoteFault):
            self.machine.release(run_id)
        self.ledger.register_intent = original_register  # type: ignore[method-assign]
        self.assertIsNotNone(release_key)

        # 服务端没有任何成功归还，号码仍被占用；台账保留 failed 的未解决意图。
        self.assertEqual(self.bureau.number_state(POOL, number), "claimed")
        self.assertEqual(
            self.ledger.get_intent(release_key)["status"], "failed"
        )
        self.assertEqual(self.ledger.count_unresolved(), 1)

        # 独立恢复：服务端查无此键 -> 用同一个幂等键重放一次即成功。
        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        trips_before = recovery.transport.network_round_trips
        report = recovery.run_once()
        recovery.ledger.close()

        self.assertEqual(report.resolved_via_retry, 1)
        self.assertEqual(report.resolved, 1)
        # 网络往返 = 1 次只读核对 + 1 次重放。
        self.assertEqual(report.network_round_trips, 2)
        self.assertEqual(self.ledger.get_run(run_id)["state"], "RETURNED")
        self.assertEqual(self.bureau.number_state(POOL, number), "available")
        # 归还副作用只发生一次。
        self.assertEqual(self.bureau.effective_call_count("release"), 1)
        self.assertEqual(trips_before, 0)  # 新进程视角的传输计数器从零开始

    # ---------------- 6. 恢复只追未解决项：上千条历史不参与检索与往返
    def test_06_thousands_of_completed_records_do_not_grow_recovery_cost(self) -> None:
        # 先制造 1000 条已完成的恢复流水（对应上千条已完成恢复记录）。
        from printrun.ledger import new_key

        dummy_run = self.machine.new_run_id()
        self.ledger.create_run(dummy_run, POOL)
        for i in range(1000):
            rec_id = new_key("rec")
            self.ledger.start_recovery_run(rec_id)
            self.ledger.add_resolution(
                rec_id, dummy_run, "release", new_key("old"),
                "resolved_via_fetch", f"rcpt_old_{i}",
            )
            self.ledger.finish_recovery_run(
                rec_id, scanned=1, resolved=1, inbox_used=0,
                fetch_used=1, retries_left=0,
            )
        self.assertEqual(self.ledger.resolution_count(), 1000)

        # 当前只有 1 份待归还编号，且归还超时在途。
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        self.machine.publish(run_id, {"run_id": run_id, "number": number})

        release_key = None
        original_register = self.ledger.register_intent

        def spy_register(run, stage, idem_key):
            nonlocal release_key
            if stage == "release":
                release_key = idem_key
                self.transport.inject_timeout("release", idem_key)
            return original_register(run, stage, idem_key)

        self.ledger.register_intent = spy_register  # type: ignore[method-assign]
        self.machine.release(run_id)  # 超时，服务端已生效
        self.ledger.register_intent = original_register  # type: ignore[method-assign]
        self.assertEqual(self.ledger.count_unresolved(), 1)

        # 晚回执此时尚未到达；恢复先只读核对，从服务端取回真实回执。
        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        report = recovery.run_once()
        recovery.ledger.close()

        self.assertEqual(report.scanned, 1)          # 只扫描 1 个未解决意图
        self.assertEqual(report.resolved_via_fetch, 1)
        self.assertEqual(report.network_round_trips, 1)  # 只有一次只读往返
        self.assertEqual(self.ledger.get_run(run_id)["state"], "RETURNED")
        self.assertEqual(self.bureau.number_state(POOL, number), "available")
        self.assertEqual(self.bureau.effective_call_count("release"), 1)

        # 查询计划确实走部分索引，而不是扫描上千条历史。
        plan = "\n".join(self.ledger.explain_query_plan_unresolved())
        self.assertIn("idx_intent_unresolved", plan)

    # ---------------- 7. 已取消印次绝不被重新申领（事故回归红线）
    def test_07_cancelled_print_run_is_never_reclaimed(self) -> None:
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        self.machine.cancel_run(run_id, reason="post-incident-cancel")

        # 号源服务侧号码已取消，任何申领（哪怕显式指定号码）都会被拒绝。
        self.assertEqual(self.bureau.number_state(POOL, number), "cancelled")
        from printrun.ledger import new_key

        with self.assertRaises(RemoteFault):
            self.bureau.claim(POOL, new_key("claim"), number=number)

        # 恢复扫描会跳过 CANCELLED 印次，且不发起任何申领网络往返。
        self.ledger.register_intent(run_id, "claim", new_key("claim"))
        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        trips_before = recovery.transport.network_round_trips
        report = recovery.run_once()
        recovery.ledger.close()

        self.assertEqual(report.skipped_cancelled, 1)
        self.assertEqual(report.resolved, 0)
        self.assertEqual(
            recovery.transport.network_round_trips - trips_before, 0
        )
        self.assertEqual(self.ledger.get_run(run_id)["state"], "CANCELLED")
        # 号码维持取消，没有变成 claimed。
        self.assertEqual(self.bureau.number_state(POOL, number), "cancelled")

    # ---------------- 8. 伪造/篡改的晚回执被验签拒绝
    def test_08_tampered_late_receipt_is_rejected(self) -> None:
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        self.machine.publish(run_id, {"run_id": run_id, "number": number})

        release_key = None
        original_register = self.ledger.register_intent

        def spy_register(run, stage, idem_key):
            nonlocal release_key
            if stage == "release":
                release_key = idem_key
                self.transport.inject_timeout("release", idem_key)
            return original_register(run, stage, idem_key)

        self.ledger.register_intent = spy_register  # type: ignore[method-assign]
        self.machine.release(run_id)
        self.ledger.register_intent = original_register  # type: ignore[method-assign]

        # 正常投递晚回执（验签通过）。
        self.transport.deliver_late_receipts()
        message = self.ledger.unapplied_inbox()[0]
        import json

        tampered = json.loads(message["receipt_json"])
        tampered["state"] = "claimed"  # 篡改内容，签名不再匹配
        self.ledger._db.execute(
            "UPDATE inbox_message SET receipt_json = ? WHERE id = ?",
            (json.dumps(tampered, ensure_ascii=False, sort_keys=True),
             message["id"]),
        )
        self.ledger._db.commit()

        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        with self.assertRaises(ReceiptError):
            recovery.run_once()
        recovery.ledger.close()
        # 印次没有被错误地标记完成。
        self.assertEqual(
            self.ledger.get_run(run_id)["state"], "RETURN_IN_FLIGHT"
        )

    # ---------------- 9. 网络调用前崩溃：意图 pending，恢复安全重放
    def test_09_crash_before_network_call_pending_intent_recovers(self) -> None:
        run_id = self.machine.new_run_id()
        self.ledger.create_run(run_id, POOL)
        from printrun.ledger import new_key

        key = new_key("release")
        # 只登记意图、模拟在发起网络调用前进程崩溃。
        self.ledger.register_intent(run_id, "release", key)
        fresh_ledger = LocalLedger(self.ledger_db)
        intent = fresh_ledger.get_intent(key)
        self.assertEqual(intent["status"], "pending")
        self.assertIn(intent["status"], ("pending", "in_flight", "failed"))
        fresh_ledger.close()

        # 该 run 还没有号码，恢复时 release 重放无法进行 -> 记 still_pending，
        # 不产生异常、不虚报完成。
        recovery = OperatorRecovery(
            LocalLedger(self.ledger_db), Transport(self.bureau), POOL
        )
        report = recovery.run_once()
        recovery.ledger.close()
        self.assertEqual(report.still_pending, 1)
        self.assertEqual(report.resolved, 0)
        # 只有一次只读核对往返；重放在本地就被安全拦截，没有发出盲目请求。
        self.assertEqual(report.network_round_trips, 1)

    # ---------------- 10. 恢复程序重复执行是零副作用空操作
    def test_10_repeated_recovery_runs_are_idempotent_noop(self) -> None:
        run_id = self.machine.claim()
        number = self.ledger.get_run(run_id)["number"]
        self.machine.publish(run_id, {"run_id": run_id, "number": number})

        release_key = None
        original_register = self.ledger.register_intent

        def spy_register(run, stage, idem_key):
            nonlocal release_key
            if stage == "release":
                release_key = idem_key
                self.transport.inject_timeout("release", idem_key)
            return original_register(run, stage, idem_key)

        self.ledger.register_intent = spy_register  # type: ignore[method-assign]
        self.machine.release(run_id)
        self.ledger.register_intent = original_register  # type: ignore[method-assign]
        self.transport.deliver_late_receipts()

        def new_recovery():
            return OperatorRecovery(
                LocalLedger(self.ledger_db), Transport(self.bureau), POOL
            )

        first = new_recovery()
        report1 = first.run_once()
        first.ledger.close()
        self.assertEqual(report1.resolved, 1)
        release_calls_after_first = self.bureau.effective_call_count("release")

        # 再跑两次恢复：没有未解决项，也没有晚回执 -> 零扫描、零往返、零新副作用。
        for _ in range(2):
            recovery = new_recovery()
            report = recovery.run_once()
            self.assertEqual(report.scanned, 0)
            self.assertEqual(report.resolved, 0)
            self.assertEqual(report.network_round_trips, 0)
            recovery.ledger.close()

        self.assertEqual(
            self.bureau.effective_call_count("release"),
            release_calls_after_first,
        )
        self.assertEqual(self.ledger.get_run(run_id)["state"], "RETURNED")
        self.assertEqual(self.bureau.number_state(POOL, number), "available")
        # 恢复流水里第一次的 inbox 收尾仍然只有一条，没有重复记录。
        rows = self.ledger._db.execute(
            "SELECT COUNT(*) AS n FROM recovery_resolution"
        ).fetchone()
        self.assertEqual(rows["n"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
