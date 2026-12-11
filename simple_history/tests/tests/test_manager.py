from datetime import datetime, timedelta
from operator import attrgetter

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.db.models import Q
from django.test import TestCase, override_settings, skipUnlessDBFeature

from simple_history.manager import SIMPLE_HISTORY_REVERSE_ATTR_NAME

from ..models import Choice, Document, Poll, RankedDocument
from .utils import HistoricalTestCase

User = get_user_model()


class LatestOfEachTestCase(HistoricalTestCase):
    def test_filtered_instances_are_as_expected(self):
        document1 = RankedDocument.objects.create(rank=10)
        document2 = RankedDocument.objects.create(rank=20)
        document2.rank = 21
        document2.save()
        document3 = RankedDocument.objects.create(rank=30)
        document3.rank = 31
        document3.save()
        document3.delete()
        document4 = RankedDocument.objects.create(rank=40)
        document4_pk = document4.pk
        document4.delete()
        reincarnated_document4 = RankedDocument.objects.create(pk=document4_pk, rank=42)

        record4, record3, record2, record1 = RankedDocument.history.latest_of_each()
        self.assertRecordValues(
            record1,
            RankedDocument,
            {
                "rank": 10,
                "id": document1.id,
                "history_type": "+",
            },
        )
        self.assertRecordValues(
            record2,
            RankedDocument,
            {
                "rank": 21,
                "id": document2.id,
                "history_type": "~",
            },
        )
        self.assertRecordValues(
            record3,
            RankedDocument,
            {
                "rank": 31,
                "id": document3.id,
                "history_type": "-",
            },
        )
        self.assertRecordValues(
            record4,
            RankedDocument,
            {
                "rank": 42,
                "id": reincarnated_document4.id,
                "history_type": "+",
            },
        )


class AsOfTestCase(TestCase):
    model = Document

    def setUp(self):
        user = User.objects.create_user("tester", "tester@example.com")
        self.now = datetime.now()
        self.yesterday = self.now - timedelta(days=1)
        self.obj = self.model.objects.create()
        self.obj.changed_by = user
        self.obj.save()
        self.model.objects.all().delete()  # allows us to leave PK on instance
        (
            self.delete_history,
            self.change_history,
            self.create_history,
        ) = self.model.history.all()
        self.create_history.history_date = self.now - timedelta(days=2)
        self.create_history.save()
        self.change_history.history_date = self.now - timedelta(days=1)
        self.change_history.save()
        self.delete_history.history_date = self.now
        self.delete_history.save()

    def test_created_after(self):
        """An object created after the 'as of' date should not be
        included.

        """
        as_of_list = list(self.model.history.as_of(self.now - timedelta(days=5)))
        self.assertFalse(as_of_list)

    def test_deleted_before(self):
        """An object deleted before the 'as of' date should not be
        included.

        """
        as_of_list = list(self.model.history.as_of(self.now + timedelta(days=1)))
        self.assertFalse(as_of_list)

    def test_deleted_after(self):
        """An object created before, but deleted after the 'as of'
        date should be included.

        """
        as_of_list = list(self.model.history.as_of(self.now - timedelta(days=1)))
        self.assertEqual(len(as_of_list), 1)
        self.assertEqual(as_of_list[0].pk, self.obj.pk)

    def test_modified(self):
        """An object modified before the 'as of' date should reflect
        the last version.

        """
        as_of_list = list(self.model.history.as_of(self.now - timedelta(days=1)))
        self.assertEqual(as_of_list[0].changed_by, self.obj.changed_by)


class AsOfTestCaseWithoutSetUp(TestCase):
    def test_create_and_delete(self):
        document = Document.objects.create()
        now = datetime.now()
        document.delete()

        docs_as_of_now = Document.history.as_of(now)
        doc = docs_as_of_now[0]
        # as_of queries inject a property allowing callers
        # to go from instance to historical instance
        historic = getattr(doc, SIMPLE_HISTORY_REVERSE_ATTR_NAME)
        self.assertIsNotNone(historic)
        # as_of queries inject the time point of the original
        # query into the historic record so callers can do magical
        # things like chase historic foreign key relationships
        # by patching forward and reverse one-to-one relationship
        # processing (see issue 880)
        self.assertEqual(historic._as_of, now)

        docs_as_of_tmw = Document.history.as_of(now + timedelta(days=1))
        with self.assertNumQueries(1):
            self.assertFalse(list(docs_as_of_tmw))

    def test_multiple(self):
        document1 = Document.objects.create()
        document2 = Document.objects.create()
        historical = Document.history.as_of(datetime.now() + timedelta(days=1))
        # history, even converted to objects, is kept in reverse chronological order
        # because sorting it based on the original table's meta ordering is not possible
        # when the ordering leverages foreign key relationships
        with self.assertNumQueries(1):
            self.assertEqual(list(historical), [document2, document1])

    def test_filter_pk_as_instance(self):
        # when a queryset is returning historical documents, `pk` queries
        # reference the history_id; however when a queryset is returning
        # instances, `pk' queries reference the original table's primary key
        document1 = RankedDocument.objects.create(id=101, rank=42)
        RankedDocument.objects.create(id=102, rank=84)
        self.assertFalse(RankedDocument.history.filter(pk=document1.id))
        self.assertTrue(
            RankedDocument.history.all().as_instances().filter(pk=document1.id)
        )

    def test_as_of(self):
        """Demonstrates how as_of works now that it returns a QuerySet."""
        t0 = datetime.now()
        document1 = RankedDocument.objects.create(rank=42)
        document2 = RankedDocument.objects.create(rank=84)
        t1 = datetime.now()
        document2.rank = 51
        document2.save()
        document1.delete()
        t2 = datetime.now()

        # nothing exists at t0
        queryset = RankedDocument.history.as_of(t0)
        self.assertEqual(queryset.count(), 0)

        # at t1, two records exist
        queryset = RankedDocument.history.as_of(t1)
        self.assertEqual(queryset.count(), 2)
        self.assertEqual(queryset.filter(rank__gte=75).count(), 1)
        ids = {item["id"] for item in queryset.values("id")}
        self.assertEqual(ids, {document1.id, document2.id})

        # these records are historic
        record = queryset[0]
        historic = getattr(record, SIMPLE_HISTORY_REVERSE_ATTR_NAME)
        self.assertIsInstance(historic, RankedDocument.history.model)
        self.assertEqual(historic._as_of, t1)

        # at t2 we have one record left
        queryset = RankedDocument.history.as_of(t2)
        self.assertEqual(queryset.count(), 1)
        self.assertEqual(queryset.filter(rank__gte=75).count(), 0)

    def test_historical_query_set(self):
        """
        Demonstrates how the HistoricalQuerySet works to provide as_of functionality.
        """
        document1 = RankedDocument.objects.create(rank=10)
        document2 = RankedDocument.objects.create(rank=20)
        document2.rank = 21
        document2.save()
        document1.delete()
        t1 = datetime.now()
        document3 = RankedDocument.objects.create(rank=30)  # noqa: F841
        document2.rank = 22
        document2.save()
        t2 = datetime.now()

        # 4 records before `t1` (for document 1 and 2), 2 after (for document 2 and 3)
        queryset = RankedDocument.history.filter(history_date__lte=t1)
        self.assertEqual(queryset.count(), 4)
        self.assertEqual(RankedDocument.history.filter(history_date__gt=t1).count(), 2)

        # `latest_of_each()` returns the most recent record of each document
        with self.assertNumQueries(1):
            self.assertEqual(queryset.latest_of_each().count(), 2)

        # `as_instances()` returns the historical instances as of each record's time,
        # but excludes deletion records (i.e. document 1's most recent record)
        with self.assertNumQueries(1):
            self.assertEqual(queryset.latest_of_each().as_instances().count(), 1)

        # (Duplicate calls to these methods should not change the number of queries,
        # since they're idempotent)
        with self.assertNumQueries(1):
            self.assertEqual(
                queryset.latest_of_each()
                .latest_of_each()
                .as_instances()
                .as_instances()
                .count(),
                1,
            )

        self.assertSetEqual(
            # In conclusion, all of these methods combined...
            set(
                RankedDocument.history.filter(history_date__lte=t1)
                .latest_of_each()
                .as_instances()
            ),
            # ...are equivalent to calling `as_of()`!
            set(RankedDocument.history.as_of(t1)),
        )

        self.assertEqual(RankedDocument.history.as_of(t1).get().rank, 21)
        self.assertListEqual(
            [d.rank for d in RankedDocument.history.as_of(t2)], [22, 30]
        )

    def _set_up_state_change_after_cutoff(self):
        """Two documents; doc1's state (rank) changes after the cutoff date."""
        now = datetime.now()
        cutoff = now - timedelta(days=5)
        doc1 = RankedDocument.objects.create(rank=10)
        doc1.rank = 20
        doc1.save()
        doc2 = RankedDocument.objects.create(rank=30)
        historical = RankedDocument.history.model
        historical.objects.filter(history_type="+", id=doc1.id).update(
            history_date=now - timedelta(days=10)
        )
        historical.objects.filter(history_type="~", id=doc1.id).update(
            history_date=now - timedelta(days=1)
        )
        historical.objects.filter(history_type="+", id=doc2.id).update(
            history_date=now - timedelta(days=10)
        )
        return cutoff, doc1, doc2

    def test_as_of_filters_on_historical_state_not_current_state(self):
        # A state change happening after the cutoff must not cause the object
        # to be excluded: filters run against the state as of the cutoff.
        cutoff, doc1, doc2 = self._set_up_state_change_after_cutoff()
        snapshot = RankedDocument.history.as_of(cutoff)
        self.assertSetEqual(
            {(d.id, d.rank) for d in snapshot},
            {(doc1.id, 10), (doc2.id, 30)},
        )
        # the new state (20) did not exist yet at the cutoff, so excluding it
        # must not remove doc1 (which still had rank 10 back then)
        self.assertSetEqual(
            {(d.id, d.rank) for d in snapshot.exclude(rank=20)},
            {(doc1.id, 10), (doc2.id, 30)},
        )

    def test_as_of_q_object_pk_uses_original_primary_key(self):
        # `pk` nested inside a Q object must target the original model's
        # primary key and not the historical record's history_id.
        cutoff, doc1, doc2 = self._set_up_state_change_after_cutoff()
        snapshot = RankedDocument.history.as_of(cutoff)
        expected = {(doc1.id, 10), (doc2.id, 30)}
        self.assertSetEqual(
            {
                (d.id, d.rank)
                for d in snapshot.filter(Q(pk=doc1.id) | Q(rank=30))
            },
            expected,
        )
        self.assertSetEqual(
            {
                (d.id, d.rank)
                for d in snapshot.filter(Q(rank=30) | Q(pk=doc1.id))
            },
            expected,
        )
        # negated / lookup-style pk inside Q must be translated as well
        self.assertSetEqual(
            {(d.id, d.rank) for d in snapshot.filter(~Q(pk=doc2.id))},
            {(doc1.id, 10)},
        )
        self.assertSetEqual(
            {
                (d.id, d.rank)
                for d in snapshot.filter(Q(pk__in=[doc1.id, doc2.id]))
            },
            expected,
        )

    def test_as_of_or_ordering_and_exclude_order_are_stable(self):
        # Swapping the two sides of an OR, or applying exclude() on either
        # side, must return the same set of rows.
        cutoff, doc1, doc2 = self._set_up_state_change_after_cutoff()
        expected = {(doc1.id, 10), (doc2.id, 30)}
        variants = [
            RankedDocument.history.as_of(cutoff)
            .filter(Q(pk=doc1.id) | Q(rank=30))
            .exclude(rank=20),
            RankedDocument.history.as_of(cutoff)
            .filter(Q(rank=30) | Q(pk=doc1.id))
            .exclude(rank=20),
            RankedDocument.history.as_of(cutoff)
            .exclude(rank=20)
            .filter(Q(pk=doc1.id) | Q(rank=30)),
            RankedDocument.history.as_of(cutoff)
            .exclude(rank=20)
            .filter(Q(rank=30) | Q(pk=doc1.id)),
        ]
        for queryset in variants:
            self.assertSetEqual(
                {(d.id, d.rank) for d in queryset}, expected
            )

    def test_as_of_exclude_pk_uses_original_primary_key(self):
        cutoff, doc1, doc2 = self._set_up_state_change_after_cutoff()
        snapshot = RankedDocument.history.as_of(cutoff)
        self.assertSetEqual(
            {(d.id, d.rank) for d in snapshot.exclude(pk=doc1.id)},
            {(doc2.id, 30)},
        )
        self.assertSetEqual(
            {
                (d.id, d.rank)
                for d in snapshot.exclude(Q(pk=doc1.id) | Q(rank=30))
            },
            set(),
        )

    def test_latest_of_each_deterministic_for_identical_history_dates(self):
        # Two historical records with the same history_date represent a
        # non-unique state at that time; only the latest (highest history_id)
        # may be returned, so each primary key contributes a single row.
        document = RankedDocument.objects.create(rank=40)
        document.rank = 41
        document.save()
        same_date = datetime.now() - timedelta(days=2)
        RankedDocument.history.model.objects.filter(id=document.id).update(
            history_date=same_date
        )
        latest = RankedDocument.history.filter(
            history_date__lte=datetime.now()
        ).latest_of_each()
        self.assertEqual(latest.count(), 1)
        record = latest.get()
        self.assertEqual(record.rank, 41)
        self.assertEqual(
            RankedDocument.history.as_of(datetime.now()).count(), 1
        )
        self.assertEqual(
            RankedDocument.history.as_of(datetime.now()).get().rank, 41
        )

    def test_as_of_repeated_at_same_point_returns_identical_set(self):
        cutoff, doc1, doc2 = self._set_up_state_change_after_cutoff()
        first = list(RankedDocument.history.as_of(cutoff))
        second = list(RankedDocument.history.as_of(cutoff))
        self.assertEqual(
            [(d.id, d.rank) for d in first],
            [(d.id, d.rank) for d in second],
        )
        # the ordinary current query is unaffected by as_of filtering
        self.assertSetEqual(
            {(d.id, d.rank) for d in RankedDocument.objects.all()},
            {(doc1.id, 20), (doc2.id, 30)},
        )

    def test_as_of_delete_then_reregister_same_primary_key(self):
        document = RankedDocument.objects.create(rank=50)
        primary_key = document.pk
        document.delete()
        RankedDocument.objects.create(pk=primary_key, rank=51)
        historical = RankedDocument.history.model
        base = datetime.now() - timedelta(days=10)
        historical.objects.filter(
            id=primary_key, history_type="+", rank=50
        ).update(history_date=base)
        historical.objects.filter(id=primary_key, history_type="-").update(
            history_date=base + timedelta(days=1)
        )
        historical.objects.filter(
            id=primary_key, history_type="+", rank=51
        ).update(history_date=base + timedelta(days=2))

        # before the deletion the original row is visible
        before_delete = RankedDocument.history.as_of(
            base + timedelta(hours=12)
        )
        self.assertEqual(
            [(d.pk, d.rank) for d in before_delete],
            [(primary_key, 50)],
        )
        # between deletion and re-registration the key is absent
        during_gap = RankedDocument.history.as_of(
            base + timedelta(days=1, hours=12)
        )
        self.assertFalse(list(during_gap))
        # after re-registration the new row is visible
        after_reregister = RankedDocument.history.as_of(
            base + timedelta(days=3)
        )
        self.assertEqual(
            [(d.pk, d.rank) for d in after_reregister],
            [(primary_key, 51)],
        )

    def test_as_of_pagination_returns_one_row_per_primary_key(self):
        document = RankedDocument.objects.create(rank=40)
        document.rank = 41
        document.save()
        same_date = datetime.now() - timedelta(days=2)
        RankedDocument.history.model.objects.filter(id=document.id).update(
            history_date=same_date
        )
        RankedDocument.objects.create(rank=30)
        snapshot = RankedDocument.history.as_of(datetime.now())
        self.assertEqual(snapshot.count(), 2)
        # pages must be disjoint and together cover the full snapshot
        page_one = list(snapshot[:1])
        page_two = list(snapshot[1:2])
        self.assertEqual(len(page_one), 1)
        self.assertEqual(len(page_two), 1)
        self.assertNotEqual(
            [d.pk for d in page_one], [d.pk for d in page_two]
        )
        self.assertFalse(list(snapshot[2:3]))
        self.assertEqual(
            {d.pk for d in page_one + page_two},
            {d.pk for d in snapshot},
        )


class BulkHistoryCreateTestCase(TestCase):
    def setUp(self):
        self.data = [
            Poll(id=1, question="Question 1", pub_date=datetime.now()),
            Poll(id=2, question="Question 2", pub_date=datetime.now()),
            Poll(id=3, question="Question 3", pub_date=datetime.now()),
            Poll(id=4, question="Question 4", pub_date=datetime.now()),
        ]

    def test_simple_bulk_history_create(self):
        created = Poll.history.bulk_history_create(self.data)
        self.assertEqual(len(created), 4)
        self.assertQuerySetEqual(
            Poll.history.order_by("question"),
            ["Question 1", "Question 2", "Question 3", "Question 4"],
            attrgetter("question"),
        )
        self.assertTrue(
            all([history.history_type == "+" for history in Poll.history.all()])
        )

        created = Poll.history.bulk_create([])
        self.assertEqual(created, [])
        self.assertEqual(Poll.history.count(), 4)

    @override_settings(SIMPLE_HISTORY_ENABLED=False)
    def test_simple_bulk_history_create_without_history_enabled(self):
        Poll.history.bulk_history_create(self.data)
        self.assertEqual(Poll.history.count(), 0)

    def test_bulk_history_create_with_change_reason(self):
        for poll in self.data:
            poll._change_reason = "reason"

        Poll.history.bulk_history_create(self.data)

        self.assertTrue(
            all(
                [
                    history.history_change_reason == "reason"
                    for history in Poll.history.all()
                ]
            )
        )

    def test_bulk_history_create_with_default_user(self):
        user = User.objects.create_user("tester", "tester@example.com")

        Poll.history.bulk_history_create(self.data, default_user=user)

        self.assertTrue(
            all([history.history_user == user for history in Poll.history.all()])
        )

    def test_bulk_history_create_with_default_change_reason(self):
        Poll.history.bulk_history_create(self.data, default_change_reason="test")

        self.assertTrue(
            all(
                [
                    history.history_change_reason == "test"
                    for history in Poll.history.all()
                ]
            )
        )

    def test_bulk_history_create_history_user_overrides_default(self):
        user1 = User.objects.create_user("tester1", "tester1@example.com")
        user2 = User.objects.create_user("tester2", "tester2@example.com")

        for data in self.data:
            data._history_user = user1

        Poll.history.bulk_history_create(self.data, default_user=user2)

        self.assertTrue(
            all([history.history_user == user1 for history in Poll.history.all()])
        )

    def test_bulk_history_create_change_reason_overrides_default(self):
        for data in self.data:
            data._change_reason = "my_reason"

        Poll.history.bulk_history_create(self.data, default_change_reason="test")

        self.assertTrue(
            all(
                [
                    history.history_change_reason == "my_reason"
                    for history in Poll.history.all()
                ]
            )
        )

    def test_bulk_history_create_on_objs_without_ids(self):
        self.data = [
            Poll(question="Question 1", pub_date=datetime.now()),
            Poll(question="Question 2", pub_date=datetime.now()),
            Poll(question="Question 3", pub_date=datetime.now()),
            Poll(question="Question 4", pub_date=datetime.now()),
        ]

        with self.assertRaises(IntegrityError):
            Poll.history.bulk_history_create(self.data)

    def test_set_custom_history_date_on_first_obj(self):
        self.data[0]._history_date = datetime(2000, 1, 1)

        Poll.history.bulk_history_create(self.data)

        self.assertEqual(
            Poll.history.order_by("question")[0].history_date, datetime(2000, 1, 1)
        )

    def test_set_custom_history_user_on_first_obj(self):
        user = User.objects.create_user("tester", "tester@example.com")
        self.data[0]._history_user = user

        Poll.history.bulk_history_create(self.data)

        self.assertEqual(Poll.history.order_by("question")[0].history_user, user)

    @skipUnlessDBFeature("has_bulk_insert")
    def test_efficiency(self):
        with self.assertNumQueries(1):
            Poll.history.bulk_history_create(self.data)


class BulkHistoryUpdateTestCase(TestCase):
    def setUp(self):
        self.data = [
            Poll(id=1, question="Question 1", pub_date=datetime.now()),
            Poll(id=2, question="Question 2", pub_date=datetime.now()),
            Poll(id=3, question="Question 3", pub_date=datetime.now()),
            Poll(id=4, question="Question 4", pub_date=datetime.now()),
        ]

    def test_simple_bulk_history_create(self):
        created = Poll.history.bulk_history_create(self.data, update=True)
        self.assertEqual(len(created), 4)
        self.assertQuerySetEqual(
            Poll.history.order_by("question"),
            ["Question 1", "Question 2", "Question 3", "Question 4"],
            attrgetter("question"),
        )
        self.assertTrue(
            all([history.history_type == "~" for history in Poll.history.all()])
        )

        created = Poll.history.bulk_create([])
        self.assertEqual(created, [])
        self.assertEqual(Poll.history.count(), 4)

    def test_bulk_history_create_with_change_reason(self):
        for poll in self.data:
            poll._change_reason = "reason"

        Poll.history.bulk_history_create(self.data)

        self.assertTrue(
            all(
                [
                    history.history_change_reason == "reason"
                    for history in Poll.history.all()
                ]
            )
        )


class PrefetchingMethodsTestCase(TestCase):
    def setUp(self):
        d = datetime(3021, 1, 1, 10, 0)
        self.poll1 = Poll.objects.create(question="why?", pub_date=d)
        self.poll2 = Poll.objects.create(question="how?", pub_date=d)
        self.choice1 = Choice.objects.create(poll=self.poll1, votes=1)
        self.choice2 = Choice.objects.create(poll=self.poll1, votes=2)
        self.choice3 = Choice.objects.create(poll=self.poll2, votes=3)

    def test__select_related_history_tracked_objs__prefetches_expected_objects(self):
        num_choices = Choice.objects.count()
        self.assertEqual(num_choices, 3)

        def access_related_objs(records):
            for record in records:
                self.assertIsInstance(record.poll, Poll)

        # Without prefetching:
        with self.assertNumQueries(1):
            historical_records = Choice.history.all()
            self.assertEqual(len(historical_records), num_choices)
        with self.assertNumQueries(num_choices):
            access_related_objs(historical_records)

        # With prefetching:
        with self.assertNumQueries(1):
            historical_records = (
                Choice.history.all()._select_related_history_tracked_objs()
            )
            self.assertEqual(len(historical_records), num_choices)
        with self.assertNumQueries(0):
            access_related_objs(historical_records)
