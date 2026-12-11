from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from .approval_report import (
    AllApprovalReportFilterSet,
    ValidConfirmationCategoryFilter,
)
from .models import (
    ApprovalApplication,
    ApprovalCategory,
    ApprovalConfirmation,
)


VALID = ApprovalConfirmation.Status.VALID


class ApprovalReportHttpTests(TestCase):
    def setUp(self):
        self.primary = ApprovalCategory.objects.create(
            code="primary", label="Primary confirmation", sort_order=1
        )
        self.specialist = ApprovalCategory.objects.create(
            code="specialist", label="Specialist confirmation", sort_order=2
        )

        self.dual_duplicate = self.application("APP-001", 1)
        self.dual = self.application("APP-002", 2)
        self.primary_only = self.application("APP-003", 3)
        self.specialist_only = self.application("APP-004", 4)
        self.invalid_primary = self.application("APP-005", 5)
        self.without_confirmation = self.application("APP-006", 6)
        self.other_scope = self.application("APP-007", 7, scope="health")
        self.pending_specialist = self.application("APP-008", 8)

        # APP-001 has two valid primary confirmations: the duplicate relation
        # that must not create two report subjects or page positions.
        self.confirmation(self.dual_duplicate, self.primary, count=2)
        self.confirmation(self.dual_duplicate, self.specialist)
        self.confirmation(self.dual, self.primary)
        self.confirmation(self.dual, self.specialist)
        self.confirmation(self.primary_only, self.primary)
        self.confirmation(self.specialist_only, self.specialist)
        self.confirmation(self.invalid_primary, self.primary, status=ApprovalConfirmation.Status.INVALID)
        self.confirmation(self.invalid_primary, self.specialist)
        self.confirmation(self.other_scope, self.primary)
        self.confirmation(self.other_scope, self.specialist)
        self.confirmation(self.pending_specialist, self.primary)
        self.confirmation(
            self.pending_specialist,
            self.specialist,
            status=ApprovalConfirmation.Status.PENDING,
        )

    def application(self, reference, rank, scope="education"):
        return ApprovalApplication.objects.create(
            reference=reference,
            title=reference,
            scope=scope,
            sort_rank=rank,
        )

    def confirmation(self, application, category, status=VALID, count=1):
        for _ in range(count):
            ApprovalConfirmation.objects.create(
                application=application,
                category=category,
                status=status,
            )

    def get_report(self, mode, **params):
        return self.client.get(f"/approval/{mode}/", params)

    @staticmethod
    def references(response):
        return [row["reference"] for row in response.json()["results"]]

    def test_all_and_any_use_different_logic_with_same_parameters(self):
        params = {
            "scope": "education",
            "categories": [self.primary.pk, self.specialist.pk],
            "page_size": 100,
        }

        all_response = self.get_report("all", **params)
        self.assertEqual(all_response.status_code, 200)
        all_payload = all_response.json()
        self.assertEqual(self.references(all_response), ["APP-001", "APP-002"])
        self.assertEqual(all_payload["count"], 2)
        self.assertEqual(
            [row["id"] for row in all_payload["results"]],
            [self.dual_duplicate.pk, self.dual.pk],
        )

        any_response = self.get_report("any", **params)
        self.assertEqual(any_response.status_code, 200)
        any_payload = any_response.json()
        self.assertEqual(
            self.references(any_response),
            [
                "APP-001",
                "APP-002",
                "APP-003",
                "APP-004",
                "APP-005",
                "APP-008",
            ],
        )
        self.assertEqual(any_payload["count"], 6)

        # The same request parameters must not make the two reports collapse
        # into the same set when partial category matches exist.
        self.assertNotEqual(
            {row["reference"] for row in all_payload["results"]},
            {row["reference"] for row in any_payload["results"]},
        )

    def test_existing_scope_filter_remains_on_any_report(self):
        response = self.get_report(
            "any",
            scope="health",
            categories=[self.primary.pk, self.specialist.pk],
            page_size=100,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.references(response), ["APP-007"])
        self.assertEqual(response.json()["count"], 1)

        # A scope with no matching applications returns an empty, stable page.
        empty_scope = self.get_report(
            "all",
            scope="missing-scope",
            categories=[self.primary.pk, self.specialist.pk],
        )
        self.assertEqual(empty_scope.status_code, 200)
        self.assertEqual(empty_scope.json()["results"], [])
        self.assertEqual(empty_scope.json()["count"], 0)

    def test_conjoined_all_visible_choices_are_not_treated_as_noop(self):
        # Applications may opt into the built-in all-choices shortcut.  That
        # shortcut is safe for OR but must not skip an AND requirement.
        class OptimizedAllReportFilterSet(AllApprovalReportFilterSet):
            categories = ValidConfirmationCategoryFilter(
                field_name="confirmations",
                queryset=ApprovalCategory.objects.filter(is_visible=True),
                conjoined=True,
                required=True,
            )
            categories.always_filter = False

        filterset = OptimizedAllReportFilterSet(
            {
                "scope": "education",
                "categories": [str(self.primary.pk), str(self.specialist.pk)],
            },
            queryset=ApprovalApplication.objects.order_by("sort_rank", "id"),
        )

        self.assertTrue(filterset.is_valid(), filterset.errors)
        self.assertEqual(
            list(filterset.qs.values_list("reference", flat=True)),
            ["APP-001", "APP-002"],
        )

    def test_missing_category_parameter_does_not_filter_categories(self):
        response = self.get_report("all", scope="education", page_size=100)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.references(response),
            [
                "APP-001",
                "APP-002",
                "APP-003",
                "APP-004",
                "APP-005",
                "APP-006",
                "APP-008",
            ],
        )
        self.assertEqual(response.json()["count"], 7)

        any_response = self.get_report("any", scope="education", page_size=100)
        self.assertEqual(self.references(any_response), self.references(response))

    def test_selecting_all_visible_categories_then_adding_category(self):
        old_visible_params = {
            "scope": "education",
            "categories": [self.primary.pk, self.specialist.pk],
            "page_size": 100,
        }

        # First request uses exactly the categories visible at that time.
        self.assertEqual(self.references(self.get_report("all", **old_visible_params)), [
            "APP-001",
            "APP-002",
        ])

        # A new category is added after the old frontend selected its then-full
        # candidate list.  The old explicit parameter list remains explicit.
        external = ApprovalCategory.objects.create(
            code="external", label="External confirmation", sort_order=3
        )
        self.confirmation(self.dual_duplicate, external)
        new_dual = self.application("APP-009", 9)
        self.confirmation(new_dual, self.primary)
        self.confirmation(new_dual, self.specialist)
        self.confirmation(new_dual, external)
        external_only = self.application("APP-010", 10)
        self.confirmation(external_only, external)

        old_all = self.get_report("all", **old_visible_params)
        self.assertEqual(
            self.references(old_all),
            ["APP-001", "APP-002", "APP-009"],
        )
        self.assertEqual(old_all.json()["count"], 3)

        old_any = self.get_report("any", **old_visible_params)
        self.assertEqual(
            self.references(old_any),
            [
                "APP-001",
                "APP-002",
                "APP-003",
                "APP-004",
                "APP-005",
                "APP-008",
                "APP-009",
            ],
        )

        current_all_params = {
            "scope": "education",
            "categories": [self.primary.pk, self.specialist.pk, external.pk],
            "page_size": 100,
        }
        current_all = self.get_report("all", **current_all_params)
        self.assertEqual(self.references(current_all), ["APP-001", "APP-009"])
        self.assertEqual(current_all.json()["count"], 2)
        self.assertEqual(
            current_all.json()["results"][0]["id"], self.dual_duplicate.pk
        )

        current_any = self.get_report("any", **current_all_params)
        self.assertEqual(
            self.references(current_any),
            [
                "APP-001",
                "APP-002",
                "APP-003",
                "APP-004",
                "APP-005",
                "APP-008",
                "APP-009",
                "APP-010",
            ],
        )

        external_only_response = self.get_report(
            "all", scope="education", categories=[external.pk], page_size=100
        )
        self.assertEqual(
            self.references(external_only_response),
            ["APP-001", "APP-009", "APP-010"],
        )

        # Candidate choices are the categories visible at request time; a
        # category added as hidden is not part of the shared candidate set.
        hidden = ApprovalCategory.objects.create(
            code="hidden", label="Hidden confirmation", is_visible=False, sort_order=4
        )
        visible_codes = list(
            AllApprovalReportFilterSet()
            .filters["categories"]
            .field.queryset.values_list("code", flat=True)
        )
        self.assertIn("external", visible_codes)
        self.assertNotIn("hidden", visible_codes)
        self.assertEqual(
            self.get_report(
                "all",
                scope="education",
                categories=[self.primary.pk, self.specialist.pk, hidden.pk],
            ).status_code,
            400,
        )


class ApprovalPaginationTests(TestCase):
    def setUp(self):
        self.primary = ApprovalCategory.objects.create(code="primary", label="Primary")
        self.specialist = ApprovalCategory.objects.create(
            code="specialist", label="Specialist"
        )

        for rank in range(1, 8):
            application = ApprovalApplication.objects.create(
                reference=f"PAGE-{rank:02d}",
                title=f"Page application {rank}",
                scope="page",
                sort_rank=rank,
            )
            # PAGE-01 has two valid primary confirmations.  The join multiplies
            # raw rows, but the report must paginate unique applications.
            primary_count = 2 if rank == 1 else 1
            for _ in range(primary_count):
                ApprovalConfirmation.objects.create(
                    application=application,
                    category=self.primary,
                    status=VALID,
                )
            ApprovalConfirmation.objects.create(
                application=application,
                category=self.specialist,
                status=VALID,
            )

        rejected = ApprovalApplication.objects.create(
            reference="PAGE-08", title="Rejected", scope="page", sort_rank=8
        )
        ApprovalConfirmation.objects.create(
            application=rejected, category=self.primary, status=ApprovalConfirmation.Status.INVALID
        )
        ApprovalConfirmation.objects.create(
            application=rejected,
            category=self.specialist,
            status=ApprovalConfirmation.Status.PENDING,
        )

        outside_scope = ApprovalApplication.objects.create(
            reference="PAGE-09", title="Outside scope", scope="other", sort_rank=9
        )
        ApprovalConfirmation.objects.create(
            application=outside_scope, category=self.primary, status=VALID
        )
        ApprovalConfirmation.objects.create(
            application=outside_scope, category=self.specialist, status=VALID
        )

    def page(self, number):
        return self.client.get(
            "/approval/all/",
            {
                "scope": "page",
                "categories": [self.primary.pk, self.specialist.pk],
                "page": number,
                "page_size": 3,
            },
        )

    def test_pages_are_unique_stable_and_total_matches_each_item(self):
        page_refs = []
        for number, expected in enumerate(
            [
                ["PAGE-01", "PAGE-02", "PAGE-03"],
                ["PAGE-04", "PAGE-05", "PAGE-06"],
                ["PAGE-07"],
            ],
            start=1,
        ):
            response = self.page(number)
            self.assertEqual(response.status_code, 200)
            payload = response.json()
            self.assertEqual([row["reference"] for row in payload["results"]], expected)
            self.assertEqual(payload["count"], 7)
            self.assertEqual(payload["num_pages"], 3)
            self.assertEqual(payload["page"], number)
            page_refs.extend(row["reference"] for row in payload["results"])

        self.assertEqual(
            page_refs,
            [f"PAGE-{rank:02d}" for rank in range(1, 8)],
        )
        self.assertEqual(len(page_refs), len(set(page_refs)))

    def test_one_page_uses_a_bounded_number_of_database_round_trips(self):
        with CaptureQueriesContext(connection) as queries:
            response = self.page(1)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["results"]), 3)
        self.assertEqual(len({row["id"] for row in payload["results"]}), 3)
        # One category validation query, one distinct count, and one bounded
        # page query; pagination does not issue per-subject or per-confirmation
        # queries.
        self.assertEqual(len(queries.captured_queries), 3)
        self.assertTrue(
            any("COUNT" in query["sql"].upper() for query in queries.captured_queries)
        )
        self.assertTrue(
            any(
                "LIMIT" in query["sql"].upper()
                and "tests_approvalapplication" in query["sql"]
                for query in queries.captured_queries
            )
        )

    def test_naive_joined_limit_would_duplicate_the_double_confirmed_application(self):
        from django.db.models import Q

        naive = (
            ApprovalApplication.objects.filter(
                Q(
                    confirmations__category=self.primary,
                    confirmations__status=VALID,
                )
            )
            .filter(
                Q(
                    confirmations__category=self.specialist,
                    confirmations__status=VALID,
                )
            )
            .order_by("sort_rank", "id")
        )
        naive_first_page = list(naive.values_list("id", flat=True)[:3])
        first = ApprovalApplication.objects.get(reference="PAGE-01")
        second = ApprovalApplication.objects.get(reference="PAGE-02")

        # Three raw join rows are consumed by LIMIT 3 before deduplication:
        # two copies of PAGE-01 and one copy of PAGE-02.
        self.assertEqual(naive_first_page, [first.pk, first.pk, second.pk])

        report_first_page = [row["id"] for row in self.page(1).json()["results"]]
        third = ApprovalApplication.objects.get(reference="PAGE-03")
        self.assertEqual(report_first_page, [first.pk, second.pk, third.pk])
