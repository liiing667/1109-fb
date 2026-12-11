"""HTTP report fixtures for conjunction (all) and union (any) category filters.

The two reports intentionally share the same query parameter name and the same
underlying relation.  They differ only in the ``conjoined`` mode of
:class:`~django_filters.filters.ModelMultipleChoiceFilter`, matching the
approval-report scenario in the regression tests.
"""

from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.http import JsonResponse

import django_filters
from django_filters.filters import ModelMultipleChoiceFilter

from .models import ApprovalApplication, ApprovalCategory, ApprovalConfirmation


class ValidConfirmationCategoryFilter(ModelMultipleChoiceFilter):
    """Filter categories through valid confirmation rows on the same join.

    A category and its ``valid`` status are placed in one predicate so a
    status condition cannot be satisfied by a different confirmation row.
    """

    def get_filter_predicate(self, value):
        return {
            f"{self.field_name}__category": value,
            f"{self.field_name}__status": ApprovalConfirmation.Status.VALID,
        }


def _build_filterset(conjoined):
    class ApprovalReportFilterSet(django_filters.FilterSet):
        categories = ValidConfirmationCategoryFilter(
            field_name="confirmations",
            queryset=ApprovalCategory.objects.filter(is_visible=True),
            conjoined=conjoined,
        )
        scope = django_filters.CharFilter(field_name="scope")

        class Meta:
            model = ApprovalApplication
            fields = ["scope"]

    return ApprovalReportFilterSet


AllApprovalReportFilterSet = _build_filterset(conjoined=True)
AnyApprovalReportFilterSet = _build_filterset(conjoined=False)


def _page_size(request):
    try:
        value = int(request.GET.get("page_size", "3"))
    except (TypeError, ValueError):
        return None, JsonResponse(
            {"errors": {"page_size": ["Enter a whole number."]}}, status=400
        )
    if value < 1 or value > 100:
        return None, JsonResponse(
            {"errors": {"page_size": ["Ensure page_size is between 1 and 100."]}},
            status=400,
        )
    return value, None


def approval_report(request, mode):
    filterset_class = (
        AllApprovalReportFilterSet if mode == "all" else AnyApprovalReportFilterSet
    )
    page_size, error_response = _page_size(request)
    if error_response is not None:
        return error_response

    try:
        page_number = int(request.GET.get("page", "1"))
    except (TypeError, ValueError):
        page_number = 1
    if page_number < 1:
        page_number = 1

    filterset = filterset_class(
        request.GET,
        queryset=ApprovalApplication.objects.order_by("sort_rank", "id"),
    )
    if not filterset.is_valid():
        return JsonResponse({"errors": filterset.errors}, status=400)

    paginator = Paginator(filterset.qs, page_size)
    try:
        page = paginator.page(page_number)
    except PageNotAnInteger:
        page = paginator.page(1)
    except EmptyPage:
        return JsonResponse(
            {
                "mode": mode,
                "count": paginator.count,
                "page": page_number,
                "page_size": page_size,
                "num_pages": paginator.num_pages,
                "results": [],
            },
            status=200,
        )

    return JsonResponse(
        {
            "mode": mode,
            "count": paginator.count,
            "page": page.number,
            "page_size": page_size,
            "num_pages": paginator.num_pages,
            "results": [
                {
                    "id": application.id,
                    "reference": application.reference,
                    "scope": application.scope,
                    "sort_rank": application.sort_rank,
                }
                for application in page.object_list
            ],
        }
    )


def approval_all_report(request):
    return approval_report(request, "all")


def approval_any_report(request):
    return approval_report(request, "any")
