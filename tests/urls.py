from django.urls import path

from django_filters.views import FilterView, object_filter

from .approval_report import approval_all_report, approval_any_report
from .models import Book


def _foo():
    return "bar"


urlpatterns = [
    path("approval/all/", approval_all_report, name="approval-all-report"),
    path("approval/any/", approval_any_report, name="approval-any-report"),
    path(
        "books-legacy/",
        object_filter,
        {"model": Book, "extra_context": {"foo": _foo, "bar": "foo"}},
    ),
    path("books/", FilterView.as_view(model=Book)),
]
