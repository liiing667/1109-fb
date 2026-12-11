"""Exhibition-series candidate snapshots and batched choice rendering.

The scenario has three separate time boundaries:

1. the candidates rendered by a stand request under one presentation mode;
2. the constraints that are current when the later submission is checked;
3. the stable ``Series`` / ``SeriesRevision`` relation that is saved.

The helpers below are intentionally local to the test suite.  They show a
small, explicit implementation of scoped candidate caching and stale-candidate
revalidation without changing django-filter's default validation semantics.
"""

from __future__ import annotations

import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any, Mapping

from django import forms
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render

from django_filters.fields import ChoiceField as DjangoChoiceField

from .models import (
    ExhibitionMode,
    Series,
    SeriesRevision,
    SeriesSubmission,
)


@dataclass(frozen=True)
class Candidate:
    value: str
    label: str
    revision_id: int
    series_id: int
    mode_code: str
    version: int
    is_enabled: bool


class CandidateSource:
    """A lazily evaluated candidate queryset with a stable cache key."""

    def __init__(self, queryset, *, key: str, adapter):
        self.queryset = queryset
        self.key = key
        self.adapter = adapter

    def fetch(self) -> list[Candidate]:
        # ``all()`` gives each batch a fresh QuerySet clone.  Reusing the same
        # QuerySet directly would let its result cache leak between independent
        # form batches after editorial data changes.
        return [self.adapter(obj) for obj in self.queryset.all()]


def revision_candidate(revision: SeriesRevision) -> Candidate:
    series = revision.series
    mode = series.mode
    return Candidate(
        value=str(revision.pk),
        label=f"{series.name} · v{revision.version}",
        revision_id=revision.pk,
        series_id=series.pk,
        mode_code=mode.code,
        version=revision.version,
        is_enabled=(
            revision.is_enabled
            and revision.is_current
            and series.is_enabled
            and mode.is_active
        ),
    )


def current_revision_source(mode_code: str) -> CandidateSource:
    queryset = (
        SeriesRevision.objects.filter(
            series__mode__code=mode_code,
            series__mode__is_active=True,
            series__is_enabled=True,
            is_current=True,
            is_enabled=True,
            state=SeriesRevision.State.CURRENT,
        )
        .select_related("series", "series__mode")
        .order_by("series__code", "version", "id")
    )
    return CandidateSource(
        queryset,
        key=f"series-current:{mode_code}",
        adapter=revision_candidate,
    )


class ChoiceBatch:
    """Cache candidates for one form/render batch.

    A batch is owned by one form instance.  Multiple fields using the same
    source therefore evaluate the whole candidate table only once, while two
    independent forms never share cached candidates.
    """

    def __init__(self):
        self._candidates: dict[str, list[Candidate]] = {}

    def candidates(self, source: CandidateSource) -> list[Candidate]:
        if source.key not in self._candidates:
            self._candidates[source.key] = source.fetch()
        return self._candidates[source.key]

    def choices(self, source: CandidateSource) -> list[tuple[str, str]]:
        return [(candidate.value, candidate.label) for candidate in self.candidates(source)]


class SourceChoiceField(DjangoChoiceField):
    """A choice field backed by a :class:`CandidateSource`."""

    def __init__(self, source: CandidateSource, **kwargs):
        self.candidate_source = source
        # The source already supplies the complete option list; do not add
        # Django's generic empty placeholder for these required domain fields.
        kwargs.setdefault("empty_label", None)
        super().__init__(**kwargs)


class CandidateBatchForm(forms.Form):
    """Form base that shares one :class:`ChoiceBatch` across source fields."""

    def __init__(self, *args, candidate_batch: ChoiceBatch | None = None, **kwargs):
        self.candidate_batch = candidate_batch or ChoiceBatch()
        super().__init__(*args, **kwargs)

        for field in self.fields.values():
            source = getattr(field, "candidate_source", None)
            if source is not None:
                field.choices = self.candidate_batch.choices(source)


def build_stand_form(
    mode_code: str,
    *,
    source: CandidateSource | None = None,
    batch: ChoiceBatch | None = None,
    data=None,
    initial=None,
) -> CandidateBatchForm:
    source = source or current_revision_source(mode_code)
    batch = batch or ChoiceBatch()

    class SeriesStandForm(CandidateBatchForm):
        series = SourceChoiceField(source, label="Series")
        comparison_series = SourceChoiceField(
            source, label="Compare with", required=False
        )
        snapshot_token = forms.CharField(
            widget=forms.HiddenInput, required=False
        )

    return SeriesStandForm(
        data=data, initial=initial, candidate_batch=batch
    )


@dataclass(frozen=True)
class CandidateSnapshot:
    token: str
    mode_code: str
    candidates: Mapping[str, dict[str, Any]]
    created_at_ms: int


class CandidateSnapshotStore:
    """Process-local snapshot registry used by the two-request reference flow.

    A production deployment would replace this with a signed token, session
    storage, or a cached snapshot.  The token is unguessable and each snapshot
    is immutable, so a later request cannot mutate the displayed candidate set.
    """

    def __init__(self):
        self._snapshots: dict[str, CandidateSnapshot] = {}

    def create(self, mode_code: str, candidates: list[Candidate]) -> str:
        token = secrets.token_urlsafe(18)
        snapshot = CandidateSnapshot(
            token=token,
            mode_code=mode_code,
            candidates={candidate.value: asdict(candidate) for candidate in candidates},
            created_at_ms=time.time_ns() // 1_000_000,
        )
        self._snapshots[token] = snapshot
        return token

    def get(self, token: str | None) -> CandidateSnapshot | None:
        return self._snapshots.get(token or "")

    def clear(self) -> None:
        self._snapshots.clear()


snapshot_store = CandidateSnapshotStore()


@transaction.atomic
def publish_series_version(series: Series, *, name: str | None = None) -> SeriesRevision:
    """Publish a new current revision and mark the previous one superseded."""
    SeriesRevision.objects.filter(series=series, is_current=True).update(
        is_current=False,
        state=SeriesRevision.State.SUPERSEDED,
    )
    next_version = series.current_version + 1
    revision = SeriesRevision.objects.create(
        series=series,
        version=next_version,
        name=name or series.name,
        state=SeriesRevision.State.CURRENT,
        is_current=True,
        is_enabled=True,
    )
    series.current_version = next_version
    if name is not None:
        series.name = name
    series.save(update_fields=["current_version", "name"])
    return revision


@transaction.atomic
def disable_series(series: Series) -> None:
    """Disable the stable series and its current revision."""
    series.is_enabled = False
    series.save(update_fields=["is_enabled"])
    SeriesRevision.objects.filter(series=series, is_current=True).update(
        is_enabled=False,
        state=SeriesRevision.State.DISABLED,
    )


class SeriesCandidateError(forms.ValidationError):
    def __init__(self, message: str, *, value: Any, mode_code: str):
        super().__init__(
            message,
            code="series_unavailable",
            params={"value": str(value), "mode": mode_code},
        )


@dataclass(frozen=True)
class RevalidatedSeries:
    status: str
    series: Series
    submitted_revision: SeriesRevision | None
    processed_revision: SeriesRevision
    candidate: Candidate | None = None


def revalidate_series(
    mode: ExhibitionMode, value: str, token: str | None
) -> RevalidatedSeries:
    """Check a submission against both current constraints and its display snapshot."""
    source = current_revision_source(mode.code)
    current_candidates = source.fetch()
    current_by_value = {candidate.value: candidate for candidate in current_candidates}
    current_candidate = current_by_value.get(str(value))

    if current_candidate is not None:
        revision = SeriesRevision.objects.select_related("series").get(
            pk=current_candidate.revision_id
        )
        return RevalidatedSeries(
            status=SeriesSubmission.CandidateStatus.CURRENT,
            series=revision.series,
            submitted_revision=revision,
            processed_revision=revision,
            candidate=current_candidate,
        )

    snapshot = snapshot_store.get(token)
    if snapshot is None or snapshot.mode_code != mode.code:
        raise SeriesCandidateError(
            "Series %(value)s was not displayed in mode %(mode)s and cannot be "
            "submitted without a valid display token.",
            value=value,
            mode_code=mode.code,
        )

    displayed = snapshot.candidates.get(str(value))
    if displayed is None:
        raise SeriesCandidateError(
            "Series %(value)s is not one of the candidates shown for mode %(mode)s.",
            value=value,
            mode_code=mode.code,
        )

    series = (
        Series.objects.select_related("mode")
        .filter(pk=displayed["series_id"], mode=mode)
        .first()
    )
    if series is None or not series.is_enabled or not mode.is_active:
        raise SeriesCandidateError(
            "Series %(value)s has been disabled and is no longer accepted for "
            "mode %(mode)s.",
            value=value,
            mode_code=mode.code,
        )

    submitted_revision = (
        SeriesRevision.objects.filter(
            pk=displayed["revision_id"], series=series
        ).first()
    )
    if submitted_revision is None or not submitted_revision.is_enabled:
        raise SeriesCandidateError(
            "Displayed series %(value)s is attached to a disabled revision and "
            "cannot be submitted.",
            value=value,
            mode_code=mode.code,
        )

    processed_revision = (
        SeriesRevision.objects.select_related("series")
        .filter(series=series, is_current=True)
        .first()
    )
    if (
        processed_revision is None
        or not processed_revision.is_current
        or not processed_revision.is_enabled
    ):
        raise SeriesCandidateError(
            "Series %(value)s has no enabled current revision for mode %(mode)s.",
            value=value,
            mode_code=mode.code,
        )

    # The displayed revision may have been superseded by a new published
    # revision.  It was a real displayed truth, so reconcile it to the stable
    # series and record the revision that will actually be processed.
    return RevalidatedSeries(
        status=SeriesSubmission.CandidateStatus.DISPLAYED_REVISION,
        series=series,
        submitted_revision=submitted_revision,
        processed_revision=processed_revision,
    )


class SeriesSubmissionForm(forms.Form):
    series = forms.CharField(max_length=64)
    snapshot_token = forms.CharField(
        max_length=64, required=False, widget=forms.HiddenInput
    )
    note = forms.CharField(max_length=200, required=False)


def series_stand(request, mode_code: str):
    mode = get_object_or_404(ExhibitionMode, code=mode_code)
    source = current_revision_source(mode_code)
    batch = ChoiceBatch()
    form = build_stand_form(mode_code, source=source, batch=batch)
    token = snapshot_store.create(mode_code, batch.candidates(source))
    form.fields["snapshot_token"].initial = token

    return render(
        request,
        "tests/series_stand.html",
        {"form": form, "mode": mode, "snapshot_token": token},
    )


def series_submit(request, mode_code: str):
    mode = get_object_or_404(ExhibitionMode, code=mode_code)
    if request.method != "POST":
        return JsonResponse({"detail": "This endpoint accepts POST only."}, status=405)

    form = SeriesSubmissionForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"errors": form.errors}, status=400)

    try:
        result = revalidate_series(
            mode,
            form.cleaned_data["series"],
            form.cleaned_data.get("snapshot_token", ""),
        )
    except forms.ValidationError as exc:
        return JsonResponse({"errors": {"series": exc.messages}}, status=400)

    submission = SeriesSubmission.objects.create(
        mode=mode,
        series=result.series,
        submitted_revision=result.submitted_revision,
        processed_revision=result.processed_revision,
        candidate_token=form.cleaned_data.get("snapshot_token", ""),
        candidate_status=result.status,
        note=form.cleaned_data.get("note", ""),
    )

    return JsonResponse(
        {
            "ok": True,
            "submission_id": submission.pk,
            "candidate_status": result.status,
            "mode_code": mode.code,
            "series_id": result.series.pk,
            "submitted_revision_id": (
                result.submitted_revision.pk if result.submitted_revision else None
            ),
            "processed_revision_id": result.processed_revision.pk,
            "saved_relation": {
                "mode_id": mode.pk,
                "series_id": result.series.pk,
                "submitted_revision_id": (
                    result.submitted_revision.pk if result.submitted_revision else None
                ),
                "processed_revision_id": result.processed_revision.pk,
            },
        }
    )
