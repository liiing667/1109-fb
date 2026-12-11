# This file is part of SpiffWorkflow.
#
# SpiffWorkflow is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 3.0 of the License, or (at your option) any later version.
#
# SpiffWorkflow is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA
# 02110-1301  USA

"""
A durable, file-backed notification inbox.

On-disk layout (all files live inside one directory)::

    inbox/
        lock          # advisory fcntl lock coordinating every process
        journal       # append-only lines: {"type": "put", ...}
        acks          # append-only lines: {"type": "ack", ...}
        high_water    # one integer: every seq below it is settled
        tmp.*         # files staged by atomic replace (never read)

Design properties
-----------------

Durable, readable-back delivery
    Every published notification is appended to ``journal`` and fsynced before
    ``publish`` returns.  A crash at any point either leaves the line fully on
    disk or leaves a ``tmp.*`` file that is ignored on the next open.

Durable acknowledgement receipts
    ``ack`` appends a receipt to ``acks`` (fsynced).  Acknowledging an
    already-acknowledged notification is idempotent and returns the existing
    receipt rather than raising; it never touches any other notification.

Late / stale acknowledgements
    Receipts live in a separate append-only file, so an ack for an old
    notification still succeeds after the notification itself has been
    compacted out of the live journal.  The receipt is recorded and, if the id
    is unknown, flagged as a late receipt.

Ordering
    Each notification gets a monotonically increasing ``seq``.  ``pending``
    always returns unacknowledged notifications in seq order, so the surviving
    notifications keep their original relative order regardless of how many
    newer notifications are published or how many older ones are acknowledged.

Bounded scan cost
    ``high_water`` records that every notification with ``seq < high_water``
    is already settled.  Scanning for pending work skips everything below the
    high-water line, and compaction removes those lines from the journal, so
    the cost of a scan does not keep growing as confirmed history accumulates.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional


class NotificationError(Exception):
    """Base class for inbox errors."""


class DuplicateNotificationError(NotificationError):
    """Raised when a notification id is published twice."""


@dataclass
class Notification:
    """A single durable notification.

    Attributes:
        seq: monotonically increasing position assigned at publish time.
        id: caller supplied identifier (defaults to the string form of seq).
        payload: arbitrary JSON-serialisable business data.
        created_at: epoch seconds recorded at publish time.
    """

    seq: int
    id: str
    payload: Any = None
    created_at: float = 0.0

    def to_entry(self) -> Dict[str, Any]:
        return {
            "type": "put",
            "seq": self.seq,
            "id": self.id,
            "payload": self.payload,
            "created_at": self.created_at,
        }

    @classmethod
    def from_entry(cls, entry: Dict[str, Any]) -> "Notification":
        return cls(
            seq=int(entry["seq"]),
            id=str(entry["id"]),
            payload=entry.get("payload"),
            created_at=float(entry.get("created_at", 0.0)),
        )


@dataclass
class Receipt:
    """The durable acknowledgement result for a notification."""

    id: str
    seq: Optional[int]
    result: Any
    acknowledged_at: float
    duplicate: bool = False
    late: bool = False
    entry: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.entry)


def _fsync_dir(path: str) -> None:
    """Fsync a directory so that renames/unlinks inside it are durable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: str, data: str) -> None:
    """Write ``data`` to ``path`` atomically and durably."""
    directory = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="tmp.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(directory)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _append_fsynced(path: str, line: str) -> None:
    """Append one line to a journal file and fsync it before returning."""
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _read_lines(path: str) -> Iterator[Dict[str, Any]]:
    """Yield JSON entries from an append-only file.

    A torn final line (process killed mid-write) is skipped rather than
    corrupting the whole journal.
    """
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw:
                continue
            try:
                yield json.loads(raw)
            except json.JSONDecodeError:
                # Partial write from a crashed process: ignore the tail.
                continue


def _line_count_file(path: str) -> int:
    if not os.path.exists(path):
        return 0
    with open(path, "r", encoding="utf-8") as handle:
        return sum(1 for line in handle if line.strip())


class NotificationInbox:
    """A durable inbox of notifications shared between independent processes.

    Each operation takes an exclusive ``fcntl`` lock for its duration, so
    several processes may open the same directory concurrently.  Instances can
    also be used as context managers to hold the lock across a whole block
    (for example a claim/ack sequence).

    Args:
        directory: the directory holding the inbox; created if missing.
        compact_threshold: number of settled entries tolerated at the front of
            the journal before :meth:`maybe_compact` rewrites it.
    """

    JOURNAL = "journal"
    ACKS = "acks"
    CLAIMS = "claims"
    LOCK = "lock"
    HIGH_WATER = "high_water"
    ACK_INDEX = "ack_index"
    RECEIPT_ARCHIVE = "receipts_archive"
    ACKED_MARK = "acked_ids"

    def __init__(
        self,
        directory: str,
        compact_threshold: int = 128,
        claim_lease_seconds: float = 300.0,
    ) -> None:
        self.directory = os.path.abspath(directory)
        self.compact_threshold = max(1, int(compact_threshold))
        self.claim_lease_seconds = float(claim_lease_seconds)
        os.makedirs(self.directory, exist_ok=True)
        self._lock_path = os.path.join(self.directory, self.LOCK)
        # Open the lock file up front; the fd is reused for every operation.
        self._lock_fd = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        self._locked = False

    # ------------------------------------------------------------------ paths
    @property
    def journal_path(self) -> str:
        return os.path.join(self.directory, self.JOURNAL)

    @property
    def acks_path(self) -> str:
        return os.path.join(self.directory, self.ACKS)

    @property
    def claims_path(self) -> str:
        return os.path.join(self.directory, self.CLAIMS)

    @property
    def _ack_index_path(self) -> str:
        return os.path.join(self.directory, self.ACK_INDEX)

    @property
    def _archive_path(self) -> str:
        return os.path.join(self.directory, self.RECEIPT_ARCHIVE)

    @property
    def _acked_mark_path(self) -> str:
        return os.path.join(self.directory, self.ACKED_MARK)

    @property
    def _high_water_path(self) -> str:
        return os.path.join(self.directory, self.HIGH_WATER)

    # ------------------------------------------------------------- lifecycle
    def __enter__(self) -> "NotificationInbox":
        self.lock()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.unlock()

    def lock(self) -> None:
        """Take the cross-process exclusive lock (blocking)."""
        if not self._locked:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            self._locked = True

    def unlock(self) -> None:
        """Release the cross-process exclusive lock."""
        if self._locked:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            self._locked = False

    def close(self) -> None:
        """Release the lock file descriptor."""
        if getattr(self, "_lock_fd", -1) >= 0:
            try:
                if self._locked:
                    fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                self._locked = False
                os.close(self._lock_fd)
                self._lock_fd = -1

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # ------------------------------------------------------------ low level
    def _read_int(self, path: str, default: int) -> int:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                return int(handle.read().strip())
        except (OSError, ValueError):
            return default

    def _write_int(self, path: str, value: int) -> None:
        _atomic_write(path, str(value))

    def _load_journal(self) -> List[Notification]:
        notifications = []
        for entry in _read_lines(self.journal_path):
            if entry.get("type") == "put":
                notifications.append(Notification.from_entry(entry))
        notifications.sort(key=lambda item: item.seq)
        return notifications

    @staticmethod
    def _receipt_from_entry(entry: Dict[str, Any]) -> Receipt:
        nid = str(entry["id"])
        return Receipt(
            id=nid,
            seq=entry.get("seq"),
            result=entry.get("result"),
            acknowledged_at=float(entry.get("acknowledged_at", 0.0)),
            duplicate=bool(entry.get("duplicate", False)),
            late=bool(entry.get("late", False)),
            entry=entry,
        )

    def _load_acks(self) -> Dict[str, Receipt]:
        """Load receipts relevant to the live journal window.

        This merges the compacted ``ack_index`` snapshot (one entry per acked
        id still inside the window) with the small incremental ``acks`` log
        written since the last rotation.  Both files are bounded by the size of
        the live window, so this -- and therefore :meth:`pending` -- never
        re-reads the whole confirmed history.
        """
        receipts: Dict[str, Receipt] = {}
        for path in (self._ack_index_path, self.acks_path):
            for entry in _read_lines(path):
                if entry.get("type") == "ack":
                    nid = str(entry["id"])
                    if nid not in receipts:
                        receipts[nid] = self._receipt_from_entry(entry)
        return receipts

    def _load_all_receipts(self) -> Dict[str, Receipt]:
        """Load every receipt ever produced, including archived history.

        Used for explicit read-back/reconciliation only; never called by the
        pending scan, so historical volume cannot slow down normal scanning.
        """
        receipts: Dict[str, Receipt] = {}
        for path in (
            self._archive_path,
            self._ack_index_path,
            self.acks_path,
        ):
            for entry in _read_lines(path):
                if entry.get("type") == "ack":
                    nid = str(entry["id"])
                    # The first (original) receipt is the source of truth;
                    # later duplicate/late records must never overwrite it.
                    if nid not in receipts:
                        receipts[nid] = self._receipt_from_entry(entry)
        return receipts

    def _load_acked_ids(self) -> set:
        """Return the compacted set of ids that were acked historically.

        The mark is a single JSON array rewritten atomically during rotation,
        so it is bounded by the number of distinct confirmed ids ever seen, but
        reading it is a single deserialization rather than a journal scan.  It
        lets a late duplicate ack be recognized without touching the (large)
        receipt archive on the hot path.
        """
        try:
            with open(self._acked_mark_path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            return {str(item) for item in data}
        except (OSError, ValueError):
            return set()

    def _add_acked_ids(self, ids) -> None:
        if not ids:
            return
        current = self._load_acked_ids()
        current.update(str(nid) for nid in ids)
        _atomic_write(
            self._acked_mark_path,
            json.dumps(sorted(current), ensure_ascii=False),
        )

    def _rewrite_ack_index(self, live_ids) -> None:
        """Rewrite the window snapshot to only ids still in the live journal.

        This keeps ``ack_index`` strictly bounded by the outstanding window,
        which is what makes the hot-path scan independent of confirmed history.
        Ids leaving the window are first remembered in the compacted
        ``acked_ids`` mark (and archived) so late duplicate acks are still
        recognized without scanning history.
        """
        acks = self._load_acks()
        leaving = [nid for nid in acks if nid not in live_ids]
        self._add_acked_ids(leaving)
        index_lines = [
            json.dumps(receipt.entry, ensure_ascii=False) + "\n"
            for nid, receipt in acks.items()
            if nid in live_ids
        ]
        _atomic_write(self._ack_index_path, "".join(index_lines))

    def _next_seq(self, notifications: List[Notification]) -> int:
        # High-water mark, the live journal and late-ack receipts together
        # bound the seq space; compaction never allows a seq to be reused.
        highest = self._read_int(self._high_water_path, 0) - 1
        if notifications:
            highest = max(highest, notifications[-1].seq)
        for receipt in self._load_acks().values():
            if isinstance(receipt.seq, int):
                highest = max(highest, receipt.seq)
        return highest + 1

    def _load_claims(self) -> Dict[str, Dict[str, Any]]:
        """Load the latest claim record per id, dropping expired leases.

        A claim is a durable *lease* rather than a permanent state change:
        while its lease is unexpired no other process may pick the same
        notification up; once it expires (the owner crashed without an ack)
        the notification becomes claimable again.  The latest record for an id
        wins, which makes lease renewal simply another append.
        """
        now = time.time()
        active: Dict[str, Dict[str, Any]] = {}
        for entry in _read_lines(self.claims_path):
            nid = str(entry["id"])
            if entry.get("type") == "release":
                active.pop(nid, None)
                continue
            if entry.get("type") != "claim":
                continue
            if now - float(entry.get("claimed_at", 0.0)) <= float(
                entry.get("lease_seconds", self.claim_lease_seconds)
            ):
                active[nid] = entry
            else:
                active.pop(nid, None)
        return active

    # --------------------------------------------------------------- publish
    def publish(
        self,
        payload: Any = None,
        id: Optional[str] = None,
    ) -> Notification:
        """Durably publish a notification.

        Args:
            payload: any JSON-serialisable business data.
            id: optional stable id; defaults to the assigned seq as a string.
                Must be unique among known (non-compacted) notifications.

        Returns:
            the stored :class:`Notification`.

        Raises:
            DuplicateNotificationError: if ``id`` is already in use.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            notifications = self._load_journal()
            known_ids = {item.id for item in notifications}
            seq = self._next_seq(notifications)
            nid = str(id) if id is not None else str(seq)
            if nid in known_ids:
                raise DuplicateNotificationError(
                    f"notification id {nid!r} is already published"
                )
            notification = Notification(
                seq=seq,
                id=nid,
                payload=payload,
                created_at=time.time(),
            )
            _append_fsynced(
                self.journal_path,
                json.dumps(notification.to_entry(), ensure_ascii=False) + "\n",
            )
            return notification
        finally:
            if locked_here:
                self.unlock()

    def publish_many(self, items: List[Any]) -> List[Notification]:
        """Publish several notifications while preserving list order.

        Each item is either a raw payload, a ``(payload, id)`` pair, or a
        dict containing ``payload`` and optionally ``id``.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            published = []
            for item in items:
                nid = None
                payload = item
                if isinstance(item, dict) and "payload" in item:
                    payload = item["payload"]
                    nid = item.get("id")
                elif isinstance(item, tuple):
                    payload, nid = item
                published.append(self.publish(payload, nid))
            return published
        finally:
            if locked_here:
                self.unlock()

    # ----------------------------------------------------------------- scan
    def pending(self, include_acked: bool = False) -> List[Notification]:
        """Return notifications that have not been acknowledged yet.

        The result is ordered by seq (the original delivery order), so
        acknowledging some items never reorders the survivors.  Entries below
        the high-water mark are settled history and skipped without further
        processing, keeping the scan independent of total historical volume.

        Args:
            include_acked: when True return every known notification instead
                of only the pending ones (still in seq order).
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            high_water = self._read_int(self._high_water_path, 0)
            acks = self._load_acks()
            result = []
            for notification in self._load_journal():
                if notification.seq < high_water:
                    continue
                if include_acked or notification.id not in acks:
                    result.append(notification)
            return result
        finally:
            if locked_here:
                self.unlock()

    def all(self) -> List[Notification]:
        """Return all known (non-compacted) notifications in seq order."""
        return self.pending(include_acked=True)

    def get(self, id: str) -> Optional[Notification]:
        """Look up a known notification by id, or ``None`` if compacted."""
        nid = str(id)
        for notification in self.all():
            if notification.id == nid:
                return notification
        return None

    # ----------------------------------------------------------------- claim
    def claim(self, owner: Optional[str] = None) -> Optional[Notification]:
        """Atomically claim the oldest available pending notification.

        The claim is a durable *lease* written (and fsynced) to the ``claims``
        journal before the notification is handed out, so two processes can
        never pick up the same item concurrently.  If the owning process exits
        before calling :meth:`ack`, nothing releases the lease explicitly; it
        simply expires after ``claim_lease_seconds`` and the notification can
        then be claimed again -- the item is never lost on reload.

        Args:
            owner: optional identifier of the claiming process; defaults to
                the current pid.

        Returns:
            the claimed :class:`Notification`, or ``None`` if every pending
            notification is currently leased (or none exist).
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            acks = self._load_acks()
            active_claims = self._load_claims()
            high_water = self._read_int(self._high_water_path, 0)
            for notification in self._load_journal():
                if notification.seq < high_water:
                    continue
                if notification.id in acks:
                    continue
                if notification.id in active_claims:
                    # Still leased to a live process; keep the relative order
                    # but do not hand the same item out twice.
                    continue
                entry = {
                    "type": "claim",
                    "id": notification.id,
                    "seq": notification.seq,
                    "owner": str(owner if owner is not None else os.getpid()),
                    "claimed_at": time.time(),
                    "lease_seconds": self.claim_lease_seconds,
                }
                _append_fsynced(
                    self.claims_path,
                    json.dumps(entry, ensure_ascii=False) + "\n",
                )
                return notification
            return None
        finally:
            if locked_here:
                self.unlock()

    def renew_claim(self, id: str, owner: Optional[str] = None) -> bool:
        """Extend the lease on a claimed notification.

        Returns ``True`` if a fresh lease was written.
        """
        nid = str(id)
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            notification = self.get(nid)
            if notification is None or nid in self._load_acks():
                return False
            entry = {
                "type": "claim",
                "id": nid,
                "seq": notification.seq,
                "owner": str(owner if owner is not None else os.getpid()),
                "claimed_at": time.time(),
                "lease_seconds": self.claim_lease_seconds,
            }
            _append_fsynced(
                self.claims_path,
                json.dumps(entry, ensure_ascii=False) + "\n",
            )
            return True
        finally:
            if locked_here:
                self.unlock()

    def release_claim(self, id: str) -> None:
        """Give up a lease early so another process can claim the item."""
        nid = str(id)
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            entry = {
                "type": "release",
                "id": nid,
                "released_at": time.time(),
            }
            _append_fsynced(
                self.claims_path,
                json.dumps(entry, ensure_ascii=False) + "\n",
            )
        finally:
            if locked_here:
                self.unlock()

    def active_claims(self) -> Dict[str, Dict[str, Any]]:
        """Return the currently unexpired claims, keyed by notification id."""
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            return self._load_claims()
        finally:
            if locked_here:
                self.unlock()

    # ------------------------------------------------------------------- ack
    def ack(self, id: str, result: Any = None) -> Receipt:
        """Acknowledge a notification and persist its business receipt.

        Semantics:

        * the receipt is fsynced to the ack journal before returning, so a
          fresh process can read it back and will never redeliver the item;
        * acknowledging the same id again is idempotent: the original receipt
          is returned with ``duplicate=True`` and no other item is affected;
        * an ack whose id is no longer in the live journal (compacted away, or
          arriving after a reload) is still recorded durably and flagged
          ``late=True`` instead of being lost.
        """
        nid = str(id)
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            # Only the window-bounded snapshot + incremental log are read here
            # (the same bounded set used by pending()), so acknowledgement
            # cost stays independent of the total confirmed history.  The full
            # archive is consulted solely by explicit read-back/reconciliation.
            acks = self._load_acks()
            in_live_window = self.get(nid) is not None
            historically_acked = nid in self._load_acked_ids()
            if nid in acks:
                existing = acks[nid]
                # Record the repeated acknowledgement as well, but never
                # overwrite the original receipt.
                repeat = dict(existing.entry)
                repeat["duplicate"] = True
                repeat["repeated_at"] = time.time()
                _append_fsynced(
                    self.acks_path,
                    json.dumps(repeat, ensure_ascii=False) + "\n",
                )
                return Receipt(
                    id=existing.id,
                    seq=existing.seq,
                    result=existing.result,
                    acknowledged_at=existing.acknowledged_at,
                    duplicate=True,
                    # A repeated ack for an id that has left the live window
                    # is both a duplicate and a late/stale acknowledgement.
                    late=existing.late or not in_live_window,
                    entry=existing.entry,
                )
            if historically_acked:
                # A repeat acknowledgement for a notification already compacted
                # out of the live window: record the duplicate but keep the
                # original result; no live notification is touched.
                repeat = {
                    "type": "ack",
                    "id": nid,
                    "seq": None,
                    "result": None,
                    "acknowledged_at": time.time(),
                    "duplicate": True,
                    "late": True,
                }
                _append_fsynced(
                    self.acks_path,
                    json.dumps(repeat, ensure_ascii=False) + "\n",
                )
                with open(self._archive_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(repeat, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                return Receipt(
                    id=nid,
                    seq=None,
                    result=None,
                    acknowledged_at=repeat["acknowledged_at"],
                    duplicate=True,
                    late=True,
                    entry=repeat,
                )

            # No receipt in the live window: either a brand new ack for a live
            # notification, or a late/stale ack whose delivery has already
            # been compacted away (or which simply never existed here).
            notification = self.get(nid)
            is_late = notification is None
            entry = {
                "type": "ack",
                "id": nid,
                "seq": notification.seq if notification is not None else None,
                "result": result,
                "acknowledged_at": time.time(),
                "duplicate": False,
                "late": is_late,
            }
            _append_fsynced(
                self.acks_path,
                json.dumps(entry, ensure_ascii=False) + "\n",
            )
            if not in_live_window and is_late:
                # Mirror the stale receipt into the archive so explicit
                # read-back (receipts()) can reconcile it later without the
                # bounded incremental log having to retain it forever.
                with open(self._archive_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                self._add_acked_ids([nid])
            return Receipt(
                id=nid,
                seq=entry["seq"],
                result=result,
                acknowledged_at=entry["acknowledged_at"],
                duplicate=False,
                late=entry["late"],
                entry=entry,
            )
        finally:
            if locked_here:
                self.unlock()

    def receipts(self) -> Dict[str, Receipt]:
        """Return every durable acknowledgement receipt, keyed by id.

        Includes archived history, so it reads back receipts for notifications
        that have been compacted out of the live journal as well.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            return self._load_all_receipts()
        finally:
            if locked_here:
                self.unlock()

    def is_acked(self, id: str) -> bool:
        """Return whether a durable receipt exists for the id."""
        return str(id) in self.receipts()

    # ------------------------------------------------------------ compaction
    def compact_journal(self) -> int:
        """Drop settled prefix entries from the delivery journal.

        The high-water mark is advanced to cover the longest *acknowledged*
        prefix, and every notification below it is removed from the journal.
        Returns the number of journal entries removed.

        The operation is crash safe: the journal is replaced via an atomic
        rename (fsynced), and the high-water mark is only advanced afterwards.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            notifications = self._load_journal()
            acks = self._load_acks()
            high_water = self._read_int(self._high_water_path, 0)

            # The journal is seq-sorted and (post high-water) gap-free, so the
            # settled region is simply the acknowledged prefix.
            settled = 0
            for notification in notifications:
                if notification.id in acks:
                    settled += 1
                else:
                    break

            kept = notifications[settled:]
            new_water = kept[0].seq if kept else high_water + settled
            removed = len(notifications) - len(kept)
            if removed:
                data = "".join(
                    json.dumps(n.to_entry(), ensure_ascii=False) + "\n"
                    for n in kept
                )
                _atomic_write(self.journal_path, data)
                # Shrink the ack snapshot down to the surviving window so the
                # hot-path files never grow with the confirmed history.
                self._rewrite_ack_index({n.id for n in kept})
                # Claims for notifications that have left the live window can
                # no longer be relevant; trim them out of the claims journal.
                self.compact_claims()
            if new_water > high_water:
                self._write_int(self._high_water_path, new_water)
            return removed
        finally:
            if locked_here:
                self.unlock()

    def rotate_ack_log(self) -> int:
        """Bound the incremental ack log and archive full receipt history.

        All current receipts are appended to ``receipts_archive`` (the
        complete, readable-back business receipt history) and the ack state for
        ids still inside the live journal window is snapshotted into
        ``ack_index``; the incremental ``acks`` log is then truncated.  Returns
        the number of ack lines archived.

        Ordering guarantees that a crash at any step loses nothing: archive is
        written first, then the index snapshot, and only then is the log
        truncated.  On the next open the merge in :meth:`_load_acks` simply
        sees the same ids twice and dedupes them.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            current = self._load_acks()
            if not current:
                return 0

            live_ids = {n.id for n in self._load_journal()}

            # 1) Full history archive (append-only, never read by pending()).
            archive_lines = [
                json.dumps(receipt.entry, ensure_ascii=False) + "\n"
                for receipt in current.values()
            ]
            with open(self._archive_path, "a", encoding="utf-8") as handle:
                handle.writelines(archive_lines)
                handle.flush()
                os.fsync(handle.fileno())

            # 2) Snapshot of ack state for ids still in the live window.
            self._rewrite_ack_index(live_ids)
            # Every confirmed id is remembered so a late duplicate ack after it
            # leaves the window is detected without reading the full archive.
            self._add_acked_ids(current.keys())

            # 3) Truncate the incremental log only after the two copies exist.
            _atomic_write(self.acks_path, "")
            self.compact_claims()
            return len(archive_lines)
        finally:
            if locked_here:
                self.unlock()

    def compact_claims(self) -> int:
        """Rewrite the claims journal keeping only live leases.

        Expired leases and released claims represent workers that went away;
        their history is irrelevant to future scans and is dropped so the
        claims file stays proportional to the number of items actually in
        flight rather than the total number of claims ever made.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            if not os.path.exists(self.claims_path):
                return 0
            original = _line_count_file(self.claims_path)
            active = self._load_claims()
            data = "".join(
                json.dumps(entry, ensure_ascii=False) + "\n"
                for entry in active.values()
            )
            _atomic_write(self.claims_path, data)
            return original - len(active)
        finally:
            if locked_here:
                self.unlock()

    def maybe_compact(self, force: bool = False) -> bool:
        """Run compaction once the settled prefix exceeds the threshold.

        Both the delivery journal and the ack log are kept proportional to the
        number of *outstanding* notifications rather than the total number ever
        published, which is what keeps long-running scans cheap.  Returns
        ``True`` if any compaction work was performed.

        Args:
            force: when True, compact any settled prefix regardless of size,
                leaving the journal holding only outstanding notifications.
        """
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            def settled_count():
                notifications = self._load_journal()
                acks = self._load_acks()
                count = 0
                for notification in notifications:
                    if notification.id in acks:
                        count += 1
                    else:
                        break
                return count

            settled_prefix = settled_count()
            did_work = False
            # Compact as soon as a settled prefix of threshold size exists,
            # independent of how much outstanding work remains behind it.
            while settled_prefix and (
                force or settled_prefix >= self.compact_threshold
            ):
                if self.compact_journal() > 0:
                    did_work = True
                settled_prefix = settled_count()
            # The incremental log grows with every (including duplicate) ack;
            # rotate it once it covers the whole live ack set.
            if os.path.exists(self.acks_path):
                with open(self.acks_path, "r", encoding="utf-8") as handle:
                    ack_lines = sum(1 for line in handle if line.strip())
                if ack_lines >= self.compact_threshold:
                    if self.rotate_ack_log() > 0:
                        did_work = True
            return did_work
        finally:
            if locked_here:
                self.unlock()

    # --------------------------------------------------------------- reload
    def reload(self) -> "NotificationInbox":
        """Return a fresh inbox over the same directory.

        Simulates a process restart: all state is read back from disk, so a
        notification picked up by a process that exited before acknowledging
        is visible again and can be claimed, while acknowledged ones stay
        hidden behind their durable receipts.
        """
        self.close()
        return NotificationInbox(
            self.directory,
            compact_threshold=self.compact_threshold,
            claim_lease_seconds=self.claim_lease_seconds,
        )

    def stats(self) -> Dict[str, Any]:
        """Return a small snapshot useful for tests and operational checks."""
        locked_here = not self._locked
        if locked_here:
            self.lock()
        try:
            notifications = self._load_journal()
            acks = self._load_acks()
            pending = [n for n in notifications if n.id not in acks]
            return {
                "directory": self.directory,
                "high_water": self._read_int(self._high_water_path, 0),
                "known_notifications": len(notifications),
                "acked_in_window": len(acks),
                "pending": len(pending),
                "journal_bytes": os.path.getsize(self.journal_path)
                if os.path.exists(self.journal_path)
                else 0,
                "ack_log_bytes": os.path.getsize(self.acks_path)
                if os.path.exists(self.acks_path)
                else 0,
            }
        finally:
            if locked_here:
                self.unlock()
