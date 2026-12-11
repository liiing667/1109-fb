from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from .models import (
    ExhibitionMode,
    Series,
    SeriesRevision,
    SeriesSubmission,
)
from .series_candidates import (
    build_stand_form,
    current_revision_source,
    disable_series,
    publish_series_version,
    snapshot_store,
)


class BatchCandidateRenderTests(TestCase):
    def setUp(self):
        self.mode = ExhibitionMode.objects.create(code="booth", name="Booth")
        self.series = []
        for code, name in [("aurora", "Aurora"), ("comet", "Comet"), ("nova", "Nova")]:
            series = Series.objects.create(
                mode=self.mode, code=code, name=name, current_version=1
            )
            revision = SeriesRevision.objects.create(
                series=series,
                version=1,
                name=f"{name} v1",
                state=SeriesRevision.State.CURRENT,
                is_current=True,
                is_enabled=True,
            )
            self.series.append((series, revision))

    def test_same_source_is_queried_once_for_multiple_fields(self):
        source = current_revision_source(self.mode.code)

        with CaptureQueriesContext(connection) as queries:
            form = build_stand_form(self.mode.code, source=source)
            html = str(form)

        self.assertEqual(
            len(queries.captured_queries),
            1,
            [query["sql"] for query in queries.captured_queries],
        )
        self.assertEqual(
            list(form.fields["series"].choices),
            list(form.fields["comparison_series"].choices),
        )
        for _series, revision in self.series:
            self.assertIn(f'value="{revision.pk}"', html)
        self.assertIn("Aurora · v1", html)

    def test_independent_forms_do_not_share_candidate_results(self):
        source = current_revision_source(self.mode.code)
        first_form = build_stand_form(self.mode.code, source=source)
        first_html = str(first_form)
        old_revision = self.series[0][1]
        self.assertIn("Aurora · v1", first_html)
        self.assertIn(f'value="{old_revision.pk}"', first_html)

        # The editor publishes a new Aurora version and adds another series.
        aurora = self.series[0][0]
        new_revision = publish_series_version(aurora, name="Aurora Premier")
        extra_series = Series.objects.create(
            mode=self.mode, code="pulsar", name="Pulsar", current_version=1
        )
        extra_revision = SeriesRevision.objects.create(
            series=extra_series,
            version=1,
            name="Pulsar v1",
            state=SeriesRevision.State.CURRENT,
            is_current=True,
            is_enabled=True,
        )

        second_form = build_stand_form(self.mode.code, source=source)
        second_html = str(second_form)

        self.assertNotIn("Aurora · v1", second_html)
        self.assertIn("Aurora Premier · v2", second_html)
        self.assertIn(f'value="{new_revision.pk}"', second_html)
        self.assertIn("Pulsar · v1", second_html)
        self.assertIn(f'value="{extra_revision.pk}"', second_html)

        # The first form keeps the immutable choices it rendered before the
        # editorial change; its batch is not the second form's batch.
        self.assertIn("Aurora · v1", str(first_form))
        self.assertNotIn("Aurora Premier · v2", str(first_form))

    def test_failed_validation_does_not_pollute_fresh_instance(self):
        source = current_revision_source(self.mode.code)
        invalid_form = build_stand_form(
            self.mode.code,
            source=source,
            data={"series": "not-a-candidate", "comparison_series": ""},
        )

        self.assertFalse(invalid_form.is_valid())
        self.assertIn("series", invalid_form.errors)

        fresh_form = build_stand_form(self.mode.code, source=source)
        choices = list(fresh_form.fields["series"].choices)
        values = [value for value, _label in choices if value != ""]
        self.assertEqual(values, [str(revision.pk) for _series, revision in self.series])


class SeriesRevalidationHttpTests(TestCase):
    def setUp(self):
        snapshot_store.clear()
        self.mode = ExhibitionMode.objects.create(code="booth", name="Booth")
        self.other_mode = ExhibitionMode.objects.create(
            code="street", name="Street Stage"
        )

        self.series_a = Series.objects.create(
            mode=self.mode, code="aurora", name="Aurora", current_version=1
        )
        self.rev_a1 = SeriesRevision.objects.create(
            series=self.series_a,
            version=1,
            name="Aurora v1",
            state=SeriesRevision.State.CURRENT,
            is_current=True,
            is_enabled=True,
        )

        self.series_b = Series.objects.create(
            mode=self.mode, code="comet", name="Comet", current_version=1
        )
        self.rev_b1 = SeriesRevision.objects.create(
            series=self.series_b,
            version=1,
            name="Comet v1",
            state=SeriesRevision.State.CURRENT,
            is_current=True,
            is_enabled=True,
        )

        self.other_series = Series.objects.create(
            mode=self.other_mode, code="lantern", name="Lantern", current_version=1
        )
        self.rev_other = SeriesRevision.objects.create(
            series=self.other_series,
            version=1,
            name="Lantern v1",
            state=SeriesRevision.State.CURRENT,
            is_current=True,
            is_enabled=True,
        )

    def stand(self, mode_code="booth"):
        response = self.client.get(reverse("series-stand", args=[mode_code]))
        self.assertEqual(response.status_code, 200)
        token = response.context["form"].fields["snapshot_token"].initial
        return response, token

    def submit(self, mode_code="booth", **data):
        return self.client.post(
            reverse("series-submit", args=[mode_code]), data
        )

    def test_get_request_renders_and_snapshots_displayed_candidates(self):
        with CaptureQueriesContext(connection) as queries:
            response, token = self.stand()

        self.assertTemplateUsed(response, "tests/series_stand.html")
        self.assertTrue(token)
        snapshot = snapshot_store.get(token)
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot.mode_code, "booth")
        self.assertEqual(
            set(snapshot.candidates),
            {str(self.rev_a1.pk), str(self.rev_b1.pk)},
        )

        content = response.content.decode()
        self.assertIn(f'value="{self.rev_a1.pk}"', content)
        self.assertIn(f'value="{self.rev_b1.pk}"', content)
        self.assertIn("Aurora · v1", content)

        candidate_queries = [
            query
            for query in queries.captured_queries
            if "tests_seriesrevision" in query["sql"]
        ]
        self.assertEqual(len(candidate_queries), 1)

    def test_stale_displayed_revision_is_reconciled_and_saved_to_current_series(self):
        _response, token = self.stand()
        rev_a2 = publish_series_version(self.series_a, name="Aurora Premier")

        response = self.submit(
            series=str(self.rev_a1.pk),
            snapshot_token=token,
            note="submitted from the old booth page",
        )

        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(
            payload["candidate_status"],
            SeriesSubmission.CandidateStatus.DISPLAYED_REVISION,
        )
        self.assertEqual(payload["series_id"], self.series_a.pk)
        self.assertEqual(payload["submitted_revision_id"], self.rev_a1.pk)
        self.assertEqual(payload["processed_revision_id"], rev_a2.pk)
        self.assertEqual(
            payload["saved_relation"],
            {
                "mode_id": self.mode.pk,
                "series_id": self.series_a.pk,
                "submitted_revision_id": self.rev_a1.pk,
                "processed_revision_id": rev_a2.pk,
            },
        )

        submission = SeriesSubmission.objects.get(pk=payload["submission_id"])
        self.assertEqual(submission.mode_id, self.mode.pk)
        self.assertEqual(submission.series_id, self.series_a.pk)
        self.assertEqual(submission.submitted_revision_id, self.rev_a1.pk)
        self.assertEqual(submission.processed_revision_id, rev_a2.pk)
        self.assertEqual(submission.candidate_token, token)
        self.assertEqual(submission.note, "submitted from the old booth page")

        self.assertEqual(
            SeriesSubmission.objects.filter(
                series__code="aurora", processed_revision__version=2
            ).count(),
            1,
        )

    def test_disabled_series_from_the_display_page_is_rejected_with_echo(self):
        _response, token = self.stand()
        disable_series(self.series_b)

        response = self.submit(
            series=str(self.rev_b1.pk), snapshot_token=token
        )

        self.assertEqual(response.status_code, 400)
        errors = response.json()["errors"]["series"]
        error_text = " ".join(errors)
        self.assertIn(str(self.rev_b1.pk), error_text)
        self.assertIn("disabled", error_text.lower())
        self.assertFalse(
            SeriesSubmission.objects.filter(series=self.series_b).exists()
        )

    def test_unknown_forged_and_undisplayed_values_are_rejected(self):
        _response, token = self.stand()

        cases = [
            ("999999", token),
            ("999998", "forged-token"),
            ("not-a-series-pk", token),
        ]
        for value, supplied_token in cases:
            with self.subTest(value=value, token=supplied_token):
                response = self.submit(
                    series=value, snapshot_token=supplied_token
                )
                self.assertEqual(response.status_code, 400)
                errors = response.json()["errors"]["series"]
                self.assertTrue(
                    any(value in error for error in errors),
                    errors,
                )

        self.assertEqual(SeriesSubmission.objects.count(), 0)

        # A stale displayed revision without its snapshot token cannot be
        # distinguished from an arbitrary old value under current constraints.
        publish_series_version(self.series_a, name="Aurora Premier")
        response = self.submit(series=str(self.rev_a1.pk))
        self.assertEqual(response.status_code, 400)
        self.assertIn(str(self.rev_a1.pk), " ".join(response.json()["errors"]["series"]))
        self.assertEqual(SeriesSubmission.objects.count(), 0)

    def test_current_revision_can_be_submitted_without_snapshot(self):
        response = self.submit(series=str(self.rev_a1.pk))
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(
            payload["candidate_status"], SeriesSubmission.CandidateStatus.CURRENT
        )
        self.assertEqual(payload["processed_revision_id"], self.rev_a1.pk)

        rev_a2 = publish_series_version(self.series_a, name="Aurora Premier")
        response = self.submit(series=str(rev_a2.pk))
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual(payload["candidate_status"], SeriesSubmission.CandidateStatus.CURRENT)
        self.assertEqual(payload["processed_revision_id"], rev_a2.pk)
        self.assertEqual(SeriesSubmission.objects.count(), 2)

    def test_candidates_are_scoped_to_the_requested_display_mode(self):
        _booth_response, booth_token = self.stand("booth")
        _street_response, street_token = self.stand("street")

        response = self.submit(
            mode_code="booth",
            series=str(self.rev_other.pk),
            snapshot_token=booth_token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            str(self.rev_other.pk),
            " ".join(response.json()["errors"]["series"]),
        )

        # A street-mode snapshot must not reconcile a stale booth revision.
        publish_series_version(self.series_a, name="Aurora Premier")
        response = self.submit(
            mode_code="booth",
            series=str(self.rev_a1.pk),
            snapshot_token=street_token,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn(
            str(self.rev_a1.pk),
            " ".join(response.json()["errors"]["series"]),
        )
        self.assertEqual(SeriesSubmission.objects.count(), 0)
