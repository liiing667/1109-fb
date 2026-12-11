"""Unit tests for the version-specific OpenAPI schema conversion helpers.

These tests cover the pure transformation layer that turns OpenAPI 3.1 /
JSON Schema 2020-12 fragments into OpenAPI 3.0 schema objects without
depending on Flask, marshmallow or Pydantic being importable.
"""

from apiflask.openapi_schema import (
    convert_schema_to_openapi_30,
    extract_definitions,
    is_openapi_30,
    rewrite_local_refs,
)


def test_is_openapi_30_detection():
    assert is_openapi_30('3.0.0')
    assert is_openapi_30('3.0.3')
    assert not is_openapi_30('3.1.0')


def test_nullable_type_array_becomes_nullable_keyword():
    schema = {'type': ['string', 'null']}
    assert convert_schema_to_openapi_30(schema) == {
        'type': 'string',
        'nullable': True,
    }
    # the input must stay untouched so repeated exports start identical
    assert schema == {'type': ['string', 'null']}


def test_nullable_union_keeps_non_null_members():
    schema = {
        'oneOf': [{'type': 'string'}, {'type': 'integer'}, {'type': 'null'}]
    }
    assert convert_schema_to_openapi_30(schema) == {
        'oneOf': [{'type': 'string'}, {'type': 'integer'}],
        'nullable': True,
    }

    schema = {'anyOf': [{'type': 'string'}, {'type': 'null'}]}
    assert convert_schema_to_openapi_30(schema) == {
        'type': 'string',
        'nullable': True,
    }


def test_multiple_primitive_types_split_into_oneof():
    schema = {'type': ['string', 'integer', 'null']}
    converted = convert_schema_to_openapi_30(schema)
    assert converted['nullable'] is True
    assert 'type' not in converted
    assert {'type': 'string'} in converted['oneOf']
    assert {'type': 'integer'} in converted['oneOf']


def test_nullable_conversion_recurses_into_nested_structures():
    schema = {
        'type': 'object',
        'properties': {
            'note': {'type': ['string', 'null']},
            'items': {
                'type': 'array',
                'items': {'type': ['number', 'null']},
            },
        },
    }
    converted = convert_schema_to_openapi_30(schema)
    assert converted['properties']['note'] == {'type': 'string', 'nullable': True}
    assert converted['properties']['items']['items'] == {
        'type': 'number',
        'nullable': True,
    }


def test_const_and_numeric_exclusive_bounds_convert_to_draft05():
    assert convert_schema_to_openapi_30({'const': 'fixed'}) == {
        'enum': ['fixed']
    }
    converted = convert_schema_to_openapi_30(
        {'type': 'integer', 'exclusiveMinimum': 0}
    )
    assert converted == {
        'type': 'integer',
        'minimum': 0,
        'exclusiveMinimum': True,
    }


def test_unsupported_31_keywords_are_dropped():
    schema = {
        'type': 'object',
        '$defs': {},
        'unevaluatedProperties': False,
        'prefixItems': [],
        'properties': {'ok': {'type': 'boolean'}},
    }
    converted = convert_schema_to_openapi_30(schema)
    assert '$defs' not in converted
    assert 'unevaluatedProperties' not in converted
    assert 'prefixItems' not in converted
    assert converted['properties']['ok'] == {'type': 'boolean'}


def test_recursive_schema_terminates_and_preserves_cycle():
    node: dict = {'type': 'object', 'properties': {}}
    node['properties']['child'] = node
    node['properties']['name'] = {'type': ['string', 'null']}

    converted = convert_schema_to_openapi_30(node)
    assert converted['properties']['child'] is converted
    assert converted['properties']['name'] == {
        'type': 'string',
        'nullable': True,
    }


def test_defaults_and_examples_survive_conversion():
    schema = {
        'type': 'object',
        'properties': {
            'status': {
                'type': 'string',
                'default': 'active',
                'examples': ['active', 'inactive'],
            }
        },
    }
    converted = convert_schema_to_openapi_30(schema)
    assert converted['properties']['status'] == schema['properties']['status']


def test_extract_definitions_does_not_mutate_input():
    schema = {
        '$defs': {'Node': {'type': 'object'}},
        'properties': {'node': {'$ref': '#/$defs/Node'}},
    }
    main, definitions = extract_definitions(schema)
    assert '$defs' in schema
    assert '$defs' not in main
    assert definitions == {'Node': {'type': 'object'}}


def test_rewrite_local_refs_resolves_recursive_refs():
    definitions = {
        'Node': {'properties': {'next': {'$ref': '#/$defs/Node'}}}
    }
    main = {'properties': {'node': {'$ref': '#/$defs/Node'}}}
    ref_map = {'#/$defs/Node': '#/components/schemas/Parent.Node'}

    rewrite_local_refs(main, ref_map)
    rewrite_local_refs(definitions, ref_map)

    assert main['properties']['node']['$ref'] == '#/components/schemas/Parent.Node'
    assert (
        definitions['Node']['properties']['next']['$ref']
        == '#/components/schemas/Parent.Node'
    )
