"""Tests for exporting the same application against two OpenAPI dialects.

The same group of endpoints has to serve two offline clients: one generated
from an OpenAPI 3.1 document (nullable type arrays and JSON Schema unions)
and one generated from an OpenAPI 3.0 document (the ``nullable`` keyword and
``oneOf``/``anyOf`` unions without a ``null`` member). These tests pin down
that both documents validate, match the data the application actually
accepts, and remain stable across repeated exports regardless of order, and
that shared nested models stay bounded in large reference graphs.
"""

from __future__ import annotations

import openapi_spec_validator as osv
import pytest

from apiflask import APIFlask

pydantic = pytest.importorskip('pydantic')
BaseModel = pydantic.BaseModel
Field = pydantic.Field


class Category(BaseModel):
    label: str


class RecursiveNode(BaseModel):
    name: str
    nullable_note: str | None = None
    child: 'RecursiveNode | None' = None
    category: Category | None = None


class CreateNode(BaseModel):
    title: str
    # missing default: the field is required and has no default/example
    priority: int
    # explicit null is allowed, an absent key is allowed, empty string is a
    # regular string value -- the contract must keep all three distinct
    nickname: str | None = None
    # union of concrete types, nullable
    identifier: int | str | None = None
    status: str = Field(default='active', examples=['active', 'inactive'])
    tags: list[str] = Field(default_factory=list)


# resolve the quoted forward reference used by RecursiveNode.child
RecursiveNode.model_rebuild()


def _register_routes(app: APIFlask) -> APIFlask:
    """Attach the shared endpoints to the given application instance."""
    @app.post('/nodes')
    @app.input(CreateNode, location='json')
    @app.output(RecursiveNode, status_code=201)
    def create_node(json_data):
        return RecursiveNode(
            name=json_data['title'],
            nullable_note=json_data.get('nickname'),
            category=Category(label='default'),
        )

    @app.get('/nodes/<int:node_id>')
    @app.output(
        RecursiveNode,
        example={'name': 'node-1', 'nullable_note': None, 'child': None},
    )
    def get_node(node_id):
        return RecursiveNode(
            name=f'node-{node_id}',
            child=RecursiveNode(name='leaf'),
        )

    return app


def _build_app() -> APIFlask:
    return _register_routes(APIFlask(__name__))


@pytest.mark.parametrize('openapi_version', ['3.0.3', '3.1.0'])
def test_each_contract_validates_and_accepts_required_nullable_and_empty(
    app, client, openapi_version
):
    app.config['OPENAPI_VERSION'] = openapi_version
    _register_routes(app)

    rv = client.get('/openapi.json')
    assert rv.status_code == 200
    osv.validate(rv.json)
    spec = rv.get_json()
    assert spec['openapi'] == openapi_version

    create_schema = spec['components']['schemas']['CreateNode']
    nickname = create_schema['properties']['nickname']
    if openapi_version.startswith('3.0.'):
        assert nickname['type'] == 'string'
        assert nickname['nullable'] is True
    else:
        assert nickname['anyOf'] == [{'type': 'string'}, {'type': 'null'}]
        assert nickname['default'] is None

    # required field with no default stays required and has no default key
    assert create_schema['required'] == ['title', 'priority']
    assert 'default' not in create_schema['properties']['priority']

    # default and concrete examples survive both dialects
    assert create_schema['properties']['status']['default'] == 'active'
    assert create_schema['properties']['status']['examples'] == ['active', 'inactive']

    # the concrete response example and schema ref stay attached to the
    # operation response regardless of the target dialect
    response_content = spec['paths']['/nodes/{node_id}']['get']['responses']['200'][
        'content'
    ]['application/json']
    # a self-referencing Pydantic model is rendered as a top-level ref to
    # its hoisted definition component
    assert response_content['schema']['$ref'].startswith('#/components/schemas/RecursiveNode')
    assert response_content['example'] == {
        'name': 'node-1',
        'nullable_note': None,
        'child': None,
    }

    # runtime: missing optional key, explicit null and empty string are
    # distinct inputs and all accepted
    base = {'title': 'root', 'priority': 1}
    for payload in (
        base,
        {**base, 'nickname': None},
        {**base, 'nickname': ''},
    ):
        rv = client.post('/nodes', json=payload)
        assert rv.status_code == 201, payload

    # the required field is still enforced
    rv = client.post('/nodes', json={'title': 'root'})
    assert rv.status_code == 400


def test_union_types_follow_each_dialect():
    app = _build_app()

    app.config['OPENAPI_VERSION'] = '3.1.0'
    spec_31 = app.spec
    osv.validate(spec_31)
    identifier = spec_31['components']['schemas']['CreateNode']['properties']['identifier']
    assert identifier['anyOf'] == [
        {'type': 'integer'},
        {'type': 'string'},
        {'type': 'null'},
    ]

    app.config['OPENAPI_VERSION'] = '3.0.3'
    spec_30 = app.spec
    osv.validate(spec_30)
    identifier = spec_30['components']['schemas']['CreateNode']['properties']['identifier']
    assert identifier['nullable'] is True
    assert 'type' not in identifier
    assert {'type': 'integer'} in identifier['anyOf']
    assert {'type': 'string'} in identifier['anyOf']
    assert all(member.get('type') != 'null' for member in identifier['anyOf'])


def test_recursive_model_refs_resolve_in_both_dialects():
    app = _build_app()

    for openapi_version in ('3.1.0', '3.0.3'):
        app.config['OPENAPI_VERSION'] = openapi_version
        spec = app.spec
        osv.validate(spec)

        defined = {
            f'#/components/schemas/{name}' for name in spec['components']['schemas']
        }
        refs = []

        def collect(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == '$ref':
                        refs.append(value)
                    else:
                        collect(value)
            elif isinstance(node, list):
                for item in node:
                    collect(item)

        collect(spec)
        assert refs
        assert sorted(set(refs) - defined) == []

        # the self-referencing definition is registered under the model's own
        # name without an extra wrapper component
        node_schema = spec['components']['schemas']['RecursiveNode']
        child = node_schema['properties']['child']
        if openapi_version.startswith('3.0.'):
            # nullable recursive reference: null member removed from the
            # union and the nullable keyword marks the remaining $ref
            assert child['nullable'] is True
            assert len(child['anyOf']) == 1
            assert child['anyOf'][0]['$ref'] in defined
            nullable_note = node_schema['properties']['nullable_note']
            assert nullable_note['nullable'] is True
            assert nullable_note['type'] == 'string'
            assert nullable_note['default'] is None
        else:
            # the recursive $ref stays alongside the null union member
            assert any(member.get('$ref') in defined for member in child['anyOf'])
            assert {'type': 'null'} in child['anyOf']


def test_repeated_exports_are_identical_regardless_of_order():
    app = _build_app()

    app.config['OPENAPI_VERSION'] = '3.1.0'
    first_31 = app.spec
    app.config['OPENAPI_VERSION'] = '3.0.3'
    first_30 = app.spec
    # export again in reverse order
    second_30 = app.spec
    app.config['OPENAPI_VERSION'] = '3.1.0'
    second_31 = app.spec

    assert first_31 == second_31
    assert first_30 == second_30
    assert first_31['openapi'] == '3.1.0'
    assert first_30['openapi'] == '3.0.3'
    # a document generated for one dialect never leaks into the other
    def walk_for_nullable_type_arrays(node):
        found = []
        if isinstance(node, dict):
            if isinstance(node.get('type'), list):
                found.append(node['type'])
            for value in node.values():
                found.extend(walk_for_nullable_type_arrays(value))
        elif isinstance(node, list):
            for item in node:
                found.extend(walk_for_nullable_type_arrays(item))
        return found

    assert not walk_for_nullable_type_arrays(first_30)


@pytest.mark.parametrize('openapi_version', ['3.0.3', '3.1.0'])
def test_shared_nested_model_is_registered_once_and_stays_bounded(openapi_version):
    class SharedDetail(BaseModel):
        value: str

    class FirstWrapper(BaseModel):
        detail: SharedDetail

    class SecondWrapper(BaseModel):
        detail: SharedDetail
        peer: FirstWrapper

    app = APIFlask(__name__)
    app.config['OPENAPI_VERSION'] = openapi_version

    @app.post('/first')
    @app.input(FirstWrapper, location='json')
    def first(json_data):
        return {}

    @app.post('/second')
    @app.input(SecondWrapper, location='json')
    def second(json_data):
        return {}

    spec = app.spec
    osv.validate(spec)
    schemas = spec['components']['schemas']

    detail_components = [name for name in schemas if name.endswith('SharedDetail')]
    # shared nested models use the order-independent bare model name
    assert detail_components == ['SharedDetail']

    # both wrappers point at the single shared component
    shared_ref = f'#/components/schemas/{detail_components[0]}'
    assert schemas['FirstWrapper']['properties']['detail'] == {'$ref': shared_ref}
    assert schemas['SecondWrapper']['properties']['detail'] == {'$ref': shared_ref}

    # exporting again must not grow the component table
    component_count_before = len(spec['components']['schemas'])
    assert len(app.spec['components']['schemas']) == component_count_before

    # and a third export for the other dialect keeps the same dedup shape
    other_version = '3.1.0' if openapi_version.startswith('3.0.') else '3.0.3'
    app.config['OPENAPI_VERSION'] = other_version
    other_spec = app.spec
    osv.validate(other_spec)
    other_schemas = other_spec['components']['schemas']
    assert [n for n in other_schemas if n.endswith('SharedDetail')] == detail_components
    assert len(other_schemas) == component_count_before
