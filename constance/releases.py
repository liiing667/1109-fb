"""Versioned, rule-reviewed and reconciled publication workflow for Constance.

The module builds on the real Constance backend and its Django form field
cleaners.  It does not replace the low-level backend: a release is a durable
ledger record plus an ordered set of real ``Backend.set`` operations.  The
additional workflow guarantees that all fields are reviewed before a release
is attempted, that a release has one explicit version, and that a failed
commit can be reconciled against the values actually visible to readers.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from decimal import Decimal
from typing import Any
from typing import Protocol

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Max
from django.db.models import Q
from django.dispatch import Signal
from django.utils import timezone

from . import settings as constance_settings
from .codecs import dumps as codec_dumps
from .codecs import loads as codec_loads
from .forms import ConstanceForm
from .models import ConfigRelease
from .models import ConfigReleaseItem


release_committed = Signal()
release_failed = Signal()
release_recovered = Signal()


MISSING = object()


class ReleaseError(Exception):
    """Base class for release workflow errors."""


class ReleasePreviewError(ReleaseError):
    """A preview contains rule, shape or field validation errors."""

    def __init__(self, errors: Mapping[str, list[str]], group_errors: list[str] | None = None):
        self.errors = dict(errors)
        self.group_errors = list(group_errors or [])
        details = []
        for key, messages in self.errors.items():
            details.append(f"{key}: {'; '.join(messages)}")
        details.extend(self.group_errors)
        super().__init__("Invalid release preview: " + " | ".join(details))


class ReleaseVersionConflict(ReleaseError):
    """The preview was based on a version that is no longer current."""

    def __init__(self, current_version: int, base_version: int):
        self.current_version = current_version
        self.base_version = base_version
        super().__init__(
            f"Release base version {base_version} is stale; current effective version is {current_version}."
        )


class ReleaseNotFound(ReleaseError):
    """The requested release or reconciliation target does not exist."""


class ReleaseCommitError(ReleaseError):
    """A commit failed and the attached receipt describes the observed state."""

    def __init__(self, receipt: ReleaseReceipt):
        self.receipt = receipt
        super().__init__(f"Release {receipt.release_id} failed at version {receipt.version}.")


@dataclass(frozen=True)
class Rule:
    """Declarative value range/shape rule used during rule review."""

    min_value: Any = None
    max_value: Any = None
    min_length: int | None = None
    max_length: int | None = None
    choices: tuple[Any, ...] | list[Any] | None = None
    pattern: str | Any | None = None
    validator: Callable[[Any], str | None] | None = None
    message: str | None = None

    def validate(self, key: str, value: Any) -> list[str]:
        errors: list[str] = []
        label = self.message or f"Value for {key} is outside the allowed rule"

        if self.choices is not None and value not in list(self.choices):
            errors.append(f"{label}: {value!r} is not one of {list(self.choices)!r}")

        if isinstance(value, bool):
            numeric_value = None
        elif isinstance(value, (int, float, Decimal)):
            numeric_value = value
        else:
            numeric_value = None

        if numeric_value is not None:
            if self.min_value is not None and numeric_value < self.min_value:
                errors.append(f"{label}: {value!r} is less than minimum {self.min_value!r}")
            if self.max_value is not None and numeric_value > self.max_value:
                errors.append(f"{label}: {value!r} is greater than maximum {self.max_value!r}")

        if isinstance(value, str):
            length = len(value)
            if self.min_length is not None and length < self.min_length:
                errors.append(f"{label}: length {length} is below minimum {self.min_length}")
            if self.max_length is not None and length > self.max_length:
                errors.append(f"{label}: length {length} exceeds maximum {self.max_length}")
            if self.pattern is not None:
                pattern = self.pattern
                if hasattr(pattern, "search"):
                    matched = pattern.search(value)
                else:
                    import re

                    matched = re.search(pattern, value)
                if matched is None:
                    errors.append(f"{label}: {value!r} does not match {self.pattern!r}")
        elif isinstance(value, (list, tuple, dict, set)):
            length = len(value)
            if self.min_length is not None and length < self.min_length:
                errors.append(f"{label}: collection length {length} is below minimum {self.min_length}")
            if self.max_length is not None and length > self.max_length:
                errors.append(f"{label}: collection length {length} exceeds maximum {self.max_length}")

        if self.validator is not None:
            message = self.validator(value)
            if message:
                errors.append(str(message))

        return errors


@dataclass(frozen=True)
class ChangeRequest:
    """One requested config field change."""

    key: str
    value: Any
    group: str | None = None


@dataclass
class PlannedChange:
    key: str
    requested_value: Any
    value: Any
    group: str | None = None
    old_value: Any = None
    old_present: bool = False
    errors: list[str] = field(default_factory=list)


@dataclass
class ReleasePreview:
    preview_id: str
    base_version: int
    next_version: int
    changes: list[PlannedChange]
    errors: dict[str, list[str]] = field(default_factory=dict)
    group_errors: list[str] = field(default_factory=list)
    group: str | None = None
    actor: str = ""
    request_id: str = ""
    generated_at: str = ""
    persisted: bool = False

    @property
    def valid(self) -> bool:
        return not self.errors and not self.group_errors and all(not change.errors for change in self.changes)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FieldReceipt:
    key: str
    status: str
    old_value: Any = None
    new_value: Any = None
    actual_value: Any = None
    group: str | None = None
    error: str = ""
    present: bool = True


@dataclass
class ReleaseReceipt:
    release_id: str
    version: int | None
    success: bool
    status: str
    base_version: int
    changes: list[FieldReceipt]
    errors: dict[str, list[str]] = field(default_factory=dict)
    group: str | None = None
    notified: bool = False
    notification_status: str = ConfigRelease.NOTIFICATION_PENDING
    effective_version: int = 0
    generated_at: str = ""
    recovery_for: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ReleaseReceipt":
        changes = [FieldReceipt(**item) for item in data.get("changes", [])]
        return cls(
            release_id=data["release_id"],
            version=data.get("version"),
            success=data["success"],
            status=data["status"],
            base_version=data.get("base_version", 0),
            changes=changes,
            errors=data.get("errors", {}),
            group=data.get("group"),
            notified=data.get("notified", False),
            notification_status=data.get("notification_status", ConfigRelease.NOTIFICATION_PENDING),
            effective_version=data.get("effective_version", 0),
            generated_at=data.get("generated_at", ""),
            recovery_for=data.get("recovery_for"),
        )


@dataclass
class ReconciliationReport:
    report_id: str
    release_id: str
    release_version: int | None
    current_version: int
    action: str
    readers: dict[str, dict[str, Any]]
    discrepancies: list[dict[str, Any]]
    actions: list[dict[str, Any]]
    generated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ReleaseNotifier(Protocol):
    def notify_release(self, receipt: ReleaseReceipt) -> None: ...


class DjangoSignalNotifier:
    """Default notifier: emit one release-level Django signal per commit."""

    def notify_release(self, receipt: ReleaseReceipt) -> None:
        release_committed.send(sender=ReleaseService, receipt=receipt)


class CallableNotifier:
    def __init__(self, callback: Callable[[ReleaseReceipt], None]):
        self.callback = callback

    def notify_release(self, receipt: ReleaseReceipt) -> None:
        self.callback(receipt)


class RecordingNotifier:
    """Test/demo notifier that records exactly the receipts it was given."""

    def __init__(self, fail: bool = False):
        self.events: list[ReleaseReceipt] = []
        self.fail = fail

    def notify_release(self, receipt: ReleaseReceipt) -> None:
        if self.fail:
            raise RuntimeError("notification delivery failed")
        self.events.append(receipt)


def _encode(value: Any) -> str:
    return codec_dumps(value)


def _decode(text: str | None, default: Any = None) -> Any:
    if text is None or text == "":
        return default
    try:
        return codec_loads(text)
    except Exception:
        return text


def _values_equal(left: Any, right: Any) -> bool:
    try:
        return bool(left == right)
    except Exception:
        return repr(left) == repr(right)


class ReleaseService:
    """Review, publish and reconcile versioned Constance configuration groups."""

    def __init__(
        self,
        backend: Any | None = None,
        *,
        config: Mapping[str, tuple[Any, str] | tuple[Any, str, Any]] | None = None,
        groups: Mapping[str, Sequence[str]] | None = None,
        rules: Mapping[str, Rule | Mapping[str, Any] | Callable[..., list[str] | str | None]] | None = None,
        group_rules: Mapping[str, Callable[[Mapping[str, Any]], list[str] | str | None]] | None = None,
        notifier: ReleaseNotifier | Callable[[ReleaseReceipt], None] | None = None,
    ):
        self._backend = backend
        self.config = dict(config if config is not None else constance_settings.CONFIG)
        group_source = groups if groups is not None else constance_settings.RELEASE_GROUPS or {}
        self.groups = {str(name): list(keys) for name, keys in group_source.items()}
        self.rules = dict(rules if rules is not None else constance_settings.RELEASE_RULES or {})
        self.group_rules = dict(group_rules or constance_settings.RELEASE_GROUP_RULES or {})
        if notifier is None:
            self.notifier: Any = DjangoSignalNotifier()
        elif callable(notifier) and not hasattr(notifier, "notify_release"):
            self.notifier = CallableNotifier(notifier)
        else:
            self.notifier = notifier
        self._form: ConstanceForm | None = None

    @property
    def backend(self) -> Any:
        if self._backend is None:
            from constance import config as constance_config

            self._backend = constance_config._backend
        return self._backend

    def current_version(self) -> int:
        """Return the newest successfully committed release version."""
        return (
            ConfigRelease.objects.filter(status=ConfigRelease.COMMITTED).aggregate(
                max_version=Max("version")
            )["max_version"]
            or 0
        )

    def effective_version(self) -> int:
        """Alias used by readers that need the currently effective ledger version."""
        return self.current_version()

    def _get_form(self) -> ConstanceForm:
        if self._form is None:
            # The form is only used as the real Constance field/coercion layer.
            # Its constructor does not read the backend.
            self._form = ConstanceForm(initial={})
        return self._form

    def _group_for_key(self, key: str) -> str | None:
        for group_name, keys in self.groups.items():
            if key in keys:
                return group_name
        return None

    def _normalize_changes(
        self,
        changes: Any,
        forced_group: str | None = None,
    ) -> list[ChangeRequest]:
        requests: list[ChangeRequest] = []

        if isinstance(changes, ChangeRequest):
            raw_items = [changes]
        elif isinstance(changes, Mapping):
            if {"key", "value"}.issubset(changes):
                raw_items = [changes]
            else:
                raw_items = [{"key": key, "value": value} for key, value in changes.items()]
        elif isinstance(changes, (list, tuple)):
            raw_items = list(changes)
        else:
            raise ReleaseError("changes must be a mapping, a sequence, or ChangeRequest objects")

        for item in raw_items:
            if isinstance(item, ChangeRequest):
                request = item
            elif isinstance(item, Mapping):
                if "key" not in item or "value" not in item:
                    raise ReleaseError("each change must contain 'key' and 'value'")
                request = ChangeRequest(
                    key=str(item["key"]),
                    value=item["value"],
                    group=item.get("group"),
                )
            elif isinstance(item, tuple) and len(item) in (2, 3):
                request = ChangeRequest(*item)
            else:
                raise ReleaseError(f"unsupported change entry: {item!r}")

            group = forced_group or request.group or self._group_for_key(request.key)
            requests.append(ChangeRequest(key=request.key, value=request.value, group=group))

        seen: set[str] = set()
        for request in requests:
            if request.key in seen:
                raise ReleaseError(f"duplicate field in one release: {request.key}")
            seen.add(request.key)
        return requests

    def _read_current(self, keys: Sequence[str]) -> dict[str, tuple[bool, Any]]:
        valid_keys = [key for key in keys if key in self.config]
        try:
            stored = self.backend.mget(valid_keys) or {}
        except Exception as exc:  # pragma: no cover - depends on backend failure
            raise ReleaseError(f"cannot read current Constance values: {exc}") from exc

        current: dict[str, tuple[bool, Any]] = {}
        for key in keys:
            if key not in self.config:
                current[key] = (False, None)
            elif key in stored:
                current[key] = (True, stored[key])
            else:
                current[key] = (False, self.config[key][0])
        return current

    def _coerce_value(self, form: ConstanceForm, key: str, value: Any) -> tuple[Any, list[str]]:
        field = form.fields.get(key)
        if field is None:
            return value, [f"Constance has no field configured for {key}"]
        try:
            if isinstance(value, str):
                return field.clean(field.to_python(value)), []
            return field.clean(value), []
        except DjangoValidationError as exc:
            return None, list(exc.messages)
        except Exception as exc:  # defensive: never apply an uncoerced value
            return None, [f"{type(exc).__name__}: {exc}"]

    def _rule_errors(self, key: str, value: Any) -> list[str]:
        rule = self.rules.get(key)
        if rule is None:
            return []
        if isinstance(rule, Rule):
            return rule.validate(key, value)
        if isinstance(rule, Mapping):
            return Rule(**rule).validate(key, value)
        if callable(rule):
            result = rule(value)
            if result is None:
                return []
            if isinstance(result, list):
                return [str(item) for item in result]
            return [str(result)]
        return [f"unsupported rule for {key}: {rule!r}"]

    def _validate_groups(self, planned: list[PlannedChange], forced_group: str | None) -> list[str]:
        errors: list[str] = []

        if forced_group is not None and self.groups and forced_group not in self.groups:
            errors.append(f"unknown strict group: {forced_group}")

        grouped: dict[str, list[PlannedChange]] = {}
        for change in planned:
            if change.group:
                grouped.setdefault(change.group, []).append(change)

        for group_name, changes in grouped.items():
            if self.groups and group_name not in self.groups:
                errors.append(f"unknown group {group_name!r} for fields {[c.key for c in changes]}")
                continue

            members = list(self.groups.get(group_name, []))
            if not members:
                continue

            present = {change.key for change in changes}
            missing = [key for key in members if key not in present]
            extra = [key for key in present if key not in members]
            if missing:
                errors.append(
                    f"strict group {group_name!r} is incomplete; missing required field(s): {', '.join(missing)}"
                )
            if extra:
                errors.append(f"group {group_name!r} received field(s) outside its declared scope: {', '.join(extra)}")

        for group_name, validator in self.group_rules.items():
            changes = grouped.get(group_name, [])
            if not changes:
                continue
            payload = {change.key: change.value for change in changes}
            try:
                result = validator(payload)
            except Exception as exc:
                errors.append(f"group rule {group_name!r} failed: {type(exc).__name__}: {exc}")
                continue
            if result:
                if isinstance(result, list):
                    errors.extend(f"group {group_name}: {message}" for message in result)
                else:
                    errors.append(f"group {group_name}: {result}")

        return errors

    def preview(
        self,
        changes: Any,
        *,
        group: str | None = None,
        actor: str = "",
        request_id: str = "",
        persist: bool = False,
        expected_version: int | None = None,
    ) -> ReleasePreview:
        """Review and build a non-applying release plan.

        Only keys present in ``changes`` are read from the backend.  The call
        uses one batch ``mget``, so a thousand configured settings do not cause
        a thousand-key backend scan when a release touches only a few fields.
        """
        requests = self._normalize_changes(changes, group)
        preview_id = uuid.uuid4().hex
        base_version = self.current_version()
        generated_at = timezone.now().isoformat()

        version_errors: list[str] = []
        if expected_version is not None and expected_version != base_version:
            version_errors.append(
                f"expected effective version {expected_version}, but current version is {base_version}"
            )

        keys = [request.key for request in requests]
        current = self._read_current(keys)
        form = self._get_form()
        planned: list[PlannedChange] = []
        errors: dict[str, list[str]] = {}

        for request in requests:
            change_errors: list[str] = []
            present, old_value = current[request.key]

            if request.key not in self.config:
                change_errors.append(f"{request.key} is not defined in CONSTANCE_CONFIG")
                value = request.value
            else:
                value, coercion_errors = self._coerce_value(form, request.key, request.value)
                change_errors.extend(coercion_errors)
                if not coercion_errors:
                    change_errors.extend(self._rule_errors(request.key, value))

            planned_change = PlannedChange(
                key=request.key,
                requested_value=request.value,
                value=value,
                group=request.group,
                old_value=old_value,
                old_present=present,
                errors=change_errors,
            )
            planned.append(planned_change)
            if change_errors:
                errors[request.key] = change_errors

        group_errors = self._validate_groups(planned, group)
        if version_errors:
            errors["__version__"] = version_errors

        preview = ReleasePreview(
            preview_id=preview_id,
            base_version=base_version,
            next_version=base_version + 1,
            changes=planned,
            errors=errors,
            group_errors=group_errors,
            group=group,
            actor=actor,
            request_id=request_id,
            generated_at=generated_at,
        )
        if persist:
            self._save_preview(preview)
        return preview

    def _create_items(self, release: ConfigRelease, changes: Sequence[PlannedChange]) -> None:
        items = [
            ConfigReleaseItem(
                release=release,
                key=change.key,
                group_name=change.group or "",
                sequence=index,
                old_present=change.old_present,
                old_value_text=_encode(change.old_value),
                new_value_text=_encode(change.value),
                status=ConfigReleaseItem.PLANNED,
            )
            for index, change in enumerate(changes)
        ]
        ConfigReleaseItem.objects.bulk_create(items)

    def _save_preview(self, preview: ReleasePreview) -> ConfigRelease:
        release = ConfigRelease.objects.create(
            preview_token=preview.preview_id,
            status=ConfigRelease.PREVIEW,
            group_name=preview.group or "",
            base_version=preview.base_version,
            actor=preview.actor,
            request_id=preview.request_id,
            changes_json=_encode([asdict(change) for change in preview.changes]),
        )
        self._create_items(release, preview.changes)
        preview.persisted = True
        return release

    def _load_preview(self, token: str) -> ReleasePreview:
        query = Q(preview_token=token)
        try:
            numeric_token = int(token)
        except (TypeError, ValueError):
            numeric_token = None
        if numeric_token is not None:
            query |= Q(id=numeric_token) | Q(version=numeric_token)
        release = ConfigRelease.objects.get(query)
        changes_data = _decode(release.changes_json, [])
        changes = [PlannedChange(**item) for item in changes_data]
        return ReleasePreview(
            preview_id=release.preview_token,
            base_version=release.base_version,
            next_version=(release.version or release.base_version + 1),
            changes=changes,
            group=release.group_name or None,
            actor=release.actor,
            request_id=release.request_id,
            generated_at=release.created_at.isoformat() if release.created_at else "",
            persisted=True,
        )

    def _coerce_preview(
        self, preview: ReleasePreview | str | Mapping[str, Any]
    ) -> ReleasePreview | ReconciliationReport:
        if isinstance(preview, ReconciliationReport):
            return preview
        if isinstance(preview, ReleasePreview):
            return preview
        if isinstance(preview, str):
            return self._load_preview(preview)
        if isinstance(preview, Mapping):
            if "actions" in preview and "report_id" in preview:
                return ReconciliationReport(**preview)
            if "preview_id" in preview and "changes" in preview:
                data = dict(preview)
                data["changes"] = [
                    PlannedChange(**item) if isinstance(item, Mapping) else item
                    for item in data["changes"]
                ]
                return ReleasePreview(**data)
        raise ReleaseError("confirm() expects a ReleasePreview, preview token, or reconciliation report")

    def confirm(
        self,
        preview: ReleasePreview | str | Mapping[str, Any] | ReconciliationReport,
        *,
        actor: str = "",
        request_id: str = "",
        raise_on_commit_error: bool = False,
        notify: bool = True,
    ) -> ReleaseReceipt:
        """Confirm a reviewed preview or a reconciliation plan."""
        coerced = self._coerce_preview(preview)
        if isinstance(coerced, ReconciliationReport):
            return self.confirm_recovery(
                coerced,
                actor=actor,
                request_id=request_id,
                raise_on_commit_error=raise_on_commit_error,
                notify=notify,
            )

        preview = coerced
        if not preview.valid:
            raise ReleasePreviewError(preview.errors, preview.group_errors)

        existing = ConfigRelease.objects.filter(preview_token=preview.preview_id).first()
        if existing is not None and existing.status == ConfigRelease.COMMITTED and existing.receipt_json:
            return ReleaseReceipt.from_dict(_decode(existing.receipt_json, {}))

        current_version = self.current_version()
        if current_version != preview.base_version:
            raise ReleaseVersionConflict(current_version, preview.base_version)

        with transaction.atomic():
            if existing is None:
                release = ConfigRelease.objects.create(
                    preview_token=preview.preview_id,
                    status=ConfigRelease.COMMITTING,
                    group_name=preview.group or "",
                    base_version=preview.base_version,
                    actor=actor or preview.actor,
                    request_id=request_id or preview.request_id,
                    changes_json=_encode([asdict(change) for change in preview.changes]),
                )
                self._create_items(release, preview.changes)
            else:
                release = existing
                release.status = ConfigRelease.COMMITTING
                release.actor = actor or release.actor
                release.request_id = request_id or release.request_id
                release.save(update_fields=["status", "actor", "request_id", "updated_at"])

            next_version = (
                ConfigRelease.objects.exclude(version__isnull=True).aggregate(max_version=Max("version"))["max_version"]
                or 0
            ) + 1
            release.version = next_version
            release.save(update_fields=["version", "updated_at"])

        return self._apply_release(release, preview.changes, notify=notify, raise_on_error=raise_on_commit_error)

    def _read_actual(self, keys: Sequence[str]) -> dict[str, Any]:
        try:
            return self.backend.mget(list(keys)) or {}
        except Exception:
            return {}

    def _apply_release(
        self,
        release: ConfigRelease,
        changes: Sequence[PlannedChange | dict[str, Any]],
        *,
        notify: bool,
        raise_on_error: bool,
        recovery_for: str | None = None,
    ) -> ReleaseReceipt:
        planned: list[PlannedChange] = []
        for change in changes:
            if isinstance(change, PlannedChange):
                planned.append(change)
            else:
                planned.append(PlannedChange(**change))

        items_by_key = {item.key: item for item in release.items.all()}
        receipts: list[FieldReceipt] = []
        commit_failed = False

        for change in planned:
            item = items_by_key.get(change.key)
            receipt = FieldReceipt(
                key=change.key,
                status=ConfigReleaseItem.APPLIED,
                old_value=change.old_value,
                new_value=change.value,
                group=change.group,
                present=change.old_present,
            )
            if item is not None:
                item.status = ConfigReleaseItem.PLANNED
                item.error = ""
                item.save(update_fields=["status", "error"])

            try:
                self.backend.set(change.key, change.value)
            except Exception as exc:
                commit_failed = True
                receipt.status = ConfigReleaseItem.FAILED
                receipt.error = f"{type(exc).__name__}: {exc}"
                if item is not None:
                    item.status = ConfigReleaseItem.FAILED
                    item.error = receipt.error
                    item.save(update_fields=["status", "error"])

            receipts.append(receipt)

        actual_map = self._read_actual([change.key for change in planned])
        for receipt, change in zip(receipts, planned, strict=True):
            item = items_by_key.get(receipt.key)
            present = receipt.key in actual_map
            actual = actual_map.get(receipt.key, MISSING)
            receipt.present = present
            receipt.actual_value = None if actual is MISSING else actual

            observed_ok = present and _values_equal(actual, change.value)
            if receipt.error and observed_ok:
                # The backend reported an error but the durable read-back shows
                # the write did take effect; the receipt must preserve that fact.
                receipt.status = ConfigReleaseItem.APPLIED
            elif not receipt.error and not observed_ok:
                receipt.status = ConfigReleaseItem.DRIFT
                if not receipt.error:
                    receipt.error = "read-back value does not match requested value"
            elif not receipt.error:
                receipt.status = ConfigReleaseItem.APPLIED

            if item is not None:
                item.actual_value_text = None if actual is MISSING else _encode(actual)
                item.status = receipt.status
                if receipt.error and item.status != ConfigReleaseItem.APPLIED:
                    item.error = receipt.error
                item.save(update_fields=["actual_value_text", "status", "error"])

        all_applied = all(receipt.status == ConfigReleaseItem.APPLIED for receipt in receipts)
        success = all_applied and not commit_failed
        effective_version = release.version if success else self.current_version()
        receipt = ReleaseReceipt(
            release_id=release.preview_token,
            version=release.version,
            success=success,
            status=ConfigRelease.COMMITTED if success else ConfigRelease.FAILED,
            base_version=release.base_version,
            changes=receipts,
            errors={
                receipt.key: [receipt.error]
                for receipt in receipts
                if receipt.error and receipt.status != ConfigReleaseItem.APPLIED
            },
            group=release.group_name or None,
            notification_status=ConfigRelease.NOTIFICATION_PENDING,
            effective_version=effective_version,
            generated_at=timezone.now().isoformat(),
            recovery_for=recovery_for,
        )

        if success:
            release.status = ConfigRelease.COMMITTED
            release.committed_at = timezone.now()
            release.error = ""
            release.save(update_fields=["status", "committed_at", "error", "updated_at"])

            if notify:
                try:
                    self.notifier.notify_release(receipt)
                    receipt.notified = True
                    receipt.notification_status = ConfigRelease.NOTIFICATION_SENT
                    release.notification_status = ConfigRelease.NOTIFICATION_SENT
                    release.notification_attempts += 1
                except Exception as exc:
                    receipt.notification_status = ConfigRelease.NOTIFICATION_FAILED
                    release.notification_status = ConfigRelease.NOTIFICATION_FAILED
                    release.notification_attempts += 1
                    release.error = f"notification failed: {type(exc).__name__}: {exc}"
                    release.save(update_fields=["notification_status", "notification_attempts", "error", "updated_at"])

            release.receipt_json = _encode(receipt.to_dict())
            release.save(update_fields=["receipt_json", "notification_status", "notification_attempts", "updated_at"])
            return receipt

        release.status = ConfigRelease.FAILED
        release.error = "one or more fields failed; inspect item-level receipts and run reconciliation"
        release.receipt_json = _encode(receipt.to_dict())
        release.save(update_fields=["status", "error", "receipt_json", "updated_at"])
        release_failed.send(sender=ReleaseService, receipt=receipt)

        if raise_on_error:
            raise ReleaseCommitError(receipt)
        return receipt

    def publish(self, changes: Any, **kwargs: Any) -> ReleaseReceipt:
        """Convenience preview-and-confirm path used by simple callers."""
        preview = self.preview(changes, **{k: v for k, v in kwargs.items() if k != "notify"})
        if not preview.valid:
            raise ReleasePreviewError(preview.errors, preview.group_errors)
        return self.confirm(preview, notify=kwargs.get("notify", True))

    def _resolve_release(
        self,
        release: ConfigRelease | None = None,
        release_id: str | int | None = None,
        *,
        latest_failed: bool = False,
    ) -> ConfigRelease:
        if release is not None:
            return release
        queryset = ConfigRelease.objects.all()
        if release_id is not None:
            try:
                numeric_id = int(release_id)
            except (TypeError, ValueError):
                numeric_id = None
            query = Q(preview_token=str(release_id)) | Q(request_id=str(release_id))
            if numeric_id is not None:
                query |= Q(pk=numeric_id) | Q(version=numeric_id)
            found = queryset.filter(query).first()
            if found is None:
                raise ReleaseNotFound(f"release {release_id!r} was not found")
            return found
        if latest_failed:
            found = queryset.filter(status=ConfigRelease.FAILED).order_by("-created_at").first()
            if found is not None:
                return found
        found = queryset.order_by("-created_at").first()
        if found is None:
            raise ReleaseNotFound("no Constance release records exist")
        return found

    def _normalize_readers(self, readers: Any) -> dict[str, Any]:
        if readers is None:
            return {"primary": self.backend}
        if isinstance(readers, Mapping):
            return {str(name): reader for name, reader in readers.items()}
        if isinstance(readers, (list, tuple)):
            result = {}
            for index, reader in enumerate(readers):
                name = getattr(reader, "reader_name", None) or f"reader-{index + 1}"
                result[str(name)] = reader
            return result
        return {"reader-1": readers}

    def reconcile_preview(
        self,
        release: ConfigRelease | None = None,
        *,
        release_id: str | int | None = None,
        readers: Any = None,
        action: str = "rollback",
    ) -> ReconciliationReport:
        """Compare a recorded release with values actually visible to readers.

        This is a dry run: it returns item-level observations and corrective
        actions but does not write Constance or the release ledger.
        """
        if action not in {"rollback", "complete"}:
            raise ReleaseError("reconciliation action must be 'rollback' or 'complete'")

        record = self._resolve_release(release, release_id, latest_failed=True)
        items = list(record.items.order_by("sequence", "id"))
        keys = [item.key for item in items]
        reader_backends = self._normalize_readers(readers)
        observations: dict[str, dict[str, Any]] = {}
        reader_errors: dict[str, str] = {}

        for reader_name, reader in reader_backends.items():
            try:
                values = reader.mget(keys) or {}
            except Exception as exc:
                values = {}
                reader_errors[reader_name] = f"{type(exc).__name__}: {exc}"
            observations[reader_name] = {}
            for key in keys:
                if key in values:
                    observations[reader_name][key] = {"present": True, "value": values[key]}
                else:
                    observations[reader_name][key] = {"present": False, "value": None}

        primary_name = next(iter(observations))
        discrepancies: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []

        for item in items:
            expected_new = _decode(item.new_value_text)
            expected_old = _decode(item.old_value_text)
            primary = observations[primary_name].get(item.key, {"present": False, "value": None})
            actual = primary["value"] if primary["present"] else MISSING

            if primary["present"] and _values_equal(actual, expected_new):
                state = ConfigReleaseItem.APPLIED
            elif item.old_present and primary["present"] and _values_equal(actual, expected_old):
                state = ConfigReleaseItem.ROLLED_BACK
            elif not item.old_present and not primary["present"]:
                state = "missing_default"
            elif not primary["present"]:
                state = ConfigReleaseItem.FAILED
            else:
                state = ConfigReleaseItem.DRIFT

            reader_states = {
                reader_name: (
                    "applied"
                    if observations[reader_name][item.key]["present"]
                    and _values_equal(observations[reader_name][item.key]["value"], expected_new)
                    else "different"
                )
                for reader_name in observations
            }

            if state != ConfigReleaseItem.APPLIED:
                discrepancy = {
                    "key": item.key,
                    "group": item.group_name,
                    "release_item_id": item.id,
                    "recorded_status": item.status,
                    "observed_state": state,
                    "expected_new": expected_new,
                    "expected_old": expected_old,
                    "actual": None if actual is MISSING else actual,
                    "reader_states": reader_states,
                    "reader_errors": reader_errors,
                }
                discrepancies.append(discrepancy)

                if action == "rollback" and state == ConfigReleaseItem.DRIFT:
                    actions.append(
                        {
                            "key": item.key,
                            "op": "set",
                            "value": expected_old,
                            "reason": "restore pre-release value after failed commit",
                            "release_item_id": item.id,
                        }
                    )
                elif action == "complete" and state != ConfigReleaseItem.APPLIED:
                    actions.append(
                        {
                            "key": item.key,
                            "op": "set",
                            "value": expected_new,
                            "reason": "complete missing or drifted release field",
                            "release_item_id": item.id,
                        }
                    )

            # Rollback only changes fields whose durable reader state actually
            # contains the new value.  Fields that were never written already
            # retain their old effective default and need no corrective write.
            if action == "rollback":
                primary_obs = observations[primary_name][item.key]
                if primary_obs["present"] and _values_equal(primary_obs["value"], expected_new):
                    if not any(action_item["key"] == item.key for action_item in actions):
                        actions.append(
                            {
                                "key": item.key,
                                "op": "set",
                                "value": expected_old,
                                "reason": "rollback observed new value to pre-release value",
                                "release_item_id": item.id,
                            }
                        )

        report = ReconciliationReport(
            report_id=uuid.uuid4().hex,
            release_id=record.preview_token,
            release_version=record.version,
            current_version=self.current_version(),
            action=action,
            readers=observations,
            discrepancies=discrepancies,
            actions=actions,
            generated_at=timezone.now().isoformat(),
        )
        return report

    # Convenience alias matching the workflow vocabulary.
    reconcile = reconcile_preview

    def confirm_recovery(
        self,
        report: ReconciliationReport | Mapping[str, Any],
        *,
        actor: str = "",
        request_id: str = "",
        raise_on_commit_error: bool = False,
        notify: bool = True,
    ) -> ReleaseReceipt:
        """Apply a previously previewed reconciliation plan."""
        data = report.to_dict() if isinstance(report, ReconciliationReport) else dict(report)
        actions = list(data.get("actions", []))
        parent = None
        parent_token = data.get("release_id")
        if parent_token:
            parent = ConfigRelease.objects.filter(preview_token=parent_token).first()

        if not actions:
            return ReleaseReceipt(
                release_id=data.get("report_id", uuid.uuid4().hex),
                version=self.current_version(),
                success=True,
                status=ConfigRelease.COMMITTED,
                base_version=self.current_version(),
                changes=[],
                notified=False,
                notification_status=ConfigRelease.NOTIFICATION_SKIPPED,
                effective_version=self.current_version(),
                generated_at=timezone.now().isoformat(),
                recovery_for=parent_token,
            )

        with transaction.atomic():
            recovery = ConfigRelease.objects.create(
                preview_token=uuid.uuid4().hex,
                kind=ConfigRelease.KIND_RECOVERY,
                status=ConfigRelease.COMMITTING,
                group_name=(parent.group_name if parent else ""),
                base_version=self.current_version(),
                actor=actor,
                request_id=request_id or data.get("report_id", ""),
                changes_json=_encode(actions),
                recovery_of=parent,
            )
            next_version = (
                ConfigRelease.objects.exclude(version__isnull=True).aggregate(max_version=Max("version"))["max_version"]
                or 0
            ) + 1
            recovery.version = next_version
            recovery.save(update_fields=["version", "updated_at"])

        planned = [
            PlannedChange(
                key=action["key"],
                requested_value=action["value"],
                value=action["value"],
                group=(parent.group_name if parent is not None and parent.group_name else None),
                old_value=action.get("old_value"),
                old_present=action.get("old_present", action.get("old_value") is not None),
            )
            for action in actions
        ]
        self._create_items(recovery, planned)
        return self._apply_release(
            recovery,
            planned,
            notify=notify,
            raise_on_error=raise_on_commit_error,
            recovery_for=parent_token,
        )

    confirm_reconciliation = confirm_recovery


__all__ = [
    "ChangeRequest",
    "DjangoSignalNotifier",
    "FieldReceipt",
    "PlannedChange",
    "RecordingNotifier",
    "ReleaseCommitError",
    "ReleaseNotFound",
    "ReleasePreview",
    "ReleasePreviewError",
    "ReleaseReceipt",
    "ReleaseService",
    "ReleaseVersionConflict",
    "ReconciliationReport",
    "Rule",
]
