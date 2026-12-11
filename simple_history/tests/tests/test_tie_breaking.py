from datetime import datetime, timedelta

from django.db import transaction
from django.test import TestCase

from simple_history.utils import update_change_reason

from ..models import Poll, UUIDModel


class SameTimestampTieBreakingTestCase(TestCase):
    """
    Historical records that share the same ``history_date`` (for example two
    versions written by two handlers in the same batch) must be adjudicated by
    the order in which they were actually written.  The auto-incrementing
    ``history_id`` observes that write order, so it is the deterministic
    tie-breaker, matching the history model's default ordering
    (``-history_date``, ``-history_id``).
    """

    model = Poll

    def setUp(self):
        self.tie = datetime(2020, 1, 1)
        self.history_model = self.model.history.model

    def create_record(self, pk, question, history_date=None, history_type="~"):
        history_date = self.tie if history_date is None else history_date
        return self.history_model.objects.create(
            id=pk,
            question=question,
            pub_date=history_date,
            history_date=history_date,
            history_type=history_type,
        )

    def test_latest_of_each_picks_last_insert_on_timestamp_tie(self):
        first = self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")

        # exactly one record per tracked object, even though the timestamps tie
        records = list(self.model.history.latest_of_each().filter(id=1))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].history_id, second.history_id)
        self.assertEqual(records[0].question, "second")
        self.assertGreater(second.history_id, first.history_id)

    def test_latest_of_each_is_independent_of_other_objects(self):
        # records of other objects interleaved in the same batch must not
        # change which record wins for the object under test
        self.create_record(1, "first", history_type="+")
        self.create_record(2, "other-object", history_type="+")
        second = self.create_record(1, "second")
        self.create_record(2, "other-object-second")

        winner = self.model.history.latest_of_each().get(id=1)
        self.assertEqual(winner.history_id, second.history_id)
        # every object still produces exactly one winner
        winners = list(
            self.model.history.latest_of_each().order_by("id", "history_id")
        )
        self.assertEqual([(w.id, w.question) for w in winners],
                         [(1, "second"), (2, "other-object-second")])

    def test_as_of_queryset_picks_last_insert_on_timestamp_tie(self):
        self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")

        instances = list(
            self.model.history.as_of(self.tie + timedelta(days=1)).filter(id=1)
        )
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0].question, "second")
        historic = getattr(instances[0], "_history")
        self.assertEqual(historic.history_id, second.history_id)

    def test_as_of_excludes_records_after_the_timepoint(self):
        self.create_record(1, "at-tie", history_date=self.tie, history_type="+")
        self.create_record(1, "later", history_date=self.tie + timedelta(days=1))

        instances = list(self.model.history.as_of(self.tie).filter(id=1))
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0].question, "at-tie")

    def test_instance_as_of_picks_last_insert_on_timestamp_tie(self):
        self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")

        instance = self.model(pk=1)
        snapshot = instance.history.as_of(self.tie + timedelta(days=1))
        self.assertEqual(snapshot.question, "second")
        historic = getattr(snapshot, "_history")
        self.assertEqual(historic.history_id, second.history_id)

    def test_next_and_prev_record_respect_insertion_order_on_tie(self):
        first = self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")
        third = self.create_record(1, "third")
        first.refresh_from_db()
        second.refresh_from_db()
        third.refresh_from_db()

        # forward navigation walks the records in insertion order
        self.assertEqual(first.next_record, second)
        self.assertEqual(second.next_record, third)
        self.assertIsNone(third.next_record)

        # backward navigation walks the records in reverse insertion order
        self.assertEqual(third.prev_record, second)
        self.assertEqual(second.prev_record, first)
        self.assertIsNone(first.prev_record)

    def test_navigation_also_orders_by_date_before_tie_breaker(self):
        older = self.create_record(
            1, "older",
            history_date=self.tie - timedelta(days=1), history_type="+"
        )
        newer = self.create_record(1, "newer")
        older.refresh_from_db()
        newer.refresh_from_db()

        self.assertEqual(older.next_record, newer)
        self.assertEqual(newer.prev_record, older)

    def test_most_recent_picks_last_insert_on_timestamp_tie(self):
        self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")

        instance = self.model(pk=1)
        self.assertEqual(instance.history.most_recent().question, "second")

    def test_bulk_history_create_keeps_write_order_on_same_date(self):
        # multiple confirmations written against the same batch timestamp
        poll = Poll(id=7, question="v1", pub_date=self.tie)
        self.model.history.bulk_history_create(
            [poll], default_date=self.tie
        )
        poll.question = "v2"
        updated = self.model.history.bulk_history_create(
            [poll], default_date=self.tie, update=True
        )

        winner = self.model.history.latest_of_each().get(id=7)
        self.assertEqual(winner.history_id, updated[0].history_id)
        self.assertEqual(winner.question, "v2")
        self.assertEqual(
            list(
                self.model.history.filter(id=7)
                .order_by("history_id")
                .values_list("history_type", flat=True)
            ),
            ["+", "~"],
        )
        self.assertEqual(
            self.model(pk=7).history.as_of(self.tie).question, "v2"
        )

    def test_cross_process_interleaving_is_adjudicated_by_insertion(self):
        # simulate two writers (e.g. separate processes/transactions) inserting
        # rows with identical timestamps, interleaved across bulk_create calls
        a1 = self.history_model(
            id=8, question="a1", pub_date=self.tie,
            history_date=self.tie, history_type="+"
        )
        b1 = self.history_model(
            id=9, question="b1", pub_date=self.tie,
            history_date=self.tie, history_type="+"
        )
        a2 = self.history_model(
            id=8, question="a2", pub_date=self.tie,
            history_date=self.tie, history_type="~"
        )
        self.history_model.objects.bulk_create([a1, b1])
        self.history_model.objects.bulk_create([a2])

        winners = {
            w.id: w.question
            for w in self.model.history.latest_of_each()
        }
        self.assertEqual(winners, {8: "a2", 9: "b1"})

    def test_rolled_back_rows_do_not_participate_in_the_verdict(self):
        self.create_record(1, "committed", history_type="+")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                self.create_record(1, "rolled-back")
                raise RuntimeError("roll back the batch")

        records = list(self.model.history.filter(id=1))
        self.assertEqual([r.question for r in records], ["committed"])
        winner = self.model.history.latest_of_each().get(id=1)
        self.assertEqual(winner.question, "committed")

    def test_replay_with_same_timestamp_is_adjudicated_deterministically(self):
        # replaying an event reuses the original timestamp; the replayed
        # (later-written) row must win consistently everywhere
        original = self.create_record(1, "original", history_type="+")
        replayed = self.create_record(1, "replayed")

        self.assertEqual(
            self.model.history.latest_of_each().get(id=1).history_id,
            replayed.history_id,
        )
        self.assertEqual(
            self.model(pk=1).history.as_of(self.tie).question, "replayed"
        )
        original.refresh_from_db()
        self.assertEqual(original.next_record, replayed)

    def test_update_change_reason_targets_the_last_insert_on_timestamp_tie(self):
        self.create_record(1, "first", history_type="+")
        second = self.create_record(1, "second")

        poll = Poll(pk=1, question="second", pub_date=self.tie)
        update_change_reason(poll, "reason for the latest version")

        second.refresh_from_db()
        self.assertEqual(second.history_change_reason,
                         "reason for the latest version")
        first = self.model.history.filter(id=1).order_by("history_id").first()
        self.assertIsNone(first.history_change_reason)

    def test_large_batch_as_of_is_bounded_to_the_queried_objects(self):
        # 100k versions spread over many objects; querying a few objects must
        # only touch the rows of those objects and the requested timepoint
        object_count = 50_000
        first_batch = [
            self.history_model(
                id=100 + i, question="v1", pub_date=self.tie,
                history_date=self.tie, history_type="+"
            )
            for i in range(object_count)
        ]
        second_batch = [
            self.history_model(
                id=100 + i, question="v2", pub_date=self.tie,
                history_date=self.tie, history_type="~"
            )
            for i in range(object_count)
        ]
        self.history_model.objects.bulk_create(first_batch, batch_size=5_000)
        self.history_model.objects.bulk_create(second_batch, batch_size=5_000)
        self.assertEqual(self.model.history.count(), 2 * object_count)

        wanted_ids = [100, 25_000, 49_999]
        result = list(
            self.model.history.as_of(self.tie).filter(id__in=wanted_ids)
        )
        self.assertEqual(sorted(instance.pk for instance in result), wanted_ids)
        self.assertTrue(
            all(instance.question == "v2" for instance in result)
        )

        # the correlated subquery and the outer query must both be driven by
        # the object's primary-key index rather than a full table scan
        plan = "\n".join(
            self.model.history.as_of(self.tie)
            .filter(id__in=wanted_ids)
            .explain()
        )
        self.assertNotIn("SCAN tests_historicalpoll", plan.upper())


class SameTimestampTieBreakingWithUUIDHistoryIdTestCase(TestCase):
    """
    The tie-breaking SQL must remain valid when ``history_id`` is a custom
    (UUID) field rather than the default auto-incrementing integer: queries
    still return exactly one record per tracked object and never raise.
    """

    def setUp(self):
        self.tie = datetime(2020, 1, 1)
        self.entry = UUIDModel.objects.create()
        self.history_model = UUIDModel.history.model
        # give the record produced by the create() an earlier timestamp so the
        # two rows under test are genuinely the latest ones
        self.history_model.objects.update(history_date=self.tie - timedelta(days=1))

    def _create_record(self):
        return self.history_model.objects.create(
            id=self.entry.id,
            history_date=self.tie,
            history_type="~",
        )

    def test_latest_of_each_returns_single_record_on_timestamp_tie(self):
        first = self._create_record()
        second = self._create_record()

        records = list(UUIDModel.history.latest_of_each().filter(id=self.entry.id))
        self.assertEqual(len(records), 1)
        self.assertIn(records[0].history_id, {first.history_id, second.history_id})

    def test_as_of_queryset_returns_single_instance_on_timestamp_tie(self):
        self._create_record()
        self._create_record()

        instances = list(UUIDModel.history.as_of(self.tie + timedelta(days=1)))
        self.assertEqual(len(instances), 1)
        self.assertEqual(instances[0].pk, self.entry.pk)
