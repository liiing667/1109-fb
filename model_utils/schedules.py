"""Concurrency-safe schedules for versioned, half-open time intervals.

The helpers in this module are intentionally generic: a publication model only
needs a course foreign key, ``start``/``end`` datetimes, a status field and an
optimistic revision field.  The course row is locked for the duration of a
schedule edit, so edits to one course never take locks or scan rows belonging
to another course.

Intervals use the half-open convention ``[start, end)``.  When two versions are
handed over at the same instant, the previous interval excludes that instant
and the next interval includes it, so reconciliation sees exactly one effective
publication.  ``end=None`` represents an open-ended final version.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from django.db import IntegrityError, OperationalError, models, transaction
from django.db.models import Q
from django.utils import timezone


class ScheduleError(Exception):
    """Base class for schedule validation and persistence failures."""


class ScheduleConflict(ScheduleError):
    """A proposed schedule conflicts with the current committed schedule."""


class CourseScheduleNotFound(ScheduleConflict):
    """The course owning the schedule does not exist."""


class OverlappingPublications(ScheduleConflict):
    """Two effective publication intervals overlap."""


class DiscontinuousSchedule(ScheduleConflict):
    """Adjacent effective versions leave an uncovered interval."""


class InvalidScheduleInterval(ScheduleConflict):
    """An interval has invalid endpoints or a zero-length handover span."""


class StaleHandoverRevision(ScheduleConflict):
    """The caller edited an older revision of a handover record."""


class HandoverOrderConflict(ScheduleConflict):
    """Moving a handover would change the ordering of version numbers."""


@dataclass(frozen=True)
class HandoverUpdate:
    """One requested handover change.

    ``expected_revision`` is the revision observed by the caller.  When supplied,
    it is checked after the course lock is acquired and before any row is
    changed.
    """

    publication_id: int
    start: datetime
    expected_revision: int | None = None
    end: datetime | None = None


@dataclass
class RescheduleResult:
    """The committed rows and the primary keys changed by a reschedule."""

    rows: list[models.Model]
    changed_ids: list[Any]
    saved: list[models.Model]


def as_aware_datetime(value: datetime) -> datetime:
    """Interpret naive datetimes in Django's current timezone."""
    if timezone.is_naive(value):
        return timezone.make_aware(value, timezone.get_current_timezone())
    return value


class PublicationSchedule:
    """Read and atomically edit the publication chain for one course."""

    def __init__(
        self,
        publication_model: type[models.Model],
        course_id: Any,
        *,
        course_field: str = "course",
        start_field: str = "start",
        end_field: str = "end",
        status_field: str = "status",
        effective_status: str = "effective",
        revision_field: str = "revision",
        version_field: str = "version",
    ) -> None:
        self.model = publication_model
        self.course_id = course_id
        self.course_field = course_field
        self.start_field = start_field
        self.end_field = end_field
        self.status_field = status_field
        self.effective_status = effective_status
        self.revision_field = revision_field
        self.version_field = version_field
        remote_field = publication_model._meta.get_field(course_field).remote_field
        if remote_field is None:
            raise ValueError(
                f"Field {course_field!r} on {publication_model.__name__} is not "
                "a relational course field"
            )
        self.course_model: type[models.Model] = remote_field.model

    def _manager(self) -> models.Manager[Any]:
        return self.model._default_manager

    def effective_queryset(self, at: datetime | None = None) -> models.QuerySet[Any]:
        """Return effective rows, optionally active at ``at``.

        The time predicate is half-open: ``start <= at < end``.  A null end
        means the interval remains open into the future.
        """
        queryset = self._manager().filter(
            **{
                self.course_field: self.course_id,
                self.status_field: self.effective_status,
            }
        )
        if at is not None:
            at = as_aware_datetime(at)
            active_start = Q(**{f"{self.start_field}__lte": at})
            open_end = Q(**{f"{self.end_field}__isnull": True})
            before_end = Q(**{f"{self.end_field}__gt": at})
            queryset = queryset.filter(active_start & (open_end | before_end))
        return queryset

    def effective_at(self, at: datetime) -> models.Model | None:
        """Return the unique effective publication at ``at``.

        Raises :class:`OverlappingPublications` if persisted data violates the
        one-publication invariant.  A valid continuous chain never does.
        """
        rows = list(
            self.effective_queryset(at).order_by(self.start_field, "pk")
        )
        if len(rows) > 1:
            versions = [getattr(row, self.version_field, row.pk) for row in rows]
            raise OverlappingPublications(
                f"Course {self.course_id} has {len(rows)} effective publications "
                f"at {at.isoformat()}: versions {versions}"
            )
        return rows[0] if rows else None

    def effective_rows(self, *, for_update: bool = False) -> list[models.Model]:
        queryset = self.effective_queryset().order_by(self.start_field, "pk")
        if for_update:
            queryset = queryset.select_for_update()
        return list(queryset)

    def lock_course(self) -> models.Model:
        """Lock only the course row owned by this schedule."""
        try:
            return (
                self.course_model._default_manager
                .select_for_update()
                .get(pk=self.course_id)
            )
        except self.course_model.DoesNotExist as exc:
            raise CourseScheduleNotFound(
                f"Course {self.course_id} does not exist"
            ) from exc

    def validate_chain(
        self,
        rows: list[models.Model],
        *,
        require_contiguous: bool = True,
    ) -> list[models.Model]:
        """Validate interval endpoints and adjacency for effective rows."""
        ordered = sorted(
            rows,
            key=lambda row: (getattr(row, self.start_field), row.pk),
        )

        for row in ordered:
            start = getattr(row, self.start_field)
            end = getattr(row, self.end_field)
            if not isinstance(start, datetime):
                raise InvalidScheduleInterval(
                    f"Publication {row.pk} has an invalid start: {start!r}"
                )
            if end is not None and end <= start:
                raise InvalidScheduleInterval(
                    f"Publication {row.pk} has non-positive interval "
                    f"[{start.isoformat()}, {end.isoformat()})"
                )

        for previous, current in zip(ordered, ordered[1:]):
            previous_end = getattr(previous, self.end_field)
            current_start = getattr(current, self.start_field)
            if previous_end is None:
                raise OverlappingPublications(
                    f"Open-ended publication {previous.pk} precedes "
                    f"publication {current.pk}; close it at the next handover"
                )
            if previous_end > current_start:
                raise OverlappingPublications(
                    f"Publications {previous.pk} and {current.pk} overlap at "
                    f"handover {current_start.isoformat()}"
                )
            if require_contiguous and previous_end < current_start:
                raise DiscontinuousSchedule(
                    f"Gap between publication {previous.pk} ending at "
                    f"{previous_end.isoformat()} and publication {current.pk} "
                    f"starting at {current_start.isoformat()}"
                )

        return ordered

    def reschedule(
        self,
        updates: Iterable[HandoverUpdate],
        *,
        require_contiguous: bool = True,
        align_boundaries: bool = True,
        enforce_version_order: bool = True,
    ) -> RescheduleResult:
        """Apply one atomic batch of handover changes.

        The course row lock serializes concurrent edits for this course.  When
        ``align_boundaries`` is true, each predecessor's end is set to the next
        version's new start, so adjacent versions remain a touching half-open
        chain.  Every row whose stored boundary changes gets its revision
        incremented.  Any validation or database failure rolls back the whole
        batch and leaves the previous committed schedule queryable.
        """
        update_list = list(updates)
        if not update_list:
            return RescheduleResult([], [], [])

        try:
            with transaction.atomic():
                self.lock_course()
                rows = self.effective_rows(for_update=True)
                rows_by_id = {row.pk: row for row in rows}

                for update in update_list:
                    row = rows_by_id.get(update.publication_id)
                    if row is None:
                        raise ScheduleConflict(
                            f"Publication {update.publication_id} is not an "
                            f"effective version of course {self.course_id}"
                        )
                    expected = update.expected_revision
                    current_revision = getattr(row, self.revision_field)
                    if expected is not None and current_revision != expected:
                        raise StaleHandoverRevision(
                            f"Publication {update.publication_id} revision "
                            f"{current_revision} does not match expected "
                            f"revision {expected}"
                        )

                changed_ids: set[Any] = set()
                for update in update_list:
                    row = rows_by_id[update.publication_id]
                    setattr(
                        row,
                        self.start_field,
                        as_aware_datetime(update.start),
                    )
                    changed_ids.add(row.pk)
                    if update.end is not None:
                        setattr(
                            row,
                            self.end_field,
                            as_aware_datetime(update.end),
                        )

                ordered = sorted(
                    rows,
                    key=lambda row: (getattr(row, self.start_field), row.pk),
                )

                field_names = {field.name for field in self.model._meta.fields}
                if enforce_version_order and self.version_field in field_names:
                    versions = [
                        getattr(row, self.version_field) for row in ordered
                    ]
                    if (
                        all(isinstance(version, int) and not isinstance(version, bool)
                            for version in versions)
                        and versions != sorted(versions)
                    ):
                        raise HandoverOrderConflict(
                            "Handover times cannot cross the ordered version "
                            "sequence in one reschedule"
                        )

                if align_boundaries:
                    for previous, current in zip(ordered, ordered[1:]):
                        boundary = getattr(current, self.start_field)
                        if getattr(previous, self.end_field) != boundary:
                            setattr(previous, self.end_field, boundary)
                            changed_ids.add(previous.pk)

                self.validate_chain(
                    ordered,
                    require_contiguous=require_contiguous,
                )

                update_fields = {
                    self.start_field,
                    self.end_field,
                    self.revision_field,
                }
                if "updated_at" in field_names:
                    update_fields.add("updated_at")

                saved: list[models.Model] = []
                for row in ordered:
                    if row.pk not in changed_ids:
                        continue
                    current_revision = getattr(row, self.revision_field)
                    setattr(row, self.revision_field, current_revision + 1)
                    row.save(update_fields=list(update_fields))
                    saved.append(row)

                return RescheduleResult(
                    rows=ordered,
                    changed_ids=sorted(changed_ids, key=lambda value: str(value)),
                    saved=saved,
                )
        except IntegrityError as exc:
            raise ScheduleConflict(
                "A database uniqueness or constraint conflict rejected the "
                "handover batch"
            ) from exc
        except OperationalError as exc:
            message = str(exc).lower()
            if "locked" in message or "could not obtain lock" in message:
                raise ScheduleConflict(
                    "The concurrent handover edit could not acquire the "
                    "course schedule lock"
                ) from exc
            raise

    def move_handover(
        self,
        publication_id: int,
        start: datetime,
        *,
        expected_revision: int | None = None,
        end: datetime | None = None,
        **kwargs: Any,
    ) -> RescheduleResult:
        """Move one version's handover and align adjacent boundaries."""
        return self.reschedule(
            [
                HandoverUpdate(
                    publication_id=publication_id,
                    start=start,
                    expected_revision=expected_revision,
                    end=end,
                )
            ],
            **kwargs,
        )

    def void_draft(
        self,
        publication_id: int,
        *,
        expected_revision: int | None = None,
        draft_status: str = "draft",
        void_status: str = "void",
    ) -> models.Model:
        """Mark a never-effective draft as void while retaining its row."""
        with transaction.atomic():
            self.lock_course()
            try:
                row = self._manager().select_for_update().get(
                    pk=publication_id,
                    **{self.course_field: self.course_id},
                )
            except self.model.DoesNotExist as exc:
                raise ScheduleConflict(
                    f"Publication {publication_id} does not belong to course "
                    f"{self.course_id}"
                ) from exc

            if getattr(row, self.status_field) != draft_status:
                raise ScheduleConflict(
                    f"Publication {publication_id} is not a draft and cannot "
                    "be voided through draft cancellation"
                )
            if (
                expected_revision is not None
                and getattr(row, self.revision_field) != expected_revision
            ):
                raise StaleHandoverRevision(
                    f"Publication {publication_id} revision "
                    f"{getattr(row, self.revision_field)} does not match "
                    f"expected revision {expected_revision}"
                )

            setattr(row, self.status_field, void_status)
            setattr(
                row,
                self.revision_field,
                getattr(row, self.revision_field) + 1,
            )
            fields = [self.status_field, self.revision_field]
            if "updated_at" in {field.name for field in self.model._meta.fields}:
                fields.append("updated_at")
            row.save(update_fields=fields)
            return row
