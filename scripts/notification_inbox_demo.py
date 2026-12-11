#!/usr/bin/env python3
"""End-to-end demonstration of the durable notification inbox.

Simulates, against real files on disk, the operational story from the
requirement:

1. a batch of approval todos is delivered durably;
2. another process confirms part of the batch and one worker dies after
   claiming (picking up) an item but before writing its receipt;
3. a fresh process reloads the inbox and still sees the unconfirmed items in
   their original relative order;
4. a late/stale acknowledgement for an already-handled item arrives and is
   reconciled without disturbing the other items;
5. a new batch of notifications is appended behind the survivors;
6. after a long run with a large confirmed history, scanning for pending work
   stays cheap because hot-path files are compacted to the outstanding window.
"""

import os
import tempfile
import time

from SpiffWorkflow.notification import NotificationInbox


def main() -> None:
    directory = tempfile.mkdtemp(prefix="approval-inbox-")
    print(f"inbox directory: {directory}")

    # 1) Durable delivery of the first batch of approval todos.
    inbox = NotificationInbox(directory, compact_threshold=8)
    first_batch = inbox.publish_many(
        [{"approval": f"PO-{i}"} for i in range(10)]
    )
    print("delivered:", [n.id for n in first_batch])

    # 2) A worker confirms part of the batch; another claims an item and dies.
    for notification in first_batch[:4]:
        inbox.ack(notification.id, result={"receipt": f"R-{notification.id}"})
    claimed = inbox.claim(owner="worker-A")
    print(f"worker-A claimed {claimed.id} but exits before acknowledging")

    # 3) A fresh process reloads: unconfirmed items survive, order preserved.
    reloaded = inbox.reload()
    survivors = [n.id for n in reloaded.pending()]
    print("after reload, pending:", survivors)
    assert survivors == [n.id for n in first_batch[4:]]

    # The lease eventually expires (worker-A is gone); the item is re-claimable.
    reloaded.release_claim(claimed.id)
    reclaimed = reloaded.claim(owner="worker-B")
    reloaded.ack(reclaimed.id, result={"receipt": f"R-{reclaimed.id}"})
    print(f"worker-B completed the orphaned item {reclaimed.id}")

    # 4) A late stale acknowledgement for an already confirmed, compacted item.
    reloaded.maybe_compact(force=True)
    stale_id = first_batch[0].id
    stale = reloaded.ack(stale_id, result={"receipt": "late-redo"})
    print(f"late ack for {stale_id}: duplicate={stale.duplicate} late={stale.late}")
    original = reloaded.receipts()[stale_id]
    print(f"  original receipt still authoritative: {original.result}")

    # 5) A new batch joins behind the surviving notifications.
    new_batch = reloaded.publish_many(
        [{"approval": f"PO-NEW-{i}"} for i in range(3)]
    )
    ordered = [n.id for n in reloaded.pending()]
    print("pending after new batch:", ordered)
    assert ordered[-3:] == [n.id for n in new_batch]

    # 6) Long run: build a large confirmed history, keep only 5 outstanding.
    big = reloaded
    start = time.perf_counter()
    # First finish everything currently outstanding from the early batches so
    # that only an explicit, fixed set of five items stays permanently open.
    for notification in list(big.pending()):
        big.ack(notification.id, result="caught-up-receipt")
    for round_index in range(40):
        notes = big.publish_many([{"round": round_index, "i": i} for i in range(20)])
        for notification in notes:
            big.ack(notification.id, result="archived-receipt")
        big.maybe_compact(force=True)
    # Five items published last stay permanently outstanding, forming a small,
    # fixed live window behind 800 compacted-away confirmed notifications.
    permanently_open = big.publish_many(
        [{"approval": f"OPEN-{i}"} for i in range(5)]
    )
    big.rotate_ack_log()

    pending = big.pending()
    elapsed = (time.perf_counter() - start) * 1000
    stats = big.stats()
    print(
        "after 800 more confirmed notifications: "
        f"pending={len(pending)} high_water={stats['high_water']} "
        f"journal_bytes={stats['journal_bytes']} "
        f"ack_log_bytes={stats['ack_log_bytes']} "
        f"setup+compaction took {elapsed:.1f}ms"
    )
    assert [n.id for n in pending] == [n.id for n in permanently_open]
    assert stats["journal_bytes"] < 2000
    assert stats["ack_log_bytes"] == 0

    scans = 500
    start = time.perf_counter()
    for _ in range(scans):
        big.pending()
    per_scan_ms = (time.perf_counter() - start) * 1000 / scans
    print(f"average pending() scan: {per_scan_ms:.4f}ms (independent of history)")

    # Full confirmed history is still readable back for reconciliation.
    total_receipts = len(big.receipts())
    print(f"total readable-back receipts: {total_receipts}")
    assert total_receipts >= 800

    print("files left on disk:")
    for name in sorted(os.listdir(directory)):
        size = os.path.getsize(os.path.join(directory, name))
        print(f"  {name:18s} {size:8d} bytes")


if __name__ == "__main__":
    main()
