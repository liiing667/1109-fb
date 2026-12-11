from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext

from model_utils.schedules import (
    HandoverUpdate,
    PublicationSchedule,
    ScheduleConflict,
    StaleHandoverRevision,
)
from tests.models import Course, CoursePublication

UTC = timezone.utc


def at(year: int, month: int, day: int, hour: int = 0) -> datetime:
    return datetime(year, month, day, hour, tzinfo=UTC)


T0 = at(2026, 1, 1)
T1 = at(2026, 1, 2)
T2 = at(2026, 1, 3)
T3 = at(2026, 1, 4)


class CourseScheduleTestCase(TestCase):
    def setUp(self) -> None:
        self.course = Course.objects.create(code="CS-101", name="Course Schedule")
        self.v1 = CoursePublication.objects.create(
            course=self.course,
            version=1,
            start=T0,
            end=T1,
            label="First announcement",
        )
        self.v2 = CoursePublication.objects.create(
            course=self.course,
            version=2,
            start=T1,
            end=T2,
            label="Second announcement",
        )
        self.v3 = CoursePublication.objects.create(
            course=self.course,
            version=3,
            start=T2,
            end=None,
            label="Open-ended third announcement",
        )
        self.schedule = PublicationSchedule(CoursePublication, self.course.pk)

    def test_half_open_handover_has_exactly_one_publication(self) -> None:
        cases = [
            (T0, self.v1.pk),
            (T1 - timedelta(microseconds=1), self.v1.pk),
            (T1, self.v2.pk),
            (T2 - timedelta(microseconds=1), self.v2.pk),
            (T2, self.v3.pk),
            (T3 + timedelta(days=365), self.v3.pk),
        ]
        for moment, expected_id in cases:
            with self.subTest(moment=moment.isoformat()):
                self.assertEqual(self.schedule.effective_at(moment).pk, expected_id)
                self.assertEqual(self.schedule.effective_queryset(moment).count(), 1)

        # The old closed-end predicate counts both sides at a touching handover.
        inclusive_at_boundary = CoursePublication.objects.filter(
            course=self.course,
            status=CoursePublication.Status.EFFECTIVE,
            start__lte=T1,
            end__gte=T1,
        )
        self.assertEqual(
            set(inclusive_at_boundary.values_list("version", flat=True)),
            {1, 2},
        )

    def test_voided_draft_and_other_statuses_never_become_effective(self) -> None:
        draft = CoursePublication.objects.create(
            course=self.course,
            version=4,
            start=T3,
            end=None,
            status=CoursePublication.Status.DRAFT,
            label="Unpublished fourth version",
        )
        voided = CoursePublication.objects.create(
            course=self.course,
            version=5,
            start=T3,
            end=None,
            status=CoursePublication.Status.VOID,
            label="Cancelled duplicate",
        )

        self.assertEqual(self.schedule.effective_queryset(T3).count(), 1)
        self.assertEqual(self.schedule.effective_at(T3).pk, self.v3.pk)

        updated_draft = self.schedule.void_draft(
            draft.pk,
            expected_revision=draft.revision,
        )
        self.assertEqual(updated_draft.status, CoursePublication.Status.VOID)
        self.assertEqual(updated_draft.revision, 2)

        draft.refresh_from_db()
        voided.refresh_from_db()
        self.assertEqual(draft.status, CoursePublication.Status.VOID)
        self.assertEqual(draft.revision, 2)
        self.assertEqual(voided.status, CoursePublication.Status.VOID)
        self.assertEqual(CoursePublication.objects.filter(course=self.course).count(), 5)
        self.assertEqual(self.schedule.effective_at(T3).pk, self.v3.pk)

    def test_adjacent_versions_move_together_atomically(self) -> None:
        new_v2_start = T1 + timedelta(hours=2)
        new_v3_start = T2 + timedelta(hours=2)

        result = self.schedule.reschedule(
            [
                HandoverUpdate(
                    self.v2.pk,
                    new_v2_start,
                    expected_revision=self.v2.revision,
                ),
                HandoverUpdate(
                    self.v3.pk,
                    new_v3_start,
                    expected_revision=self.v3.revision,
                ),
            ]
        )

        self.assertEqual(set(result.changed_ids), {self.v1.pk, self.v2.pk, self.v3.pk})

        self.v1.refresh_from_db()
        self.v2.refresh_from_db()
        self.v3.refresh_from_db()

        self.assertEqual(self.v1.start, T0)
        self.assertEqual(self.v1.end, new_v2_start)
        self.assertEqual(self.v1.revision, 2)

        self.assertEqual(self.v2.start, new_v2_start)
        self.assertEqual(self.v2.end, new_v3_start)
        self.assertEqual(self.v2.revision, 2)

        self.assertEqual(self.v3.start, new_v3_start)
        self.assertIsNone(self.v3.end)
        self.assertEqual(self.v3.revision, 2)

        self.schedule.validate_chain(self.schedule.effective_rows())
        self.assertEqual(self.schedule.effective_at(new_v2_start).pk, self.v2.pk)
        self.assertEqual(
            self.schedule.effective_at(new_v2_start - timedelta(microseconds=1)).pk,
            self.v1.pk,
        )
        self.assertEqual(self.schedule.effective_at(new_v3_start).pk, self.v3.pk)
        self.assertEqual(
            self.schedule.effective_at(new_v3_start - timedelta(microseconds=1)).pk,
            self.v2.pk,
        )

        # The postponed first handover still covers the old boundary instant.
        self.assertEqual(self.schedule.effective_at(T1).pk, self.v1.pk)
        self.assertEqual(self.schedule.effective_at(T2).pk, self.v2.pk)

    def test_stale_concurrent_edit_is_rejected_and_current_schedule_remains(self) -> None:
        earlier_third_start = T1 + timedelta(hours=12)
        winner = self.schedule.move_handover(
            self.v3.pk,
            earlier_third_start,
            expected_revision=self.v3.revision,
        )
        self.assertEqual(set(winner.changed_ids), {self.v2.pk, self.v3.pk})

        self.v2.refresh_from_db()
        self.v3.refresh_from_db()
        self.assertEqual(self.v2.end, earlier_third_start)
        self.assertEqual(self.v2.revision, 2)
        self.assertEqual(self.v3.start, earlier_third_start)
        self.assertEqual(self.v3.revision, 2)

        with self.assertRaises(StaleHandoverRevision):
            self.schedule.move_handover(
                self.v3.pk,
                T2 + timedelta(hours=1),
                expected_revision=1,
            )

        self.v3.refresh_from_db()
        self.assertEqual(self.v3.start, earlier_third_start)
        self.assertEqual(self.v3.revision, 2)
        self.schedule.validate_chain(self.schedule.effective_rows())
        self.assertEqual(self.schedule.effective_at(earlier_third_start).pk, self.v3.pk)
        self.assertEqual(
            self.schedule.effective_at(earlier_third_start - timedelta(microseconds=1)).pk,
            self.v2.pk,
        )

    def test_invalid_colliding_move_rolls_back_previous_arrangement(self) -> None:
        with self.assertRaises(ScheduleConflict):
            self.schedule.move_handover(
                self.v3.pk,
                T1,  # Same instant as v2.start creates a zero-length v2 interval.
                expected_revision=self.v3.revision,
            )

        for instance in (self.v1, self.v2, self.v3):
            instance.refresh_from_db()

        self.assertEqual((self.v1.start, self.v1.end), (T0, T1))
        self.assertEqual((self.v2.start, self.v2.end), (T1, T2))
        self.assertEqual((self.v3.start, self.v3.end), (T2, None))
        self.assertEqual([row.revision for row in (self.v1, self.v2, self.v3)], [1, 1, 1])
        self.assertEqual(self.schedule.effective_at(T1).pk, self.v2.pk)
        self.assertEqual(self.schedule.effective_at(T2).pk, self.v3.pk)

    def test_course_scoped_edit_does_not_scan_other_courses(self) -> None:
        other_courses = Course.objects.bulk_create(
            [Course(code=f"other-{index}", name=f"Other {index}") for index in range(80)]
        )
        CoursePublication.objects.bulk_create(
            [
                CoursePublication(
                    course_id=course.pk,
                    version=1,
                    start=T0,
                    end=None,
                    status=CoursePublication.Status.EFFECTIVE,
                )
                for course in other_courses
            ]
        )

        target = Course.objects.create(code="target", name="Target")
        target_v2 = CoursePublication.objects.create(
            course=target,
            version=2,
            start=T1,
            end=T2,
        )
        target_v3 = CoursePublication.objects.create(
            course=target,
            version=3,
            start=T2,
            end=None,
        )
        target_schedule = PublicationSchedule(CoursePublication, target.pk)

        with CaptureQueriesContext(connection) as context:
            result = target_schedule.move_handover(
                target_v3.pk,
                T2 + timedelta(minutes=30),
                expected_revision=target_v3.revision,
            )

        self.assertEqual(set(result.changed_ids), {target_v2.pk, target_v3.pk})
        queries = context.captured_queries
        self.assertLessEqual(len(queries), 8)

        publication_selects = [
            query["sql"]
            for query in queries
            if query["sql"].lstrip().upper().startswith("SELECT")
            and "tests_coursepublication" in query["sql"]
        ]
        self.assertTrue(publication_selects)
        self.assertTrue(all('"course_id"' in sql for sql in publication_selects))

        course_selects = [
            query["sql"]
            for query in queries
            if query["sql"].lstrip().upper().startswith("SELECT")
            and '"tests_course"' in query["sql"]
        ]
        self.assertTrue(any('"id" =' in sql for sql in course_selects))

        self.assertEqual(Course.objects.count(), 82)
        other_ids = [course.pk for course in other_courses]
        self.assertEqual(
            CoursePublication.objects.filter(course_id__in=other_ids).count(),
            80,
        )
        target_v2.refresh_from_db()
        target_v3.refresh_from_db()
        self.assertEqual(target_v2.end, T2 + timedelta(minutes=30))
        self.assertEqual(target_v3.start, T2 + timedelta(minutes=30))


class CourseScheduleConcurrencyTests(TransactionTestCase):
    def setUp(self) -> None:
        self.course = Course.objects.create(code="concurrency", name="Concurrent Course")
        self.v1 = CoursePublication.objects.create(
            course=self.course, version=1, start=T0, end=T1
        )
        self.v2 = CoursePublication.objects.create(
            course=self.course, version=2, start=T1, end=T2
        )
        self.v3 = CoursePublication.objects.create(
            course=self.course, version=3, start=T2, end=None
        )
        self.schedule = PublicationSchedule(CoursePublication, self.course.pk)

    def test_two_concurrent_revisions_have_one_clear_winner(self) -> None:
        barrier = threading.Barrier(2)
        outcomes: list[object] = []
        errors: list[BaseException] = []

        def worker(target_start: datetime, expected_revision: int) -> None:
            try:
                barrier.wait(timeout=10)
                schedule = PublicationSchedule(CoursePublication, self.course.pk)
                outcomes.append(
                    schedule.move_handover(
                        self.v3.pk,
                        target_start,
                        expected_revision=expected_revision,
                    )
                )
            except BaseException as exc:  # noqa: BLE001 - collected for assertion
                errors.append(exc)
            finally:
                connection.close()

        threads = [
            threading.Thread(
                target=worker,
                args=(T2 + timedelta(hours=1), 1),
                name="handover-shift-a",
            ),
            threading.Thread(
                target=worker,
                args=(T1 + timedelta(hours=12), 1),
                name="handover-shift-b",
            ),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

        self.assertEqual(
            len(outcomes),
            1,
            msg=f"outcomes={outcomes!r}; errors={[repr(error) for error in errors]}",
        )
        self.assertEqual(
            len(errors),
            1,
            msg=f"outcomes={outcomes!r}; errors={[repr(error) for error in errors]}",
        )
        self.assertIsInstance(errors[0], (StaleHandoverRevision, ScheduleConflict))

        rows = self.schedule.effective_rows()
        self.schedule.validate_chain(rows)
        self.assertEqual(len(rows), 3)
        for moment in (T1, T1 + timedelta(hours=12), T2, T2 + timedelta(hours=1)):
            self.assertIsNotNone(self.schedule.effective_at(moment))
