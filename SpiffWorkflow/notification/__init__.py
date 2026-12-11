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
Durable, cross-process notification inbox with readable-back delivery and
acknowledgement receipts.

The :class:`NotificationInbox` models the "approval todo" use case where a
notification may be *picked up* (claimed) by an external business process that
then exits before it has written any result.  Both delivery (the notification
itself) and acknowledgement (the business receipt produced once the work is
done) are persisted to disk and can be read back by a fresh process, so:

* a notification whose handler crashed is still visible after reloading and can
  be claimed again;
* a notification that was actually handled has a durable receipt and is no
  longer offered as pending;
* an acknowledgement that arrives *late* (after a reload, or even for a
  notification that has since been compacted out of the live journal) is still
  accepted idempotently and never disturbs the other notifications;
* notifications that remain unacknowledged keep their original relative order,
  even when newer notifications are appended in the same batch.

Only the Python standard library is used.  All multi-process coordination is
done with an ``fcntl`` advisory lock and fsync-backed atomic file operations.
"""

from .inbox import (
    Notification,
    NotificationInbox,
    NotificationError,
    DuplicateNotificationError,
)

__all__ = [
    "Notification",
    "NotificationInbox",
    "NotificationError",
    "DuplicateNotificationError",
]
