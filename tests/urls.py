from django.urls import path

from django_filters.views import FilterView, object_filter

from .models import Book
from .series_candidates import series_stand, series_submit


def _foo():
    return "bar"


urlpatterns = [
    path(
        "series/stand/<str:mode_code>/",
        series_stand,
        name="series-stand",
    ),
    path(
        "series/submit/<str:mode_code>/",
        series_submit,
        name="series-submit",
    ),
    path(
        "books-legacy/",
        object_filter,
        {"model": Book, "extra_context": {"foo": _foo, "bar": "foo"}},
    ),
    path("books/", FilterView.as_view(model=Book)),
]
