"""Regression coverage for versioned ``Disclosure`` form definitions.

The scenario exercises two independently defined models that share the same
class name.  A long-lived request can retain the first class while a module
is reloaded with a second version.  JSON Schema rendering, validation and
serialization receipts must continue to use the identity of the retained
class rather than mixing descriptions and ``$ref`` targets from the new
definition.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import secrets
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pydantic_core import SchemaValidator

from pydantic import BaseModel, ValidationError, create_model
from pydantic.json_schema import GenerateJsonSchema
from pydantic.plugin import _loader as plugin_loader
from pydantic.plugin._schema_validator import PluggableSchemaValidator


_OLD_SOURCE = '''
from typing import Optional

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    code: str = Field(description="OLD evidence code description")
    note: str = Field(default="old-note", description="OLD evidence note")


class Disclosure(BaseModel):
    title: str = Field(description="OLD Disclosure title description")
    evidence: Evidence = Field(description="OLD evidence object")
    parent: Optional["Disclosure"] = Field(
        default=None,
        description="OLD recursive parent reference",
    )


Disclosure.model_rebuild()
'''

_NEW_SOURCE = '''
from typing import Optional

from pydantic import BaseModel, Field


class Evidence(BaseModel):
    case_code: str = Field(description="NEW evidence case code description")
    note: str = Field(default="new-note", description="NEW evidence note")


class Disclosure(BaseModel):
    title: str = Field(description="NEW Disclosure title description")
    evidence: Evidence = Field(description="NEW evidence object")
    next_node: Optional["Disclosure"] = Field(
        default=None,
        description="NEW recursive next reference",
    )


Disclosure.model_rebuild()
'''

_OLD_PAYLOAD: dict[str, Any] = {
    'title': 'old disclosure',
    'evidence': {'code': 'E-OLD-1', 'note': 'old evidence note'},
    'parent': {
        'title': 'old child',
        'evidence': {'code': 'E-CHILD-1'},
        'parent': None,
    },
}

_NEW_PAYLOAD: dict[str, Any] = {
    'title': 'new disclosure',
    'evidence': {'case_code': 'E-NEW-1', 'note': 'new evidence note'},
    'next_node': {
        'title': 'new child',
        'evidence': {'case_code': 'E-CHILD-NEW-1'},
        'next_node': None,
    },
}


@dataclass(frozen=True)
class FormVersion:
    name: str
    module: ModuleType
    model: type[BaseModel]
    schema: dict[str, Any]
    payload: dict[str, Any]


@dataclass(frozen=True)
class HotForms:
    module_name: str
    old: FormVersion
    new: FormVersion


def _load_module(path: Path, module_name: str, source: str) -> ModuleType:
    path.write_text(source, encoding='utf-8')
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _iter_json_refs(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key == '$ref' and isinstance(item, str):
                yield item
            else:
                yield from _iter_json_refs(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _iter_json_refs(item)


def _resolve_definition(schema: dict[str, Any], ref: str) -> dict[str, Any]:
    assert ref.startswith('#/$defs/')
    definition = schema['$defs'][ref[len('#/$defs/') :]]
    assert isinstance(definition, dict)
    return definition


def _reachable_definition_keys(root_ref: str, definitions: dict[str, Any]) -> set[str]:
    seen: set[str] = set()
    stack = [root_ref]
    while stack:
        ref = stack.pop()
        key = ref.removeprefix('#/$defs/')
        if key in seen:
            continue
        seen.add(key)
        stack.extend(_iter_json_refs(definitions[key]))
    return seen


def _submit(model: type[BaseModel], payload: dict[str, Any], *, as_json: bool = False) -> dict[str, Any]:
    try:
        if as_json:
            result = model.model_validate_json(json.dumps(payload, ensure_ascii=False))
        else:
            result = model.model_validate(payload)
    except ValidationError as exc:
        return {'accepted': False, 'errors': exc.errors(include_url=False)}
    return {'accepted': True, 'receipt': result.model_dump(mode='json')}


@pytest.fixture
def hot_forms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[HotForms]:
    module_name = f'disclosure_hot_reload_{secrets.token_hex(8)}'
    form_path = tmp_path / f'{module_name}.py'
    monkeypatch.syspath_prepend(str(tmp_path))

    old_module = _load_module(form_path, module_name, _OLD_SOURCE)
    monkeypatch.setitem(sys.modules, module_name, old_module)
    old_model = old_module.Disclosure
    old_schema = old_model.model_json_schema()
    old_validator = old_model.__pydantic_validator__

    # Simulate a module hot update while the old request/session still holds
    # the class and validator created from the previous definition.
    form_path.write_text(_NEW_SOURCE, encoding='utf-8')
    importlib.reload(old_module)
    new_model = old_module.Disclosure
    new_schema = new_model.model_json_schema()

    old = FormVersion(
        name='old-client',
        module=old_module,
        model=old_model,
        schema=old_schema,
        payload=_OLD_PAYLOAD,
    )
    new = FormVersion(
        name='new-review',
        module=old_module,
        model=new_model,
        schema=new_schema,
        payload=_NEW_PAYLOAD,
    )
    yield HotForms(module_name=module_name, old=old, new=new)

    # The retained validator object must remain the one built for v1.
    assert old_model.__pydantic_validator__ is old_validator


def test_same_named_identities_keep_their_own_schema_and_recursive_refs(hot_forms: HotForms) -> None:
    old = hot_forms.old
    new = hot_forms.new

    assert old.model is not new.model
    assert old.model.__name__ == new.model.__name__ == 'Disclosure'
    assert old.model.__module__ == new.model.__module__ == hot_forms.module_name

    # Regenerating the retained old schema after reload is stable.
    assert old.model.model_json_schema() == old.schema
    assert new.model.model_json_schema() == new.schema

    old_root = _resolve_definition(old.schema, old.schema['$ref'])
    assert old_root['properties']['title']['description'] == 'OLD Disclosure title description'
    old_evidence_ref = old_root['properties']['evidence']['$ref']
    old_evidence = _resolve_definition(old.schema, old_evidence_ref)
    assert set(old_evidence['properties']) == {'code', 'note'}
    old_recursive_ref = old_root['properties']['parent']['anyOf'][0]['$ref']
    assert old_recursive_ref == old.schema['$ref']

    new_root = _resolve_definition(new.schema, new.schema['$ref'])
    assert new_root['properties']['title']['description'] == 'NEW Disclosure title description'
    new_evidence_ref = new_root['properties']['evidence']['$ref']
    new_evidence = _resolve_definition(new.schema, new_evidence_ref)
    assert set(new_evidence['properties']) == {'case_code', 'note'}
    new_recursive_ref = new_root['properties']['next_node']['anyOf'][0]['$ref']
    assert new_recursive_ref == new.schema['$ref']


def test_combined_catalog_does_not_cross_wire_two_versions(hot_forms: HotForms) -> None:
    old = hot_forms.old
    new = hot_forms.new
    generator = GenerateJsonSchema()
    root_schemas, definitions = generator.generate_definitions(
        [
            (old.name, 'validation', old.model.__pydantic_core_schema__),
            (new.name, 'validation', new.model.__pydantic_core_schema__),
        ]
    )

    old_root_ref = root_schemas[(old.name, 'validation')]['$ref']
    new_root_ref = root_schemas[(new.name, 'validation')]['$ref']
    assert old_root_ref != new_root_ref

    # Every reference in the combined document resolves to a generated definition.
    for ref in _iter_json_refs({'$defs': definitions}):
        assert ref.removeprefix('#/$defs/') in definitions

    old_reachable = _reachable_definition_keys(old_root_ref, definitions)
    new_reachable = _reachable_definition_keys(new_root_ref, definitions)
    assert old_reachable.isdisjoint(new_reachable)

    old_root_def = definitions[old_root_ref.removeprefix('#/$defs/')]
    new_root_def = definitions[new_root_ref.removeprefix('#/$defs/')]
    assert old_root_def['properties']['title']['description'] == 'OLD Disclosure title description'
    assert new_root_def['properties']['title']['description'] == 'NEW Disclosure title description'

    old_properties = {
        property_name
        for key in old_reachable
        for property_name in definitions[key].get('properties', {})
    }
    new_properties = {
        property_name
        for key in new_reachable
        for property_name in definitions[key].get('properties', {})
    }
    assert 'code' in old_properties and 'case_code' not in old_properties
    assert 'case_code' in new_properties and 'code' not in new_properties

    # The recursive edges stay inside each version's reachable closure.
    assert old_root_def['properties']['parent']['anyOf'][0]['$ref'].removeprefix('#/$defs/') in old_reachable
    assert new_root_def['properties']['next_node']['anyOf'][0]['$ref'].removeprefix('#/$defs/') in new_reachable

    # The same input combination must produce the same document with a fresh
    # generator, including collision-qualified definition names.
    second_generator = GenerateJsonSchema()
    second_roots, second_definitions = second_generator.generate_definitions(
        [
            (old.name, 'validation', old.model.__pydantic_core_schema__),
            (new.name, 'validation', new.model.__pydantic_core_schema__),
        ]
    )
    assert root_schemas == second_roots
    assert json.dumps(definitions, sort_keys=True, ensure_ascii=False) == json.dumps(
        second_definitions, sort_keys=True, ensure_ascii=False
    )


def test_rendered_contract_validation_and_submission_receipts(hot_forms: HotForms) -> None:
    old = hot_forms.old
    new = hot_forms.new

    old_receipt = _submit(old.model, old.payload, as_json=True)
    new_receipt = _submit(new.model, new.payload, as_json=True)
    assert old_receipt['accepted'] is True
    assert new_receipt['accepted'] is True

    assert old_receipt['receipt']['evidence']['code'] == 'E-OLD-1'
    assert old_receipt['receipt']['parent']['evidence']['code'] == 'E-CHILD-1'
    assert new_receipt['receipt']['evidence']['case_code'] == 'E-NEW-1'
    assert new_receipt['receipt']['next_node']['evidence']['case_code'] == 'E-CHILD-NEW-1'

    # A payload that is legal for one version is rejected by the other at the
    # actual nested field path, rather than being accepted from a mixed schema.
    old_against_new = _submit(old.model, new.payload)
    new_against_old = _submit(new.model, old.payload)
    assert old_against_new['accepted'] is False
    assert any(error['loc'] == ('evidence', 'code') for error in old_against_new['errors'])
    assert new_against_old['accepted'] is False
    assert any(error['loc'] == ('evidence', 'case_code') for error in new_against_old['errors'])

    # Receipts are ordinary JSON data and can be stored by an application.
    json.dumps(old_receipt, ensure_ascii=False)
    json.dumps(new_receipt, ensure_ascii=False)


def test_old_and_new_forms_remain_usable_in_interleaved_requests(hot_forms: HotForms) -> None:
    old = hot_forms.old
    new = hot_forms.new
    requests = [(old, old.payload), (new, new.payload)] * 12

    with ThreadPoolExecutor(max_workers=8) as executor:
        receipts = list(executor.map(lambda item: _submit(item[0].model, item[1]), requests))

    assert len(receipts) == len(requests)
    assert all(receipt['accepted'] for receipt in receipts)


def test_failed_hot_update_does_not_change_retained_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_name = f'disclosure_failed_hot_reload_{secrets.token_hex(8)}'
    form_path = tmp_path / f'{module_name}.py'
    monkeypatch.syspath_prepend(str(tmp_path))
    module = _load_module(form_path, module_name, _OLD_SOURCE)
    monkeypatch.setitem(sys.modules, module_name, module)
    retained_model = module.Disclosure
    retained_schema = retained_model.model_json_schema()

    form_path.write_text("raise RuntimeError('simulated hot-update failure')\n", encoding='utf-8')
    with pytest.raises(RuntimeError, match='simulated hot-update failure'):
        importlib.reload(module)

    receipt = _submit(retained_model, _OLD_PAYLOAD)
    assert receipt['accepted'] is True
    assert receipt['receipt']['evidence']['code'] == 'E-OLD-1'
    assert retained_model.model_json_schema() == retained_schema


def test_thousand_unrelated_models_plugin_swap_and_deterministic_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Keep a large unrelated model graph alive.  Plugin installation must not
    # cause schema generation for these pre-existing definitions to be traversed.
    unrelated_models = [create_model(f'UnrelatedDisclosureScale_{index}', value=(int, ...)) for index in range(1000)]
    assert len(unrelated_models) == 1000

    schema_calls: list[tuple[str, str]] = []
    handler_events: list[str] = []

    class RecordingPythonHandler:
        def on_enter(self, *args: Any, **kwargs: Any) -> None:
            handler_events.append('enter')

        def on_success(self, result: Any) -> None:
            handler_events.append('success')

    class RecordingPlugin:
        def new_schema_validator(
            self,
            schema: Any,
            schema_type: Any,
            schema_type_path: Any,
            schema_kind: str,
            config: Any,
            plugin_settings: dict[str, Any] | None,
        ) -> tuple[RecordingPythonHandler, None, None]:
            schema_calls.append((schema_type_path.module, schema_type_path.name))
            return RecordingPythonHandler(), None, None

    monkeypatch.setattr(plugin_loader, '_plugins', {'disclosure-scale-plugin': RecordingPlugin()})

    class ScaleEvidence(BaseModel):
        code: str

    class ScaleDisclosure(BaseModel):
        evidence: ScaleEvidence
        child: 'ScaleDisclosure | None' = None

    ScaleDisclosure.model_rebuild()

    assert isinstance(ScaleDisclosure.__pydantic_validator__, PluggableSchemaValidator)
    receipt = _submit(ScaleDisclosure, {'evidence': {'code': 'scale'}, 'child': None})
    assert receipt['accepted'] is True
    assert handler_events == ['enter', 'success']

    called_names = [name for _, name in schema_calls]
    assert any(name.endswith('ScaleEvidence') for name in called_names)
    assert any(name.endswith('ScaleDisclosure') for name in called_names)
    assert not any('UnrelatedDisclosureScale' in name for name in called_names)

    # Removing the single plugin affects validators built afterwards, without
    # rescanning or rewriting the thousand unrelated model definitions.
    plugin_loader._plugins.clear()

    class AfterPluginRemoved(BaseModel):
        value: int

    assert isinstance(AfterPluginRemoved.__pydantic_validator__, SchemaValidator)
    assert AfterPluginRemoved(value='42').value == 42

    schema = ScaleDisclosure.model_json_schema()
    assert set(schema['$defs']) == {'ScaleEvidence', 'ScaleDisclosure'}
    assert json.dumps(schema, sort_keys=True, ensure_ascii=False) == json.dumps(
        ScaleDisclosure.model_json_schema(), sort_keys=True, ensure_ascii=False
    )

    # Keep the large graph referenced until the end of the test.
    assert unrelated_models[999].__name__ == 'UnrelatedDisclosureScale_999'
