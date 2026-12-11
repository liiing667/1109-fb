"""
Module containing all code related to json schema validation.
"""

import contextlib
import io
import json
import os
import typing as t
import urllib.parse
import urllib.request
from collections.abc import Mapping, Sequence
from copy import deepcopy

import requests
import yaml
from jsonschema import Draft4Validator
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT4

from .utils import deep_get


class ExtendedSafeLoader(yaml.SafeLoader):
    """Extends the yaml SafeLoader to coerce all keys to string so the result is valid json."""

    def __init__(self, stream):
        self.original_construct_mapping = self.construct_mapping
        self.construct_mapping = self.extended_construct_mapping
        super().__init__(stream)

    def extended_construct_mapping(self, node, deep=False):
        data = self.original_construct_mapping(node, deep)
        return {str(key): data[key] for key in data}


class FileHandler:
    """Handler to resolve file refs."""

    def __call__(self, uri):
        filepath = self._uri_to_path(uri)
        with open(filepath) as fh:
            return yaml.load(fh, ExtendedSafeLoader)

    @staticmethod
    def _uri_to_path(uri):
        parsed = urllib.parse.urlparse(uri)
        host = "{0}{0}{mnt}{0}".format(os.path.sep, mnt=parsed.netloc)
        return os.path.abspath(
            os.path.join(host, urllib.request.url2pathname(parsed.path))
        )


class URLHandler:
    """Handler to resolve url refs."""

    def __call__(self, uri):
        response = requests.get(uri)
        response.raise_for_status()

        data = io.StringIO(response.text)
        with contextlib.closing(data) as fh:
            return yaml.load(fh, ExtendedSafeLoader)


def resource_from_spec(spec: t.Dict[str, t.Any]) -> Resource:
    """Create a `referencing.Resource` from a schema specification."""
    return Resource.from_contents(spec, default_specification=DRAFT4)


def retrieve(uri: str) -> Resource:
    """Retrieve a resource from a URI.

    This function is passed to the `referencing.Registry`,
    which calls it whenever a URI not present in the registry is accessed."""
    parsed = urllib.parse.urlsplit(uri)
    if parsed.scheme in ("http", "https"):
        content = URLHandler()(uri)
    elif parsed.scheme in ("file", ""):
        content = FileHandler()(uri)
    else:  # pragma: no cover
        # Default branch from jsonschema.RefResolver.resolve_remote()
        # for backwards compatibility.
        with urllib.request.urlopen(uri) as url:
            content = json.loads(url.read().decode("utf-8"))
    return resource_from_spec(content)


def resolve_refs(spec, store=None, base_uri=""):
    """
    Resolve JSON references like {"$ref": <some URI>} in a spec.
    Optionally takes a store, which is a mapping from reference URLs to a
    dereferenced objects. Prepopulating the store can avoid network calls.
    """
    spec = deepcopy(spec)
    store = store or {}
    registry = Registry(retrieve=retrieve).with_resources(
        (
            (base_uri, resource_from_spec(spec)),
            *((key, resource_from_spec(value)) for key, value in store.items()),
        )
    )

    def _do_resolve(node, resolver):
        if isinstance(node, Mapping) and "$ref" in node:
            path = node["$ref"][2:].split("/")
            try:
                # resolve known references
                retrieved = deep_get(spec, path)
                node.update(retrieved)
                if isinstance(retrieved, Mapping) and "$ref" in retrieved:
                    node = _do_resolve(node, resolver)
                node.pop("$ref", None)
                return node
            except KeyError:
                # resolve external references
                resolved = resolver.lookup(node["$ref"])
                return _do_resolve(resolved.contents, resolved.resolver)
        elif isinstance(node, Mapping):
            for k, v in node.items():
                node[k] = _do_resolve(v, resolver)
        elif isinstance(node, (list, tuple)):
            for i, _ in enumerate(node):
                node[i] = _do_resolve(node[i], resolver)
        return node

    res = _do_resolve(spec, registry.resolver(base_uri))
    return res


def format_error_with_path(exception: ValidationError) -> str:
    """Format a `ValidationError` with path to error."""
    error_path = ".".join(str(item) for item in exception.path)
    error_path_msg = f" - '{error_path}'" if error_path else ""
    return error_path_msg


def allow_nullable(validation_fn: t.Callable) -> t.Callable:
    """Extend an existing validation function, so it allows nullable values to be null."""

    def nullable_validation_fn(validator, to_validate, instance, schema):
        if instance is None and (
            schema.get("x-nullable") is True or schema.get("nullable")
        ):
            return

        yield from validation_fn(validator, to_validate, instance, schema)

    return nullable_validation_fn


def validate_writeOnly(validator, wo, instance, schema):
    yield ValidationError("Property is write-only")


def _canonical_json_value(value: t.Any) -> t.Tuple[t.Any, ...]:
    """Return a hashable representation matching JSON Schema equality.

    This intentionally treats booleans as distinct from numbers, while ``1``
    and ``1.0`` remain equal, mirroring ``jsonschema``'s ``unbool``/``equal``
    semantics. It lets ``uniqueItems`` run in linear time for arrays of objects
    instead of falling back to pairwise comparisons.
    """
    if value is True:
        return ("boolean", True)
    if value is False:
        return ("boolean", False)
    if value is None:
        return ("null",)
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, (int, float)):
        return ("number", value)
    if isinstance(value, Mapping):
        return (
            "object",
            tuple(
                sorted(
                    (str(key), _canonical_json_value(item))
                    for key, item in value.items()
                )
            ),
        )
    if isinstance(value, Sequence):
        return ("array", tuple(_canonical_json_value(item) for item in value))
    return ("other", repr(value))


def validate_unique_items(validator, unique, instance, schema):
    """Validate ``uniqueItems`` without quadratic scans for object arrays."""
    if not unique or not validator.is_type(instance, "array"):
        return

    seen: t.Dict[t.Tuple[t.Any, ...], int] = {}
    for index, item in enumerate(instance):
        key = _canonical_json_value(item)
        previous = seen.get(key)
        if previous is not None:
            message = "Array has non-unique elements"
            if len(instance) <= 100:
                rendered = f"{instance!r} has non-unique elements"
                if len(rendered) <= 512:
                    message = rendered
            error = ValidationError(message)
            error.duplicate_indexes = (previous, index)
            yield error
            return
        seen[key] = index


NullableTypeValidator = allow_nullable(Draft4Validator.VALIDATORS["type"])
NullableEnumValidator = allow_nullable(Draft4Validator.VALIDATORS["enum"])

Draft4RequestValidator = extend(
    Draft4Validator,
    {
        "type": NullableTypeValidator,
        "enum": NullableEnumValidator,
        "uniqueItems": validate_unique_items,
    },
)

Draft4ResponseValidator = extend(
    Draft4Validator,
    {
        "type": NullableTypeValidator,
        "enum": NullableEnumValidator,
        "writeOnly": validate_writeOnly,
        "x-writeOnly": validate_writeOnly,
    },
)
