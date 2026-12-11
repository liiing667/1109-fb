import json
import multiprocessing
import os
import tempfile
import time
import unittest

from SpiffWorkflow.notification import (
    DuplicateNotificationError,
    NotificationInbox,
)


def _publish_worker(directory, count, payload_prefix):
    inbox = NotificationInbox(directory)
    try:
        for i in range(count):
            inbox.publish({"n": f"{payload_prefix}-{i}"})
    finally:
        inbox.close()


def _claim_ack_worker(directory, result_dir):
    # Each worker keeps claiming the oldest pending notification and
    # acknowledging it until the inbox is empty.  A notification must be
    # delivered to exactly one worker.
    inbox = NotificationInbox(directory)
    claimed_ids = []
    try:
        while True:
            notification = inbox.claim()
            if notification is None:
                if inbox.pending():
                    # Everything is momentarily leased by other workers.
                    time.sleep(0.01)
                    continue
                break
            inbox.ack(notification.id, {"by": os.getpid()})
            claimed_ids.append(notification.id)
    finally:
        inbox.close()
    with open(os.path.join(result_dir, f"worker-{os.getpid()}.json"), "w") as fh:
        json.dump(claimed_ids, fh)


def _atomic_strip_ack(inbox, notification_id):
    """Remove one id's receipts from every ack file (test crash simulation)."""
    target = str(notification_id)
    for path in (
        inbox.acks_path,
        inbox._ack_index_path,
        inbox._archive_path,
        inbox._acked_mark_path,
    ):
        if not os.path.exists(path):
            continue
        kept = []
        is_mark = os.path.basename(path) == NotificationInbox.ACKED_MARK
        with open(path, encoding="utf-8") as handle:
            if is_mark:
                try:
                    ids = [i for i in json.load(handle) if str(i) != target]
                except ValueError:
                    ids = []
                kept = [json.dumps(ids)]
            else:
                for line in handle:
                    if not line.strip():
                        continue
                    if json.loads(line).get("id") == target:
                        continue
                    kept.append(line if line.endswith("\n") else line + "\n")
        with open(path, "w", encoding="utf-8") as handle:
            handle.writelines(kept)


def _line_count(path):
    if not os.path.exists(path):
        return 0
    with open(path, encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


class NotificationInboxTest(unittest.TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()

    def _inbox(self, threshold=128):
        return NotificationInbox(self.tmpdir, compact_threshold=threshold)

    # ------------------------------------------------------------- delivery
    def test_delivery_is_durable_and_readable_back(self):
        inbox = self._inbox()
        notification = inbox.publish({"todo": "approve-1"}, id="app-1")
        self.assertEqual(notification.id, "app-1")
        self.assertEqual(notification.seq, 0)

        # A brand new process/instance must see the same record on disk.
        reloaded = inbox.reload()
        pending = reloaded.pending()
        self.assertEqual([n.id for n in pending], ["app-1"])
        self.assertEqual(pending[0].payload, {"todo": "approve-1"})

    def test_duplicate_publish_id_rejected(self):
        inbox = self._inbox()
        inbox.publish(id="x")
        with self.assertRaises(DuplicateNotificationError):
            inbox.publish(id="x")
        # The rejected publish must not have consumed a seq or added a record.
        self.assertEqual([n.id for n in inbox.pending()], ["x"])

    # ------------------------------------------------- claim then crash case
    def test_claim_without_ack_keeps_notification_pending(self):
        inbox = NotificationInbox(self.tmpdir, claim_lease_seconds=0.05)
        inbox.publish({"v": 1})
        inbox.publish({"v": 2})

        # An external worker picks the item up but exits before writing any
        # result.  The durable lease briefly hides it from other processes...
        claimed = inbox.claim()
        self.assertEqual(claimed.seq, 0)
        # The leased item cannot be handed out again; the next one can be.
        other = inbox.claim()
        self.assertEqual(other.id, "1")
        self.assertIsNone(inbox.claim())
        self.assertIn(claimed.id, inbox.active_claims())

        # ...and once the lease expires (simulating a dead worker) the item is
        # claimable again after a reload, without ever having been lost.
        time.sleep(0.06)
        reloaded = inbox.reload()
        again = reloaded.claim()
        self.assertIsNotNone(again)
        self.assertEqual(again.id, claimed.id)

    def test_release_claim_makes_item_available_immediately(self):
        inbox = self._inbox()
        inbox.publish({"v": 1})
        claimed = inbox.claim()
        self.assertIsNone(inbox.claim())
        inbox.release_claim(claimed.id)
        reclaimed = inbox.reload().claim()
        self.assertEqual(reclaimed.id, claimed.id)

    def test_ack_receipt_is_readable_back_after_reload(self):
        inbox = self._inbox()
        notification = inbox.publish({"v": 1})
        receipt = inbox.ack(notification.id, result={"business_receipt": 42})
        self.assertFalse(receipt.duplicate)
        self.assertFalse(receipt.late)

        reloaded = inbox.reload()
        self.assertEqual(reloaded.pending(), [])
        stored = reloaded.receipts()[notification.id]
        self.assertEqual(stored.result, {"business_receipt": 42})
        self.assertEqual(stored.seq, notification.seq)

    # ------------------------------------------------------------- ordering
    def test_remaining_notifications_keep_relative_order(self):
        inbox = self._inbox()
        ids = [inbox.publish({"i": i}).id for i in range(6)]
        # Acknowledge out of order, including middle and first items.
        inbox.ack(ids[1])
        inbox.ack(ids[3])
        inbox.ack(ids[0])
        survivors = [n.id for n in inbox.pending()]
        self.assertEqual(survivors, [ids[2], ids[4], ids[5]])

        # New notifications appended afterwards go to the tail and do not
        # reorder the older survivors.
        new_ids = [n.id for n in inbox.publish_many([{"new": 1}, {"new": 2}])]
        survivors = [n.id for n in inbox.pending()]
        self.assertEqual(survivors, [ids[2], ids[4], ids[5]] + new_ids)

        # The order survives a reload.
        reloaded = inbox.reload()
        self.assertEqual([n.id for n in reloaded.pending()], survivors)

    # ------------------------------------------------------ idempotent acks
    def test_duplicate_ack_is_idempotent_and_isolated(self):
        inbox = self._inbox()
        first = inbox.publish({"k": 1})
        second = inbox.publish({"k": 2})

        receipt = inbox.ack(first.id, result="done")
        repeat = inbox.ack(first.id, result="different-attempt")
        repeat_again = inbox.ack(first.id)

        self.assertTrue(repeat.duplicate)
        self.assertTrue(repeat_again.duplicate)
        # The original business receipt is preserved.
        self.assertEqual(repeat.result, "done")

        # The other notification is completely untouched.
        pending = [n.id for n in inbox.pending()]
        self.assertEqual(pending, [second.id])
        receipts = inbox.receipts()
        self.assertEqual(set(receipts), {first.id})

    # ------------------------------------------------- partial ack + reload
    def test_partial_acks_reload_and_late_old_ack(self):
        inbox = self._inbox(threshold=4)
        notifications = inbox.publish_many([{"i": i} for i in range(8)])
        # Process and acknowledge the first three; the fourth is picked up and
        # compacted away only after its (late) receipt finally lands.
        for notification in notifications[:3]:
            inbox.ack(notification.id, result=f"r-{notification.id}")
        inbox.ack(notifications[3].id, result="r-3")

        # Compact the settled prefix, then simulate a full process reload.
        removed = inbox.compact_journal()
        self.assertEqual(removed, 4)
        reloaded = inbox.reload()
        self.assertEqual(
            [n.id for n in reloaded.pending()],
            [n.id for n in notifications[4:]],
        )

        # A late, stale acknowledgement for an already-compacted item that was
        # never recorded as done must not be lost, and must not resurrect or
        # disturb any live notification.
        orphan = notifications[3]
        # Remove its prior receipt to emulate the worker having crashed before
        # the ack, with only the delivery having been compacted out of view.
        _atomic_strip_ack(reloaded, orphan.id)
        reloaded = reloaded.reload()
        late = reloaded.ack(orphan.id, result="late-receipt")
        self.assertTrue(late.late)
        self.assertEqual(
            [n.id for n in reloaded.pending()],
            [n.id for n in notifications[4:]],
        )
        stored = reloaded.receipts()[orphan.id]
        self.assertEqual(stored.result, "late-receipt")
        self.assertTrue(stored.late)

        # New work published after the reload joins the tail of the survivors.
        fresh = reloaded.publish({"fresh": True})
        self.assertEqual(
            [n.id for n in reloaded.pending()][-1],
            fresh.id,
        )

    # ------------------------------------------------------------- compaction
    def test_scan_cost_does_not_grow_with_confirmed_history(self):
        inbox = self._inbox(threshold=16)
        total = 400
        notifications = inbox.publish_many([{"i": i} for i in range(total)])

        # Acknowledge everything except the final five, compacting in batches.
        for notification in notifications[:-5]:
            inbox.ack(notification.id, result="ok")
            inbox.maybe_compact()
        # A final forced pass converges the journal to the outstanding window.
        inbox.maybe_compact(force=True)

        stats = inbox.stats()
        # The live journal contains only the outstanding window...
        self.assertEqual(stats["known_notifications"], 5)
        self.assertEqual(stats["pending"], 5)
        self.assertEqual(stats["high_water"], total - 5)
        journal_lines = _line_count(inbox.journal_path)
        self.assertEqual(journal_lines, 5)

        # ...and the full confirmed history is still readable back.
        receipts = inbox.receipts()
        self.assertEqual(len(receipts), total - 5)
        for notification in notifications[:-5]:
            self.assertIn(notification.id, receipts)

        # Scanning a fresh inbox stays cheap regardless of history length:
        # pending() reads files bounded by the outstanding window only.
        reloaded = inbox.reload()
        start = time.perf_counter()
        for _ in range(200):
            pending = reloaded.pending()
        elapsed = time.perf_counter() - start
        self.assertEqual(len(pending), 5)
        self.assertLess(elapsed, 2.0)

    def test_ack_log_rotation_keeps_hot_path_bounded(self):
        inbox = self._inbox(threshold=8)
        notifications = inbox.publish_many([{"i": i} for i in range(40)])
        for notification in notifications[:30]:
            inbox.ack(notification.id)

        rotated = inbox.rotate_ack_log()
        self.assertGreater(rotated, 0)
        # Incremental log is truncated, index is limited to live ids, and the
        # archive still holds every receipt.
        self.assertEqual(os.path.getsize(inbox.acks_path), 0)
        self.assertLessEqual(_line_count(inbox._ack_index_path), len(notifications))
        self.assertEqual(_line_count(inbox._archive_path), 30)
        self.assertEqual(len(inbox.receipts()), 30)
        # Survivors are still correctly reported after rotation.
        self.assertEqual(
            [n.id for n in inbox.pending()],
            [n.id for n in notifications[30:]],
        )
        # A repeated ack after rotation is still detected as a duplicate.
        dup = inbox.ack(notifications[0].id)
        self.assertTrue(dup.duplicate)

    def test_claims_journal_is_compacted_to_live_leases(self):
        inbox = NotificationInbox(
            self.tmpdir, compact_threshold=8, claim_lease_seconds=0.05
        )
        notifications = inbox.publish_many([{"i": i} for i in range(12)])
        # Claim every item, let every lease expire (workers died), then claim
        # them again: the claims journal would grow without compaction.
        for _ in notifications:
            self.assertIsNotNone(inbox.claim())
        time.sleep(0.06)
        for _ in notifications:
            self.assertIsNotNone(inbox.claim())
        self.assertGreater(_line_count(inbox.claims_path), len(notifications))

        removed = inbox.compact_claims()
        self.assertGreater(removed, 0)
        # Only the currently active leases remain, one line each.
        self.assertEqual(
            _line_count(inbox.claims_path),
            len(inbox.active_claims()),
        )
        self.assertEqual(len(inbox.active_claims()), len(notifications))

        # After expiry everything is reclaimable and no record was lost from
        # the pending view.
        time.sleep(0.06)
        reloaded = inbox.reload()
        self.assertEqual(
            [n.id for n in reloaded.pending()],
            [n.id for n in notifications],
        )

    def test_long_run_all_on_disk_files_stay_bounded(self):
        inbox = self._inbox(threshold=16)
        rounds = 10
        for r in range(rounds):
            batch = inbox.publish_many([{"r": r, "i": i} for i in range(16)])
            for notification in batch:
                inbox.ack(notification.id)
                # Simulate a claim/release cycle for every notification too.
                inbox.claim()
                inbox.release_claim(notification.id)
            inbox.maybe_compact(force=True)

        stats = inbox.stats()
        self.assertEqual(stats["pending"], 0)
        # Nothing outstanding: live operational files are essentially empty.
        self.assertEqual(_line_count(inbox.journal_path), 0)
        self.assertLessEqual(_line_count(inbox.acks_path), 16)
        self.assertLessEqual(_line_count(inbox.claims_path), 16)
        # While the full receipt history remains readable for reconciliation.
        self.assertEqual(len(inbox.receipts()), rounds * 16)

    def test_late_duplicate_ack_after_full_rotation_is_idempotent(self):
        inbox = self._inbox(threshold=4)
        notifications = inbox.publish_many([{"i": i} for i in range(8)])
        for notification in notifications[:4]:
            inbox.ack(notification.id, result="original")
        inbox.compact_journal()
        inbox.rotate_ack_log()
        # The first four ids have now left every hot-path file.
        self.assertEqual(
            _line_count(inbox.acks_path),
            0,
        )

        # A stale repeat for a compacted, already-done item is recognized as a
        # duplicate without reading the archive on the hot path and does not
        # affect any surviving notification.
        stale = inbox.ack(notifications[0].id, result="redo")
        self.assertTrue(stale.duplicate)
        self.assertTrue(stale.late)
        self.assertEqual(
            [n.id for n in inbox.pending()],
            [n.id for n in notifications[4:]],
        )
        # The original business receipt remains the readable-back truth.
        self.assertEqual(
            inbox.receipts()[notifications[0].id].result,
            "original",
        )

    def test_pending_scan_reads_only_window_sized_files(self):
        from unittest import mock

        big = NotificationInbox(tempfile.mkdtemp(), compact_threshold=8)
        notes = big.publish_many([{"i": i} for i in range(400)])
        for notification in notes[:-2]:
            big.ack(notification.id)
            big.maybe_compact(force=True)
        big.maybe_compact(force=True)

        archive_size = (
            os.path.getsize(big._archive_path)
            if os.path.exists(big._archive_path)
            else 0
        )
        self.assertGreater(archive_size, 0)
        opened = []
        real_open = open

        def tracking_open(path, *args, **kwargs):
            if isinstance(path, str):
                opened.append(os.path.basename(path))
            return real_open(path, *args, **kwargs)

        with mock.patch(
            "SpiffWorkflow.notification.inbox.open", tracking_open
        ):
            fresh = NotificationInbox(big.directory)
            pending = fresh.pending()
            fresh.close()

        # Only two outstanding items remain...
        self.assertEqual(len(pending), 2)
        # ...the large full-history archive and the historical id mark are
        # never touched by a pending scan...
        self.assertNotIn(NotificationInbox.RECEIPT_ARCHIVE, opened)
        self.assertNotIn(NotificationInbox.ACKED_MARK, opened)
        # ...and the delivery journal scanned is exactly the window (2 lines),
        # not the 400 notifications originally published.
        self.assertEqual(_line_count(big.journal_path), 2)

    def test_maybe_compact_runs_automatically(self):
        inbox = self._inbox(threshold=4)
        notifications = inbox.publish_many([{"i": i} for i in range(20)])
        did_work = False
        for notification in notifications[:12]:
            inbox.ack(notification.id)
            did_work = inbox.maybe_compact() or did_work
        self.assertTrue(did_work)
        self.assertGreater(inbox.stats()["high_water"], 0)
        # Order of the survivors is intact after automatic compaction.
        self.assertEqual(
            [n.id for n in inbox.pending()],
            [n.id for n in notifications[12:]],
        )

    # ----------------------------------------------------------- crash tails
    def test_torn_journal_tail_is_ignored(self):
        inbox = self._inbox()
        inbox.publish({"good": 1})
        with open(inbox.journal_path, "a", encoding="utf-8") as handle:
            handle.write('{"type": "put", "seq": 1, "id": "brok')
            handle.flush()
            os.fsync(handle.fileno())
        reloaded = inbox.reload()
        pending = reloaded.pending()
        self.assertEqual([n.id for n in pending], ["0"])
        # New publishes still get a fresh, non-colliding seq.
        fresh = reloaded.publish({"good": 2})
        self.assertEqual(fresh.seq, 1)

    # --------------------------------------------------------- cross process
    def test_concurrent_publishers_preserve_unique_ordered_seqs(self):
        inbox = self._inbox()
        inbox.close()
        workers = [
            multiprocessing.Process(
                target=_publish_worker, args=(self.tmpdir, 25, f"w{i}")
            )
            for i in range(4)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
            self.assertEqual(worker.exitcode, 0)

        reloaded = NotificationInbox(self.tmpdir)
        notifications = reloaded.all()
        self.assertEqual(len(notifications), 100)
        seqs = [n.seq for n in notifications]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(set(seqs)), 100)

    def test_concurrent_claimers_ack_each_item_once(self):
        result_dir = os.path.join(self.tmpdir, "worker-results")
        os.makedirs(result_dir)
        inbox = self._inbox()
        inbox.publish_many([{"i": i} for i in range(60)])
        inbox.close()

        workers = [
            multiprocessing.Process(
                target=_claim_ack_worker,
                args=(self.tmpdir, result_dir),
            )
            for _ in range(4)
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
            self.assertEqual(worker.exitcode, 0)

        claimed = []
        for name in os.listdir(result_dir):
            with open(os.path.join(result_dir, name)) as fh:
                claimed.extend(json.load(fh))
        self.assertEqual(sorted(claimed), sorted(set(claimed)))
        self.assertEqual(len(claimed), 60)

        reloaded = NotificationInbox(self.tmpdir)
        self.assertEqual(reloaded.pending(), [])
        self.assertEqual(len(reloaded.receipts()), 60)

    # -------------------------------------------------------- context manager
    def test_context_manager_holds_lock_for_claim_ack_sequence(self):
        inbox = self._inbox()
        inbox.publish({"i": 1})
        with inbox as locked:
            notification = locked.claim()
            receipt = locked.ack(notification.id, result="atomic")
            self.assertFalse(receipt.duplicate)
        self.assertFalse(inbox._locked)
        self.assertEqual(inbox.reload().pending(), [])


if __name__ == "__main__":
    unittest.main()
