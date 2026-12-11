"""Deferred, batched resolution of references to nested objects.

``fields.Nested(..., loader=...)`` accepts either a complete nested object or
a simplified reference (usually a primary key).  References are collected while
a schema is deserialized and resolved once, in a single loader call, after all
fields of the current schema have been read.  This keeps repeated references in
a batch from causing one lookup and one nested validation per row while still
reporting errors at the exact nested position where they occurred.

This module is private API.  The public entry point is
`marshmallow.fields.Nested` with a ``loader`` argument (also available as
`marshmallow.fields.Relationship`).
"""

from __future__ import annotations

import contextvars
import copy
import dataclasses
import typing
from collections.abc import Iterable, Mapping

from marshmallow.error_store import ErrorStore, merge_errors
from marshmallow.exceptions import SCHEMA, ValidationError

if typing.TYPE_CHECKING:
    from marshmallow.fields import Nested


_MISSING = object()
_AMBIGUOUS = object()
_DROP = object()

# A schema load may itself trigger nested schema loads.  Each schema gets its
# own context so a nested schema can flush its own references without seeing
# placeholders created by an enclosing load.
_CONTEXTS: contextvars.ContextVar[tuple[_LoadContext, ...]] = contextvars.ContextVar(
    "marshmallow_reference_contexts", default=()
)
_ROW_INDEX: contextvars.ContextVar[tuple[int | None, ...]] = contextvars.ContextVar(
    "marshmallow_reference_row_index", default=()
)
_CONTAINER_PATH: contextvars.ContextVar[tuple[typing.Any, ...]] = contextvars.ContextVar(
    "marshmallow_reference_container_path", default=()
)


def _freeze(value: typing.Any) -> typing.Hashable:
    """Return a stable, hashable representation of ``value``."""
    if isinstance(value, Mapping):
        return (
            "mapping",
            tuple(
                sorted(
                    ((_freeze(k), _freeze(v)) for k, v in value.items()),
                    key=repr,
                )
            ),
        )
    if isinstance(value, (list, tuple)):
        return ("sequence", tuple(_freeze(item) for item in value))
    if isinstance(value, (set, frozenset)):
        return ("set", tuple(sorted((_freeze(item) for item in value), key=repr)))
    try:
        hash(value)
    except TypeError:
        return ("repr", type(value).__name__, repr(value))
    return ("value", type(value).__name__, value)


def _id_key(value: typing.Any) -> typing.Hashable:
    return _freeze(value)


def _coerce_mapping(
    value: typing.Any, field: Nested | None = None
) -> dict[str, typing.Any]:
    """Coerce a loaded object into a mapping understood by ``Schema.load``."""
    if isinstance(value, Mapping):
        return dict(value)
    if field is not None:
        mapping = {}
        for name, field_obj in field.schema.fields.items():
            attribute = field_obj.attribute or name
            if hasattr(value, attribute):
                key = field_obj.data_key if field_obj.data_key is not None else name
                mapping[key] = getattr(value, attribute)
        if mapping:
            return mapping
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    asdict = getattr(value, "_asdict", None)
    if callable(asdict):
        return dict(asdict())
    if hasattr(value, "__dict__"):
        return {
            key: item
            for key, item in vars(value).items()
            if not key.startswith("_")
        }
    raise TypeError(
        "Reference loaders must return mappings, dataclasses, namedtuples, "
        f"or objects with a __dict__, not {type(value).__name__}."
    )


def _is_reference_value(value: typing.Any) -> bool:
    # Mappings are complete objects.  Other collections are malformed for a
    # single reference.  Strings are valid scalar identifiers.
    return not isinstance(value, Mapping) and not (
        isinstance(value, Iterable)
        and not isinstance(value, (str, bytes, bytearray))
    )


class _Pending:
    """Placeholder stored in the deserialized result until its batch resolves."""

    __slots__ = ("request", "value")

    def __init__(self, request: _Request) -> None:
        self.request = request
        self.value: typing.Any = _MISSING

    def __repr__(self) -> str:
        return f"<pending reference {self.request.raw!r}>"


class _Request:
    __slots__ = (
        "field",
        "raw",
        "is_reference",
        "row_index",
        "path",
        "data_key",
        "partial",
        "postprocess",
        "pending",
        "mapping",
        "error",
        "skipped",
    )

    def __init__(
        self,
        *,
        field: Nested,
        raw: typing.Any,
        is_reference: bool,
        row_index: int | None,
        path: tuple[typing.Any, ...],
        data_key: str,
        partial: typing.Any,
        postprocess: bool,
    ) -> None:
        self.field = field
        self.raw = raw
        self.is_reference = is_reference
        self.row_index = row_index
        self.path = path
        self.data_key = data_key
        self.partial = partial
        self.postprocess = postprocess
        self.pending = _Pending(self)
        self.mapping: dict[str, typing.Any] | None = None
        self.error: typing.Any = None
        self.skipped = False


class _LoadContext:
    __slots__ = ("requests", "errors", "loader_calls", "postprocess")

    def __init__(self, *, postprocess: bool = True) -> None:
        self.requests: list[_Request] = []
        self.errors: dict[typing.Any, typing.Any] = {}
        self.loader_calls: list[tuple[typing.Any, list[typing.Any]]] = []
        self.postprocess = postprocess

    def add(self, request: _Request) -> _Pending:
        self.requests.append(request)
        return request.pending


def _current_context() -> _LoadContext | None:
    stack = _CONTEXTS.get()
    return stack[-1] if stack else None


def begin_load(*, postprocess: bool = True) -> _LoadContext:
    """Start a reference collection scope for one schema load."""
    context = _LoadContext(postprocess=postprocess)
    _CONTEXTS.set((*_CONTEXTS.get(), context))
    return context


def end_load(context: _LoadContext) -> None:
    """Finish the reference scope started by :func:`begin_load`."""
    stack = _CONTEXTS.get()
    if stack and stack[-1] is context:
        _CONTEXTS.set(stack[:-1])


def push_row_index(index: int | None) -> contextvars.Token:
    return _ROW_INDEX.set((*_ROW_INDEX.get(), index))


def pop_row_index(token: contextvars.Token) -> None:
    _ROW_INDEX.reset(token)


def push_container_index(index: typing.Any) -> contextvars.Token:
    return _CONTAINER_PATH.set((*_CONTAINER_PATH.get(), index))


def pop_container_index(token: contextvars.Token) -> None:
    _CONTAINER_PATH.reset(token)


def _current_row_index() -> int | None:
    stack = _ROW_INDEX.get()
    return stack[-1] if stack else None


def _current_path() -> tuple[typing.Any, ...]:
    return _CONTAINER_PATH.get()


def queue(
    field: Nested,
    value: typing.Any,
    *,
    is_reference: bool,
    data_key: str,
    partial: typing.Any = None,
) -> _Pending | typing.Any:
    """Queue a reference/object for the current load.

    When the field is used outside a schema load (for example by calling
    ``field.deserialize`` directly), resolve it immediately so the field keeps
    its normal standalone behavior.
    """
    context = _current_context()
    request = _Request(
        field=field,
        raw=value,
        is_reference=is_reference,
        row_index=_current_row_index(),
        path=_current_path(),
        data_key=data_key,
        partial=partial,
        postprocess=context.postprocess if context is not None else True,
    )
    if context is not None:
        return context.add(request)

    local = _LoadContext()
    local.add(request)
    resolve(local, request.pending, ErrorStore())
    if request.error is not None:
        raise ValidationError(request.error)
    if request.pending.value is _MISSING:
        return None
    return request.pending.value


def add_error(
    field: Nested,
    messages: typing.Any,
    *,
    data_key: str,
    row_index: int | None = None,
    path: tuple[typing.Any, ...] = (),
) -> None:
    """Record a field error without a pending value."""
    context = _current_context()
    request = _Request(
        field=field,
        raw=None,
        is_reference=False,
        row_index=_current_row_index() if row_index is None else row_index,
        path=_current_path() if not path else path,
        data_key=data_key,
        partial=None,
        postprocess=context.postprocess if context is not None else True,
    )
    request.error = messages
    request.skipped = True
    if context is None:
        raise ValidationError(messages)
    context.requests.append(request)


def _row_has_unrelated_error(
    error_store: ErrorStore, request: _Request
) -> bool:
    errors = error_store.errors
    if request.row_index is None:
        return any(key not in (request.data_key, SCHEMA) for key in errors)
    row_errors = errors.get(request.row_index)
    if not isinstance(row_errors, Mapping):
        return False
    return any(key != request.data_key for key in row_errors)


def _invoke_loader(loader: typing.Any, ids: list[typing.Any]) -> typing.Any:
    load_many = getattr(loader, "load_many", None)
    if callable(load_many):
        return load_many(ids)
    batch_load = getattr(loader, "batch_load", None)
    if callable(batch_load):
        return batch_load(ids)
    if isinstance(loader, Mapping):
        # Return the mapping as-is so the identifier lookup can apply the same
        # string/number fallback used for callable loaders.
        return loader
    if callable(loader):
        return loader(ids)
    load = getattr(loader, "load", None)
    if callable(load):
        return {identifier: load(identifier) for identifier in ids}
    raise TypeError(
        "A reference loader must be callable, be a mapping, or provide "
        "load_many, batch_load, or load."
    )


def _candidate(field: Nested, value: typing.Any) -> typing.Any:
    if value is None:
        return _MISSING
    if isinstance(value, Iterable) and not isinstance(
        value, (str, bytes, bytearray, Mapping)
    ):
        candidates = list(value)
        if not candidates:
            return _MISSING
        if len(candidates) > 1:
            frozen = {_freeze(candidate) for candidate in candidates}
            if len(frozen) == 1:
                return _coerce_mapping(candidates[0], field)
            return _AMBIGUOUS
        value = candidates[0]
    try:
        return _coerce_mapping(value, field)
    except TypeError:
        # Primitive loader results are not valid nested objects.
        return _MISSING


def _normalize_loader_result(
    field: Nested, result: typing.Any
) -> dict[typing.Hashable, typing.Any]:
    normalized: dict[typing.Hashable, typing.Any] = {}
    if result is None:
        return normalized
    if isinstance(result, Mapping):
        for identifier, value in result.items():
            key = _id_key(identifier)
            candidate = _candidate(field, value)
            if key in normalized and normalized[key] != _AMBIGUOUS:
                if normalized[key] != candidate:
                    normalized[key] = _AMBIGUOUS
            else:
                normalized[key] = candidate
        return normalized
    if isinstance(result, Iterable) and not isinstance(
        result, (str, bytes, bytearray)
    ):
        for value in result:
            try:
                mapping = _coerce_mapping(value, field)
            except TypeError:
                continue
            identifier = field._reference_identifier(mapping)
            if identifier is _MISSING:
                continue
            key = _id_key(identifier)
            if key in normalized and normalized[key] != mapping:
                normalized[key] = _AMBIGUOUS
            else:
                normalized[key] = mapping
        return normalized
    raise TypeError(
        "Reference loaders must return a mapping of identifiers to objects or "
        "an iterable of objects."
    )


def _lookup(
    normalized: dict[typing.Hashable, typing.Any],
    identifier: typing.Any,
) -> typing.Any:
    exact = normalized.get(_id_key(identifier), _MISSING)
    if exact is not _MISSING:
        return exact
    # Form input commonly supplies "42" while the loader keys by the integer
    # 42 (or vice versa).  Only use the string fallback when it is unique.
    string_key = str(identifier)
    matches = [
        value
        for key, value in normalized.items()
        if len(key) == 3 and str(key[2]) == string_key
    ]
    if not matches:
        return _MISSING
    frozen = {_freeze(match) for match in matches}
    if len(frozen) > 1:
        return _AMBIGUOUS
    return matches[0]


def _loader_error(field: Nested, error: Exception) -> typing.Any:
    if isinstance(error, ValidationError):
        return error.messages
    return field.make_error("loader_error", error=str(error)).messages


def _record_error(context: _LoadContext, request: _Request) -> None:
    messages = request.error
    for index in reversed(request.path):
        messages = {index: messages}
    messages = {request.data_key: messages}
    if request.row_index is not None:
        messages = {request.row_index: messages}
    context.errors = merge_errors(context.errors, messages)


def _replace_placeholders(value: typing.Any) -> typing.Any:
    if isinstance(value, _Pending):
        if value.request.error is not None or value.request.skipped:
            return _DROP
        if value.value is _MISSING:
            return _DROP
        return value.value
    if isinstance(value, list):
        result = []
        for item in value:
            replacement = _replace_placeholders(item)
            result.append(None if replacement is _DROP else replacement)
        return result
    if isinstance(value, tuple):
        result = []
        for item in value:
            replacement = _replace_placeholders(item)
            result.append(None if replacement is _DROP else replacement)
        return tuple(result)
    if isinstance(value, dict):
        for key, item in list(value.items()):
            replacement = _replace_placeholders(item)
            if replacement is _DROP:
                del value[key]
            else:
                value[key] = replacement
        return value
    return value


def resolve(
    context: _LoadContext,
    result: typing.Any,
    error_store: ErrorStore,
) -> None:
    """Resolve every queued reference for ``context`` and attach errors."""
    if not context.requests:
        return

    active: list[_Request] = []
    for request in context.requests:
        if request.error is not None:
            _record_error(context, request)
            continue
        if _row_has_unrelated_error(error_store, request):
            request.skipped = True
            continue
        active.append(request)

    # Group simplified references by loader.  One loader call handles all
    # identifiers collected by this schema load (and all fields sharing it).
    groups: dict[typing.Any, list[_Request]] = {}
    for request in active:
        if not request.is_reference:
            continue
        field = request.field
        batch_key = (id(field.loader), id(field))
        if not field.batch:
            batch_key = (*batch_key, id(request))
        groups.setdefault(batch_key, []).append(request)

    for group in groups.values():
        field = group[0].field
        identifiers: list[typing.Any] = []
        seen: set[typing.Hashable] = set()
        for request in group:
            key = _id_key(request.raw)
            if key not in seen:
                seen.add(key)
                identifiers.append(request.raw)
        try:
            loaded = _invoke_loader(field.loader, identifiers)
            normalized = _normalize_loader_result(field, loaded)
        except Exception as error:  # noqa: BLE001
            message = _loader_error(field, error)
            context.loader_calls.append((field.loader, identifiers))
            for request in group:
                request.error = message
            continue
        context.loader_calls.append((field.loader, identifiers))
        for request in group:
            candidate = _lookup(normalized, request.raw)
            if candidate is _MISSING:
                request.error = field.make_error(
                    "not_found", reference=request.raw
                ).messages
            elif candidate is _AMBIGUOUS:
                request.error = field.make_error(
                    "ambiguous", reference=request.raw
                ).messages
            else:
                request.mapping = candidate

    # Detect conflicting meanings for the same identifier across the batch.
    by_field_and_id: dict[
        tuple[int, typing.Hashable], list[_Request]
    ] = {}
    for request in active:
        if request.error is not None:
            continue
        mapping = request.mapping
        if mapping is None and not request.is_reference:
            try:
                mapping = request.mapping = _coerce_mapping(
                    request.raw, request.field
                )
            except TypeError:
                request.error = request.field.make_error("type").messages
                continue
        if mapping is None:
            continue
        identifier = request.field._reference_identifier(mapping)
        if identifier is _MISSING:
            continue
        key = (id(request.field), _id_key(identifier))
        by_field_and_id.setdefault(key, []).append(request)

    for requests in by_field_and_id.values():
        if requests[0].field.strict and len(
            {_freeze(request.mapping) for request in requests}
        ) > 1:
            for request in requests:
                request.error = request.field.make_error(
                    "conflict",
                    reference=request.field._reference_identifier(request.mapping),
                ).messages

    # Validate each unique full object exactly once.  Duplicate references in
    # the same batch reuse that validated value, which is what keeps a large
    # batch from re-running nested validators and post_load hooks per row.
    cache: dict[
        tuple[int, typing.Hashable, typing.Hashable], tuple[typing.Any, typing.Any]
    ] = {}
    for request in active:
        if request.error is not None:
            continue
        mapping = request.mapping
        if mapping is None:
            try:
                mapping = request.mapping = _coerce_mapping(
                    request.raw, request.field
                )
            except TypeError:
                request.error = request.field.make_error("type").messages
                continue
        cache_key = (
            id(request.field),
            _freeze(mapping),
            _freeze(request.partial),
        )
        if cache_key not in cache:
            cache[cache_key] = _validate_mapping(
                request.field,
                mapping,
                request.partial,
                request.postprocess,
            )
        value, error = cache[cache_key]
        if error is not None:
            request.error = error
        else:
            try:
                request.pending.value = copy.deepcopy(value)
            except Exception:  # noqa: BLE001
                # A custom post_load hook may return an object that cannot be
                # deep-copied. Reusing it is preferable to failing the load.
                request.pending.value = value

    for request in context.requests:
        if request.error is not None:
            _record_error(context, request)

    error_store.errors = merge_errors(error_store.errors, context.errors)
    _replace_placeholders(result)


def _validate_mapping(
    field: Nested,
    mapping: dict[str, typing.Any],
    partial: typing.Any,
    postprocess: bool,
) -> tuple[typing.Any, typing.Any]:
    try:
        # A relationship's ``many`` describes the field value (a collection of
        # references), so each individual object is loaded as a single nested
        # object even when the field itself is ``many=True``.
        if postprocess:
            value = field.schema.load(
                mapping,
                many=False,
                unknown=field.unknown,
                partial=partial,
            )
        else:
            value = field.schema._do_load(  # noqa: SLF001
                mapping,
                many=False,
                unknown=field.unknown,
                partial=partial,
                postprocess=False,
            )
    except ValidationError as error:
        return None, error.messages
    try:
        field._validate(value)
        for func in field.post_load:
            value = func(value)
    except ValidationError as error:
        return None, error.messages
    return value, None
