from datetime import datetime

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.client import RequestFactory
from django.test.utils import CaptureQueriesContext

from simple_history.admin import SimpleHistoryAdmin
from simple_history.models import DeletedObject

from ..models import (
    Country,
    Province,
    TestHistoricParticipantToHistoricOrganization,
    TestOrganizationWithHistory,
)


class HistoricalRelationDisplayTest(TestCase):
    def setUp(self):
        self.organization = TestOrganizationWithHistory.objects.create(name="Old")
        self.other_organization = TestOrganizationWithHistory.objects.create(
            name="Other"
        )
        self.participant = (
            TestHistoricParticipantToHistoricOrganization.objects.create(
                name="participant", organization=self.organization
            )
        )
        self.participant.organization = self.other_organization
        self.participant.save()
        self.new_record, self.old_record = self.participant.history.all()

    def test_diff_uses_name_at_each_records_time(self):
        self.organization.name = "Renamed"
        self.organization.save()
        self.other_organization.name = "Also renamed"
        self.other_organization.save()

        delta = self.new_record.diff_against(
            self.old_record, foreign_keys_are_objs=True
        )
        change = next(
            change for change in delta.changes if change.field == "organization"
        )
        self.assertEqual(str(change.old), "Old")
        self.assertEqual(str(change.new), "Other")
        # The historical foreign-key id remains available for audit.
        self.assertEqual(change.old.pk, self.organization.pk)

    def test_history_object_uses_historical_relation_name(self):
        self.organization.name = "Renamed"
        self.organization.save()
        self.assertEqual(str(self.old_record.history_object.organization), "Old")

    def test_deleted_relation_keeps_name_and_original_id(self):
        organization_pk = self.organization.pk
        self.organization.delete()
        self.old_record.refresh_from_db()

        # Previously observed state survives the deletion, and the display object
        # still exposes the original id used by the audit.
        self.assertEqual(str(self.old_record.history_object.organization), "Old")
        self.assertEqual(
            self.old_record.history_object.organization.pk, organization_pk
        )

        delta = self.new_record.diff_against(
            self.old_record, foreign_keys_are_objs=True
        )
        change = next(
            change for change in delta.changes if change.field == "organization"
        )
        self.assertIsInstance(change.old, DeletedObject)
        self.assertEqual(change.old.pk, organization_pk)
        self.assertEqual(change.old.name, "Old")
        self.assertIn("Old", str(change.old))

    def test_recreated_same_named_relation_is_not_used_for_old_record(self):
        organization_pk = self.organization.pk
        self.organization.delete()
        recreated = TestOrganizationWithHistory.objects.create(name="Old")
        self.assertNotEqual(recreated.pk, organization_pk)

        self.old_record.refresh_from_db()
        self.assertEqual(
            self.old_record.history_object.organization.pk, organization_pk
        )
        self.assertEqual(str(self.old_record.history_object.organization), "Old")

    def test_missing_relation_history_falls_back_to_current_name_with_marker(self):
        # Simulate historical data created before the related model had history:
        # the old name is genuinely unavailable, but the current value is still
        # shown and clearly identified as a fallback.
        TestOrganizationWithHistory.history.model.objects.all().delete()
        self.organization.name = "Current name"
        self.organization.save()
        self.other_organization.name = "Other current"
        self.other_organization.save()

        records = list(self.participant.history.all())
        model_admin = SimpleHistoryAdmin(
            TestHistoricParticipantToHistoricOrganization, None
        )
        model_admin.prepare_history_related_objects(records)
        model_admin.set_history_delta_changes(None, records)
        displayed = str(records[0].history_delta_changes)
        self.assertIn("historical name not recorded", displayed)
        self.assertIn("Current name", displayed)


class HistoricalRelationQueryBudgetTest(TestCase):
    def test_resolving_a_page_does_not_query_per_history_record(self):
        organization = TestOrganizationWithHistory.objects.create(name="Org")
        participant = TestHistoricParticipantToHistoricOrganization.objects.create(
            name="participant", organization=organization
        )
        for i in range(30):
            participant.name = f"participant-{i}"
            participant.save()

        records = list(participant.history.all())
        model_admin = SimpleHistoryAdmin(
            TestHistoricParticipantToHistoricOrganization, None
        )
        with CaptureQueriesContext(connection) as context:
            model_admin.prepare_history_related_objects(records)
            model_admin.set_history_delta_changes(None, records)
            for record in records:
                record.history_object
                getattr(record, "history_delta_changes", None)

        self.assertLessEqual(len(context.captured_queries), 3)


class ToFieldRelationTest(TestCase):
    def test_history_object_keeps_normal_to_field_semantics(self):
        country = Country.objects.create(code="US")
        province = Province.objects.create(country=country)
        self.assertEqual(province.history.first().history_object.country, country)


class HistoricalRelationDetailPageTest(TestCase):
    def test_detail_page_renders_historical_relation_and_original_id(self):
        from simple_history.admin import SimpleHistoryAdmin

        from ..models import Choice, Poll

        user = get_user_model().objects.create_superuser(
            "detail-user", "detail@example.com", "password"
        )
        poll = Poll.objects.create(question="why?", pub_date=datetime.now())
        choice = Choice.objects.create(poll=poll, choice="because", votes=1)
        history = choice.history.first()
        request = RequestFactory().get("/")
        request.user = user
        model_admin = SimpleHistoryAdmin(Choice, admin.site)
        response = model_admin.history_form_view(
            request, str(choice.pk), str(history.history_id)
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Related values at this point in time", content)
        self.assertIn(f"poll_id={poll.pk}", content)
