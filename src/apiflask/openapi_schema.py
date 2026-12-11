"""Version-specific OpenAPI Schema Object conversion helpers.

The schema adapters (marshmallow through apispec, Pydantic through
``model_json_schema``) produce JSON Schema following the OpenAPI 3.1 /
JSON Schema 2020-12 dialect. Offline clients generated against
OpenAPI 3.0 cannot express every 3.1 construct directly, so the
document has to be normalized before it is handed to them:

- ``type: ["string", "null"]`` becomes
  ``type: "string", nullable: true``.
- ``oneOf`` / ``anyOf`` unions with a ``null`` member become nullable
  unions without that ``null`` member.
- ``$defs`` are hoisted to ``components/schemas`` and every local
  ``$ref`` is rewritten to point at the component.

Every helper here works on deep copies and never mutates the schema
it receives, which keeps repeated spec exports independent of the
export order and of previously generated documents.

*Version added: 3.2.0*
"""

from __future__ import annotations

import copy
import typing as t

# OpenAPI 3.0 only allows a single primitive type, so the JSON Schema 2020-12
# types that have no 3.0 representation are dropped.
_UNSUPPORTED_OPENAPI_30_TYPES = frozenset(['null'])

# Keywords introduced by JSON Schema drafts newer than the draft-05 dialect
# embedded in OpenAPI 3.0. Keeping them would produce documents that fail
# strict OpenAPI 3.0 validators and confuse legacy code generators.
_OPENAPI_30_DROPPED_KEYWORDS = frozenset(
    [
        '$defs',
        '$schema',
        'unevaluatedProperties',
        'unevaluatedItems',
        'contentEncoding',
        'contentMediaType',
        'contentSchema',
        'prefixItems',
        'dependentRequired',
        'dependentSchemas',
        'contains',
        'minContains',
        'maxContains',
        'patternProperties',
        'propertyNames',
        'if',
        'then',
        'else',
    ]
)


def is_openapi_30(openapi_version: str) -> bool:
    """Tell whether the given version follows the OpenAPI 3.0 dialect.

    Arguments:
        openapi_version: The configured OpenAPI version, e.g. ``'3.0.3'``.

    *Version added: 3.2.0*
    """
    return openapi_version.startswith('3.0.')


def convert_schema_to_openapi_30(
    schema: t.Any, *, _seen: dict[int, dict[str, t.Any]] | None = None
) -> t.Any:
    """Recursively convert an OpenAPI 3.1 JSON Schema into an OpenAPI 3.0 one.

    The input is never modified; a converted deep copy is returned. The
    conversion handles nullable types and unions, ``const`` values, and the
    numeric ``exclusiveMinimum`` / ``exclusiveMaximum`` booleans used by
    draft-05. Circular references are preserved through a memo keyed on the
    object id, so recursive models terminate instead of recursing forever.

    Arguments:
        schema: A JSON Schema node (dict, list, or primitive).

    *Version added: 3.2.0*
    """
    if isinstance(schema, list):
        return [convert_schema_to_openapi_30(item, _seen=_seen) for item in schema]
    if not isinstance(schema, dict):
        return schema

    if _seen is None:
        _seen = {}
    schema_id = id(schema)
    if schema_id in _seen:
        return _seen[schema_id]

    converted: dict[str, t.Any] = {}
    _seen[schema_id] = converted

    for key, value in schema.items():
        if key in _OPENAPI_30_DROPPED_KEYWORDS:
            continue
        if key in ('exclusiveMinimum', 'exclusiveMaximum') and isinstance(value, (int, float)):
            # OpenAPI 3.1 / draft 2020-12 encode the exclusive bound directly
            # as a number (e.g. exclusiveMinimum: 0). OpenAPI 3.0 / draft-05
            # instead pairs the boolean keyword with the plain bound.
            bound_key = 'minimum' if key == 'exclusiveMinimum' else 'maximum'
            converted[bound_key] = value
            converted[key] = True
            continue
        converted[key] = convert_schema_to_openapi_30(value, _seen=_seen)

    _convert_nullable_types(converted)
    _convert_nullable_composition(converted, 'oneOf', _seen)
    _convert_nullable_composition(converted, 'anyOf', _seen)
    _convert_const(converted)
    return converted


def _convert_nullable_types(schema: dict[str, t.Any]) -> None:
    """Rewrite ``type`` arrays containing ``null`` for OpenAPI 3.0."""
    raw_type = schema.get('type')
    if not isinstance(raw_type, list):
        return

    non_null_types = [item for item in raw_type if item not in _UNSUPPORTED_OPENAPI_30_TYPES]
    if len(non_null_types) == len(raw_type):
        return

    if len(non_null_types) == 1:
        # {"type": ["string", "null"]} -> {"type": "string", "nullable": true}
        schema['type'] = non_null_types[0]
        schema['nullable'] = True
    elif len(non_null_types) > 1:
        # OpenAPI 3.0 cannot type a value twice, so split the variants.
        schema.pop('type', None)
        schema['oneOf'] = [{'type': item} for item in non_null_types]
        schema['nullable'] = True
    else:
        # {"type": ["null"]} has no non-null counterpart in OpenAPI 3.0.
        schema.pop('type', None)
        schema['nullable'] = True


def _convert_nullable_composition(
    schema: dict[str, t.Any], keyword: str, seen: dict[int, dict[str, t.Any]]
) -> None:
    """Mark unions nullable when one of their members is the ``null`` type."""
    members = schema.get(keyword)
    if not isinstance(members, list):
        return

    nullable = False
    remaining: list[dict[str, t.Any]] = []
    for member in members:
        if isinstance(member, dict) and member.get('type') == 'null':
            nullable = True
            continue
        remaining.append(convert_schema_to_openapi_30(member, _seen=seen))

    if nullable:
        schema['nullable'] = True
        if len(remaining) == 1 and 'type' in remaining[0] and '$ref' not in remaining[0]:
            # A nullable single primitive (Pydantic renders it as
            # ``anyOf: [{type}, {type: null}]``) collapses to the classic
            # OpenAPI 3.0 ``{type, nullable: true}`` shape, which is the form
            # legacy code generators understand best.
            schema.pop(keyword, None)
            schema.update(remaining[0])
        else:
            schema[keyword] = remaining


def _convert_const(schema: dict[str, t.Any]) -> None:
    """OpenAPI 3.0 has no ``const`` keyword; express it as a single enum."""
    if 'const' in schema:
        schema['enum'] = [schema.pop('const')]


def rewrite_local_refs(
    node: t.Any,
    ref_map: dict[str, str],
    *,
    _seen: set[int] | None = None,
) -> t.Any:
    """Rewrite local ``$ref`` values in place using ``ref_map``.

    Only refs whose target appears in ``ref_map`` are touched, so external
    references pass through unchanged. The traversal is cycle-safe for
    recursive schemas.

    Arguments:
        node: The schema node to walk.
        ref_map: Mapping from the original local ref to the component ref.

    *Version added: 3.2.0*
    """
    if _seen is None:
        _seen = set()
    if isinstance(node, dict):
        node_id = id(node)
        if node_id in _seen:
            return node
        _seen.add(node_id)
        ref = node.get('$ref')
        if isinstance(ref, str) and ref in ref_map:
            node['$ref'] = ref_map[ref]
        for value in node.values():
            rewrite_local_refs(value, ref_map, _seen=_seen)
    elif isinstance(node, list):
        for item in node:
            rewrite_local_refs(item, ref_map, _seen=_seen)
    return node


def extract_definitions(
    schema_dict: dict[str, t.Any],
) -> tuple[dict[str, t.Any], dict[str, dict[str, t.Any]]]:
    """Hoist ``$defs`` out of a schema without mutating the input.

    Returns a tuple of ``(schema_without_defs, definitions)`` where
    ``definitions`` maps each def name to a deep copy of its schema. The
    original schema and its nested definitions are left untouched so
    repeated exports start from identical inputs.

    *Version added: 3.2.0*
    """
    definitions = {
        name: copy.deepcopy(def_schema)
        for name, def_schema in schema_dict.get('$defs', {}).items()
    }
    if not definitions:
        return schema_dict, {}
    schema_copy = copy.deepcopy(schema_dict)
    schema_copy.pop('$defs', None)
    return schema_copy, definitions
