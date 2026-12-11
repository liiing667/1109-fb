# ruff: noqa: SLF001
"""Two-phase preview/commit loading with a short-lived result cache.

The regular :meth:`marshmallow.Schema.load` API is intentionally stateless.  A
preview/commit workflow, however, often spans two requests: values are first
shown to a user and are only persisted after the user confirms them.  Some
field conversions are expensive or depend on a moving clock, so running them
again during the confirmation request can make the persisted value differ from
the value the user approved.

This module provides an explicit preview token.  A preview performs normal
field deserialization and validation but does not run the schema's own
``@post_load`` hooks.  The per-field results are retained for a short time.  A
later commit, possibly on a different :class:`~marshmallow.Schema` instance,
reuses those results for unchanged input and only recomputes items/fields that
actually changed.

The feature is opt-in.  ``Schema.load`` keeps its existing behaviour.
"""

from __future__ import annotations

import copy
import math
import secrets
import threading
import time
import typing
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field as dataclass_field

from marshmallow.constants import EXCLUDE, INCLUDE, RAISE, missing
from marshmallow.error_store import ErrorStore, merge_errors
from marshmallow.exceptions import (
    SCHEMA,
    PreviewExpired,
    PreviewMismatch,
    PreviewNotFound,
    ValidationError,
)
from marshmallow.utils import is_collection, is_sequence_but_not_string, set_value

if typing.TYPE_CHECKING:
    from marshmallow.schema import Schema

_MISSING = missing
DEFAULT_PREVIEW_TTL = 300.0


def _copy(value: typing.Any) -> typing.Any:
    """Return a defensive copy when possible."""
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001  # pragma: no cover - exotic user objects
        return value


def _freeze(value: typing.Any) -> typing.Any:
    """Build a stable, hashable representation used for change detection.

    It is deliberately structural: mapping insertion order does not matter and
    values that are not hashable fall back to their ``repr``.  This is only used
    to decide whether a cached conversion can be reused; a false negative means
    an extra conversion, never a stale result.
    """
    if isinstance(value, Mapping):
        pairs = [(_freeze(key), _freeze(val)) for key, val in value.items()]
        pairs.sort(key=repr)
        return ("mapping", tuple(pairs))
    if isinstance(value, (list, tuple)):
        return ("sequence", type(value).__name__, tuple(_freeze(v) for v in value))
    if isinstance(value, (set, frozenset)):
        return ("set", tuple(sorted(repr(_freeze(v)) for v in value)))
    if isinstance(value, float) and math.isnan(value):
        return ("nan",)
    try:
        hash(value)
    except Exception:  # noqa: BLE001
        return ("repr", type(value), repr(value))
    return ("value", type(value), value)


def _normalize_options(
    schema: Schema,
    *,
    many: bool | None,
    partial: bool | typing.Collection[str] | None,
    unknown: str | None,
) -> tuple[bool, typing.Any, str]:
    if many is None:
        many = schema.many
    if partial is None:
        partial = schema.partial
    if unknown is None:
        unknown = schema.unknown
    return bool(many), partial, unknown


def _schema_signature(
    schema: Schema,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
) -> typing.Any:
    """Identify a schema configuration that can share cached field results."""
    fields = tuple(
        (
            attr_name,
            field_obj.data_key,
            field_obj.attribute,
            type(field_obj),
            bool(getattr(field_obj, "preview_cacheable", True)),
        )
        for attr_name, field_obj in schema.load_fields.items()
    )
    return (type(schema), many, _freeze(partial), unknown, fields)


def _validators_by_field(
    schema: Schema,
) -> dict[str, list[tuple[typing.Callable[..., typing.Any], str]]]:
    """Map an internal field name to its ``@validates`` callables and data keys."""
    validators: dict[str, list[tuple[typing.Callable[..., typing.Any], str]]] = {}
    for attr_name, _hook_many, validator_kwargs in schema._hooks[
        "validates"
    ]:
        validator = getattr(schema, attr_name)
        for field_name in validator_kwargs["field_names"]:
            field_obj = schema.fields.get(field_name)
            if field_obj is None:
                if field_name in schema.declared_fields:
                    continue
                raise ValueError(f'"{field_name}" field does not exist.')
            data_key = (
                field_obj.data_key if field_obj.data_key is not None else field_name
            )
            validators.setdefault(field_name, []).append((validator, data_key))
    return validators


def _prepare(
    schema: Schema,
    data: typing.Any,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
    copy_input: bool,
) -> tuple[typing.Any, typing.Any, dict[str, typing.Any] | None]:
    original = _copy(data) if copy_input else data
    processing_input = _copy(original)
    if not schema._hooks["pre_load"]:
        return original, processing_input, None
    try:
        processed = schema._invoke_load_processors(
            "pre_load",
            processing_input,
            many=many,
            original_data=original,
            partial=partial,
            unknown=unknown,
        )
    except ValidationError as error:
        return original, None, error.normalized_messages()
    return original, processed, None


@dataclass
class _FieldState:
    fingerprint: typing.Any
    value: typing.Any = _MISSING
    error: typing.Any = None
    skipped: bool = False
    cacheable: bool = True

    def clone(self) -> _FieldState:
        return _FieldState(
            fingerprint=self.fingerprint,
            value=_copy(self.value),
            error=_copy(self.error),
            skipped=self.skipped,
            cacheable=self.cacheable,
        )


@dataclass
class _ItemState:
    fingerprint: typing.Any
    value: dict[str, typing.Any]
    errors: dict[str, typing.Any]
    fields: dict[str, _FieldState]
    field_errors: dict[str, typing.Any] = dataclass_field(default_factory=dict)
    field_errors_present: bool = False
    item_schema_errors: dict[str, typing.Any] = dataclass_field(default_factory=dict)
    schema_validator_flag: bool | None = None
    reused: bool = False

    def clone(self) -> _ItemState:
        return _ItemState(
            fingerprint=self.fingerprint,
            value=_copy(self.value),
            errors=_copy(self.errors),
            fields={name: state.clone() for name, state in self.fields.items()},
            field_errors=_copy(self.field_errors),
            field_errors_present=self.field_errors_present,
            item_schema_errors=_copy(self.item_schema_errors),
            schema_validator_flag=self.schema_validator_flag,
            reused=self.reused,
        )


@dataclass
class CommitMetrics:
    """Counters describing one commit.

    They are useful for audits and tests: ``fields_converted`` is the number of
    field deserializers that actually ran during the commit.
    """

    items_total: int = 0
    items_selected: int = 0
    items_reused: int = 0
    items_recomputed: int = 0
    fields_reused: int = 0
    fields_converted: int = 0
    preview_conversions: int = 0
    expired: bool = False
    recomputed_from_expired: bool = False

    @property
    def conversions(self) -> int:
        """Alias for :attr:`fields_converted`."""
        return self.fields_converted

    def to_dict(self) -> dict[str, int | bool]:
        return {
            "items_total": self.items_total,
            "items_selected": self.items_selected,
            "items_reused": self.items_reused,
            "items_recomputed": self.items_recomputed,
            "fields_reused": self.fields_reused,
            "fields_converted": self.fields_converted,
            "preview_conversions": self.preview_conversions,
            "expired": self.expired,
            "recomputed_from_expired": self.recomputed_from_expired,
        }

    def __getitem__(self, key: str) -> int | bool:
        return self.to_dict()[key]


@dataclass
class _PreviewState:
    token: str
    schema_signature: typing.Any
    many: bool
    partial: typing.Any
    unknown: str
    original_data: typing.Any
    processed_data: typing.Any
    input_fingerprint: typing.Any
    preprocess_errors: dict[str, typing.Any] | None
    preview_data: typing.Any
    errors: dict[str, typing.Any]
    items: list[_ItemState | None] | None
    item: _ItemState | None
    created_at: float
    expires_at: float | None
    conversions: int
    lock: threading.RLock = dataclass_field(default_factory=threading.RLock)
    commit_count: int = 0
    last_metrics: CommitMetrics | None = None


class PreviewStore:
    """In-memory registry of preview states.

    A process-wide store is used by default so a preview created in one request
    can be committed by a new schema instance in another request.  Pass an
    explicit store to :meth:`marshmallow.Schema.preview` when isolation is
    preferred.
    """

    def __init__(
        self,
        *,
        clock: typing.Callable[[], float] | None = None,
        max_entries: int = 256,
    ) -> None:
        self._clock = clock or (lambda: time.time())
        self._max_entries = max_entries
        self._entries: dict[str, _PreviewState] = {}
        self._lock = threading.RLock()

    def now(self) -> float:
        return self._clock()

    def put(self, state: _PreviewState) -> _PreviewState:
        with self._lock:
            self._discard_expired_locked()
            self._entries[state.token] = state
            while len(self._entries) > self._max_entries:
                oldest = min(
                    self._entries.values(), key=lambda candidate: candidate.created_at
                )
                self._entries.pop(oldest.token, None)
        return state

    def get(self, token: str, *, on_expired: str = "raise") -> _PreviewState | None:
        with self._lock:
            state = self._entries.get(token)
        if state is None:
            if on_expired == "recompute":
                return None
            raise PreviewNotFound(f"No preview state found for token {token!r}.")
        if self.is_expired(state):
            if on_expired == "recompute":
                return state
            raise PreviewExpired(f"Preview {token!r} has expired.")
        return state

    def peek(self, token: str) -> _PreviewState | None:
        with self._lock:
            return self._entries.get(token)

    def discard(self, token: str) -> None:
        with self._lock:
            self._entries.pop(token, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def is_expired(self, state: _PreviewState) -> bool:
        return state.expires_at is not None and self.now() >= state.expires_at

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _discard_expired_locked(self) -> None:
        now = self.now()
        expired = [
            token
            for token, state in self._entries.items()
            if state.expires_at is not None and now >= state.expires_at
        ]
        for token in expired:
            self._entries.pop(token, None)


default_preview_store = PreviewStore()


class Preview:
    """The result of :meth:`marshmallow.Schema.preview`.

    ``data`` contains the same deserialized values that would be available to
    ``load`` before its ``@post_load`` hooks run.  ``errors`` contains current
    validation errors (including nested and collection-level errors).
    """

    def __init__(
        self,
        schema: Schema,
        state: _PreviewState,
        store: PreviewStore,
    ) -> None:
        self._schema = schema
        self._state = state
        self._store = store

    @property
    def token(self) -> str:
        return self._state.token

    @property
    def data(self) -> typing.Any:
        return self._state.preview_data

    @property
    def valid_data(self) -> typing.Any:
        return self._state.preview_data

    @property
    def errors(self) -> dict[str, typing.Any]:
        return self._state.errors

    @property
    def many(self) -> bool:
        return self._state.many

    @property
    def partial(self) -> typing.Any:
        return self._state.partial

    @property
    def unknown(self) -> str:
        return self._state.unknown

    @property
    def created_at(self) -> float:
        return self._state.created_at

    @property
    def expires_at(self) -> float | None:
        return self._state.expires_at

    @property
    def expired(self) -> bool:
        return self._store.is_expired(self._state)

    @property
    def conversions(self) -> int:
        """Number of field conversions performed while building the preview."""
        return self._state.conversions

    @property
    def metrics(self) -> CommitMetrics | None:
        """Metrics for the most recent commit, if any."""
        return self._state.last_metrics

    @property
    def commit_count(self) -> int:
        return self._state.commit_count

    def commit(
        self,
        data: typing.Any = None,
        *,
        many: bool | None = None,
        partial: typing.Any = None,
        unknown: str | None = None,
        indices: typing.Iterable[int] | int | None = None,
        on_expired: str = "raise",
        return_metrics: bool = False,
    ) -> typing.Any:
        return commit(
            self._schema,
            data,
            preview=self,
            many=many,
            partial=partial,
            unknown=unknown,
            indices=indices,
            on_expired=on_expired,
            return_metrics=return_metrics,
            store=self._store,
        )

    def confirm(self, data: typing.Any = None, **kwargs: typing.Any) -> typing.Any:
        """Alias for :meth:`commit`."""
        return self.commit(data, **kwargs)

    def as_dict(self) -> dict[str, typing.Any]:
        return {
            "token": self.token,
            "data": self.data,
            "errors": self.errors,
            "many": self.many,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "conversions": self.conversions,
        }

    def __getitem__(self, key: typing.Any) -> typing.Any:
        return self.data[key]

    def __repr__(self) -> str:
        return (
            f"<Preview token={self.token!r} many={self.many} "
            f"errors={bool(self.errors)} expired={self.expired}>"
        )


def _load_field(
    field_obj: typing.Any,
    *,
    attr_name: str,
    field_name: str,
    raw_value: typing.Any,
    item: Mapping[str, typing.Any],
    d_kwargs: dict[str, typing.Any],
    validators: dict[str, list[tuple[typing.Callable[..., typing.Any], str]]],
    raw_fingerprint: typing.Any,
    run_validators: bool,
) -> _FieldState:
    try:
        value = field_obj.deserialize(raw_value, field_name, item, **d_kwargs)
    except ValidationError as error:
        return _FieldState(
            fingerprint=raw_fingerprint,
            value=error.valid_data or _MISSING,
            error=_copy(error.messages),
            cacheable=bool(getattr(field_obj, "preview_cacheable", True)),
        )

    field_errors: typing.Any = None
    if run_validators and value is not _MISSING:
        for validator, data_key in validators.get(attr_name, ()):
            try:
                validator(value, data_key=data_key)
            except ValidationError as error:
                field_errors = merge_errors(field_errors, _copy(error.messages))

    return _FieldState(
        fingerprint=raw_fingerprint,
        value=_MISSING if field_errors is not None else value,
        error=field_errors,
        cacheable=bool(getattr(field_obj, "preview_cacheable", True)),
    )


def _invoke_item_schema_validators(
    schema: Schema,
    data: typing.Mapping[str, typing.Any],
    original_data: typing.Any,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
    field_errors: bool,
    error_store: ErrorStore,
) -> None:
    for attr_name, hook_many, validator_kwargs in schema._hooks["validates_schema"]:
        if hook_many:
            continue
        if field_errors and validator_kwargs["skip_on_field_errors"]:
            continue
        schema._run_validator(
            getattr(schema, attr_name),
            data,
            original_data=original_data,
            error_store=error_store,
            many=many,
            partial=partial,
            unknown=unknown,
            index=None,
            pass_original=validator_kwargs.get("pass_original", False),
        )


def _apply_item_schema_validators(
    schema: Schema,
    state: _ItemState,
    original_item: typing.Any,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
    field_errors: bool,
) -> None:
    if not schema._hooks["validates_schema"]:
        state.item_schema_errors = {}
        state.schema_validator_flag = None
        state.errors = _copy(state.field_errors)
        return
    if state.schema_validator_flag == field_errors:
        return
    item_store = ErrorStore()
    _invoke_item_schema_validators(
        schema,
        state.value,
        original_item,
        many=many,
        partial=partial,
        unknown=unknown,
        field_errors=field_errors,
        error_store=item_store,
    )
    state.item_schema_errors = item_store.errors
    state.schema_validator_flag = field_errors
    state.errors = merge_errors(
        _copy(state.field_errors), _copy(state.item_schema_errors)
    )


def _invoke_collection_schema_validators(
    schema: Schema,
    data: typing.Any,
    original_data: typing.Any,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
    field_errors: bool,
    error_store: ErrorStore,
) -> None:
    for attr_name, hook_many, validator_kwargs in schema._hooks["validates_schema"]:
        if not hook_many:
            continue
        if field_errors and validator_kwargs["skip_on_field_errors"]:
            continue
        schema._run_validator(
            getattr(schema, attr_name),
            data,
            original_data=original_data,
            error_store=error_store,
            many=many,
            partial=partial,
            unknown=unknown,
            index=None,
            pass_original=validator_kwargs.get("pass_original", False),
        )


def _load_item(
    schema: Schema,
    item: typing.Any,
    original_item: typing.Any,
    *,
    many: bool,
    partial: typing.Any,
    unknown: str,
    previous: _ItemState | None,
    metrics: CommitMetrics,
    validators: dict[str, list[tuple[typing.Callable[..., typing.Any], str]]],
    run_schema_validators: bool = True,
    global_field_errors: bool | None = None,
) -> _ItemState:
    item_fingerprint = _freeze(item)
    if previous is not None and previous.fingerprint == item_fingerprint:
        state = previous.clone()
        state.reused = True
        metrics.items_reused += 1
        metrics.fields_reused += len(state.fields)
        if run_schema_validators:
            effective_field_errors = (
                state.field_errors_present
                if global_field_errors is None
                else global_field_errors
            )
            _apply_item_schema_validators(
                schema,
                state,
                original_item,
                many=many,
                partial=partial,
                unknown=unknown,
                field_errors=effective_field_errors,
            )
        else:
            state.item_schema_errors = {}
            state.schema_validator_flag = None
            state.errors = _copy(state.field_errors)
        return state

    metrics.items_recomputed += 1
    fields: dict[str, _FieldState] = {}
    error_store = ErrorStore()
    ret_d = schema.dict_class()

    if isinstance(item, Mapping):
        partial_is_collection = is_collection(partial)
        for attr_name, field_obj in schema.load_fields.items():
            field_name = (
                field_obj.data_key if field_obj.data_key is not None else attr_name
            )
            raw_value = item.get(field_name, _MISSING)
            if raw_value is _MISSING and (
                partial is True or (partial_is_collection and attr_name in partial)
            ):
                fields[attr_name] = _FieldState(
                    fingerprint=_freeze(_MISSING), skipped=True
                )
                continue

            d_kwargs: dict[str, typing.Any] = {}
            if partial_is_collection:
                prefix = attr_name + "."
                len_prefix = len(prefix)
                d_kwargs["partial"] = [
                    field[len_prefix:]
                    for field in partial
                    if field.startswith(prefix)
                ]
            elif partial is not None:
                d_kwargs["partial"] = partial

            raw_fingerprint = _freeze(raw_value)
            previous_field = previous.fields.get(attr_name) if previous else None
            cacheable = bool(getattr(field_obj, "preview_cacheable", True))
            if (
                previous_field is not None
                and previous_field.cacheable
                and cacheable
                and previous_field.fingerprint == raw_fingerprint
            ):
                field_state = previous_field.clone()
                fields[attr_name] = field_state
                metrics.fields_reused += 1
            else:
                field_state = _load_field(
                    field_obj,
                    attr_name=attr_name,
                    field_name=field_name,
                    raw_value=raw_value,
                    item=item,
                    d_kwargs=d_kwargs,
                    validators=validators,
                    raw_fingerprint=raw_fingerprint,
                    run_validators="."
                    not in (field_obj.attribute or attr_name),
                )
                fields[attr_name] = field_state
                metrics.fields_converted += 1

            if field_state.error is not None:
                error_store.store_error(_copy(field_state.error), field_name)
            if not field_state.skipped and field_state.value is not _MISSING:
                set_value(
                    ret_d,
                    field_obj.attribute or attr_name,
                    _copy(field_state.value),
                )

        if unknown != EXCLUDE:
            known = {
                field_obj.data_key if field_obj.data_key is not None else attr_name
                for attr_name, field_obj in schema.load_fields.items()
            }
            for key in item:
                if key in known:
                    continue
                value = item[key]
                if unknown == INCLUDE:
                    ret_d[key] = _copy(value)
                elif unknown == RAISE:
                    error_store.store_error([schema.error_messages["unknown"]], key)
    else:
        error_store.store_error([schema.error_messages["type"]])

    field_errors = _copy(error_store.errors)
    state = _ItemState(
        fingerprint=item_fingerprint,
        value=ret_d,
        errors=field_errors,
        fields=fields,
        field_errors=field_errors,
        field_errors_present=bool(field_errors),
    )
    if run_schema_validators:
        effective_field_errors = (
            state.field_errors_present
            if global_field_errors is None
            else global_field_errors
        )
        _apply_item_schema_validators(
            schema,
            state,
            original_item,
            many=many,
            partial=partial,
            unknown=unknown,
            field_errors=effective_field_errors,
        )
    return state


def _merge_item_errors(
    errors: dict[typing.Any, typing.Any],
    index: int,
    item_errors: dict[str, typing.Any],
    *,
    index_errors: bool,
) -> dict[typing.Any, typing.Any]:
    if index_errors:
        errors[index] = item_errors
        return errors
    return merge_errors(errors, _copy(item_errors))


def preview(
    schema: Schema,
    data: typing.Any,
    *,
    many: bool | None = None,
    partial: typing.Any = None,
    unknown: str | None = None,
    ttl: float | None = DEFAULT_PREVIEW_TTL,
    store: PreviewStore | None = None,
    copy_input: bool = True,
) -> Preview:
    """Deserialize and validate ``data`` without running commit hooks.

    The returned :class:`Preview` can be committed by the same schema or by a
    different schema instance using :meth:`marshmallow.Schema.commit`.  Preview
    input is defensively copied so preprocessing cannot mutate the caller's
    object, and ``@post_load`` hooks are not invoked.
    """
    store = default_preview_store if store is None else store
    many, partial, unknown = _normalize_options(
        schema, many=many, partial=partial, unknown=unknown
    )
    original, processed, pre_errors = _prepare(
        schema,
        data,
        many=many,
        partial=partial,
        unknown=unknown,
        copy_input=copy_input,
    )
    signature = _schema_signature(
        schema, many=many, partial=partial, unknown=unknown
    )
    input_fingerprint = _freeze(original)
    validators = _validators_by_field(schema)
    metrics = CommitMetrics()
    token = secrets.token_urlsafe(24)
    now = store.now()

    if pre_errors is not None:
        state = _PreviewState(
            token=token,
            schema_signature=signature,
            many=many,
            partial=partial,
            unknown=unknown,
            original_data=original,
            processed_data=None,
            input_fingerprint=input_fingerprint,
            preprocess_errors=pre_errors,
            preview_data=None,
            errors=pre_errors,
            items=None,
            item=None,
            created_at=now,
            expires_at=None if ttl is None else now + ttl,
            conversions=0,
        )
        return Preview(schema, store.put(state), store)

    items: list[_ItemState | None] | None = None
    item_state: _ItemState | None = None
    if many:
        if not is_sequence_but_not_string(processed):
            items = []
            result = []
            errors = {SCHEMA: [schema.error_messages["type"]]}
            original_result = original
            collection_field_errors = True
        else:
            processed_items = list(processed)
            original_items: Sequence[typing.Any]
            if is_sequence_but_not_string(original):
                original_items = original
            else:
                original_items = processed_items
            states: list[_ItemState] = []
            for processed_item in processed_items:
                item_state = _load_item(
                    schema,
                    processed_item,
                    processed_item,
                    many=many,
                    partial=partial,
                    unknown=unknown,
                    previous=None,
                    metrics=metrics,
                    validators=validators,
                    run_schema_validators=False,
                )
                states.append(item_state)

            global_field_errors = any(
                state.field_errors_present for state in states
            )
            preview_data = []
            errors: dict[str, typing.Any] = {}
            for index, state in enumerate(states):
                original_item = (
                    original_items[index]
                    if index < len(original_items)
                    else processed_items[index]
                )
                _apply_item_schema_validators(
                    schema,
                    state,
                    original_item,
                    many=many,
                    partial=partial,
                    unknown=unknown,
                    field_errors=global_field_errors,
                )
                preview_data.append(_copy(state.value))
                if state.errors:
                    errors = _merge_item_errors(
                        errors,
                        index,
                        state.errors,
                        index_errors=schema.opts.index_errors,
                    )
            items = states
            result = preview_data
            original_result = original
            collection_field_errors = global_field_errors
    else:
        item_state = _load_item(
            schema,
            processed,
            original,
            many=many,
            partial=partial,
            unknown=unknown,
            previous=None,
            metrics=metrics,
            validators=validators,
        )
        result = _copy(item_state.value)
        errors = item_state.errors
        original_result = original
        collection_field_errors = item_state.field_errors_present

    collection_errors = ErrorStore()
    if schema._hooks["validates_schema"]:
        _invoke_collection_schema_validators(
            schema,
            result,
            original_result,
            many=many,
            partial=partial,
            unknown=unknown,
            field_errors=collection_field_errors,
            error_store=collection_errors,
        )
    if collection_errors.errors:
        errors = merge_errors(_copy(errors), collection_errors.errors)

    state = _PreviewState(
        token=token,
        schema_signature=signature,
        many=many,
        partial=partial,
        unknown=unknown,
        original_data=original,
        processed_data=processed,
        input_fingerprint=input_fingerprint,
        preprocess_errors=None,
        preview_data=result,
        errors=errors,
        items=items,
        item=None if many else item_state,
        created_at=now,
        expires_at=None if ttl is None else now + ttl,
        conversions=metrics.fields_converted,
    )
    return Preview(schema, store.put(state), store)


def _resolve_preview(
    preview: Preview | _PreviewState | str,
    store: PreviewStore | None,
    *,
    on_expired: str,
) -> tuple[_PreviewState, PreviewStore, bool]:
    if isinstance(preview, Preview):
        return preview._state, preview._store, preview._store.is_expired(preview._state)
    if isinstance(preview, _PreviewState):
        active_store = default_preview_store if store is None else store
        return preview, active_store, active_store.is_expired(preview)
    if isinstance(preview, str):
        active_store = default_preview_store if store is None else store
        state = active_store.get(preview, on_expired=on_expired)
        if state is None:
            raise PreviewNotFound(f"No preview state found for token {preview!r}.")
        return state, active_store, active_store.is_expired(state)
    raise TypeError("preview must be a Preview, preview token, or preview state")


def _normalize_indices(
    indices: typing.Iterable[int] | int | None, length: int
) -> list[int]:
    if indices is None:
        return list(range(length))
    if isinstance(indices, bool):
        raise TypeError("indices must be an integer or an iterable of integers")
    if isinstance(indices, int):
        requested = [indices]
    else:
        requested = list(indices)
    selected: list[int] = []
    seen: set[int] = set()
    for index in requested:
        if isinstance(index, bool) or not isinstance(index, int):
            raise TypeError("indices must contain integers")
        if index < 0:
            index += length
        if index < 0 or index >= length:
            raise IndexError(f"Preview commit index out of range: {index}")
        if index not in seen:
            seen.add(index)
            selected.append(index)
    return selected


def commit(
    schema: Schema,
    data: typing.Any = None,
    *,
    preview: Preview | _PreviewState | str,
    many: bool | None = None,
    partial: typing.Any = None,
    unknown: str | None = None,
    indices: typing.Iterable[int] | int | None = None,
    on_expired: str = "raise",
    return_metrics: bool = False,
    store: PreviewStore | None = None,
    copy_input: bool = True,
) -> typing.Any:
    """Commit a preview, reusing cached results for unchanged input.

    ``@post_load`` hooks run once during commit and never during preview.  When
    ``indices`` is supplied with ``many=True``, only those input rows are
    loaded and returned; unrelated rows are not recomputed.

    Expired previews raise :class:`PreviewExpired` by default.  Pass
    ``on_expired="recompute"`` to treat the policy as a cache miss and load the
    current data from scratch.
    """
    if on_expired not in ("raise", "recompute"):
        raise ValueError("on_expired must be 'raise' or 'recompute'")
    state, active_store, expired = _resolve_preview(
        preview, store, on_expired=on_expired
    )
    if expired and on_expired == "raise":
        raise PreviewExpired(f"Preview {state.token!r} has expired.")

    if many is None:
        many = state.many
    if partial is None:
        partial = state.partial
    if unknown is None:
        unknown = state.unknown
    many, partial, unknown = _normalize_options(
        schema, many=many, partial=partial, unknown=unknown
    )

    signature = _schema_signature(
        schema, many=many, partial=partial, unknown=unknown
    )
    if signature != state.schema_signature:
        raise PreviewMismatch(
            "The preview was created with a different schema configuration."
        )

    if data is None:
        data = state.original_data
        copy_input = False

    raw_data = _copy(data) if copy_input else data
    input_fingerprint = _freeze(raw_data)
    reuse_preprocessed = (
        not expired
        and input_fingerprint == state.input_fingerprint
        and (state.processed_data is not None or state.preprocess_errors is not None)
    )
    if reuse_preprocessed:
        original = _copy(state.original_data)
        processed = (
            None if state.processed_data is None else _copy(state.processed_data)
        )
        pre_errors = state.preprocess_errors
    else:
        original, processed, pre_errors = _prepare(
            schema,
            raw_data,
            many=many,
            partial=partial,
            unknown=unknown,
            copy_input=False,
        )
    if pre_errors is not None:
        error = ValidationError(pre_errors, data=data, valid_data=None)
        schema.handle_error(error, data, many=many, partial=partial)
        raise error

    validators = _validators_by_field(schema)
    metrics = CommitMetrics(
        preview_conversions=state.conversions,
        expired=expired,
        recomputed_from_expired=bool(expired),
    )
    previous_items = None if expired else state.items
    previous_item = None if expired else state.item

    if many:
        if not is_sequence_but_not_string(processed):
            processed_items = []
            original_items = []
            selected = []
            previous_items = []
            metrics.items_total = 0
            metrics.items_selected = 0
            result = []
            selected_original = []
            original_result = original
            errors: dict[typing.Any, typing.Any] = {
                SCHEMA: [schema.error_messages["type"]]
            }
            collection_field_errors = True
        else:
            processed_items = list(processed)
            if is_sequence_but_not_string(original):
                original_items = original
            else:
                original_items = processed_items
            selected = _normalize_indices(indices, len(processed_items))
            metrics.items_total = len(processed_items)
            metrics.items_selected = len(selected)
            if previous_items is None:
                previous_items = [None] * len(processed_items)
            elif len(previous_items) < len(processed_items):
                previous_items = list(previous_items) + [None] * (
                    len(processed_items) - len(previous_items)
                )

            loaded: list[tuple[int, typing.Any, _ItemState]] = []
            for index in selected:
                processed_item = processed_items[index]
                original_item = (
                    original_items[index]
                    if index < len(original_items)
                    else processed_item
                )
                item_state = _load_item(
                    schema,
                    processed_item,
                    original_item,
                    many=many,
                    partial=partial,
                    unknown=unknown,
                    previous=previous_items[index],
                    metrics=metrics,
                    validators=validators,
                    run_schema_validators=False,
                )
                previous_items[index] = item_state
                loaded.append((index, original_item, item_state))

            global_field_errors = any(
                state.field_errors_present for _, _, state in loaded
            )
            result = []
            selected_original = []
            errors: dict[typing.Any, typing.Any] = {}
            for index, original_item, item_state in loaded:
                _apply_item_schema_validators(
                    schema,
                    item_state,
                    original_item,
                    many=many,
                    partial=partial,
                    unknown=unknown,
                    field_errors=global_field_errors,
                )
                result.append(_copy(item_state.value))
                selected_original.append(original_item)
                if item_state.errors:
                    # Errors always use the current row index, never an index
                    # from an earlier preview.
                    errors = _merge_item_errors(
                        errors,
                        index,
                        item_state.errors,
                        index_errors=schema.opts.index_errors,
                    )
            collection_field_errors = global_field_errors
            original_result = selected_original

        collection_errors = ErrorStore()
        if schema._hooks["validates_schema"]:
            _invoke_collection_schema_validators(
                schema,
                result,
                original_result,
                many=many,
                partial=partial,
                unknown=unknown,
                field_errors=collection_field_errors,
                error_store=collection_errors,
            )
        if collection_errors.errors:
            errors = merge_errors(_copy(errors), collection_errors.errors)
        if not expired:
            state.items = previous_items
    else:
        if indices is not None:
            raise ValueError("indices is only valid when many=True")
        metrics.items_total = 1
        metrics.items_selected = 1
        item_state = _load_item(
            schema,
            processed,
            original,
            many=many,
            partial=partial,
            unknown=unknown,
            previous=previous_item,
            metrics=metrics,
            validators=validators,
        )
        result = _copy(item_state.value)
        errors = item_state.errors
        original_result = original
        collection_field_errors = item_state.field_errors_present

        collection_errors = ErrorStore()
        if schema._hooks["validates_schema"]:
            _invoke_collection_schema_validators(
                schema,
                result,
                original_result,
                many=many,
                partial=partial,
                unknown=unknown,
                field_errors=collection_field_errors,
                error_store=collection_errors,
            )
        if collection_errors.errors:
            errors = merge_errors(_copy(errors), collection_errors.errors)
        if not expired:
            state.item = item_state

    with state.lock:
        state.commit_count += 1
        state.last_metrics = metrics

    if errors:
        error = ValidationError(errors, data=data, valid_data=result)
        schema.handle_error(error, data, many=many, partial=partial)
        raise error

    if schema._hooks["post_load"]:
        try:
            result = schema._invoke_load_processors(
                "post_load",
                result,
                many=many,
                original_data=original_result,
                partial=partial,
                unknown=unknown,
            )
        except ValidationError as error:
            validation_error = ValidationError(
                error.normalized_messages(), data=data, valid_data=result
            )
            schema.handle_error(validation_error, data, many=many, partial=partial)
            raise validation_error from error

    return (result, metrics) if return_metrics else result
