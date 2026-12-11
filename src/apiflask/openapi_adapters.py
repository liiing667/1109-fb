from __future__ import annotations

import copy
import typing as t

from .fields import DelimitedList
from .helpers import _normalize_header_name
from .openapi_schema import (
    convert_schema_to_openapi_30,
    extract_definitions,
    is_openapi_30,
    rewrite_local_refs,
)
from .schema_adapters import registry

if t.TYPE_CHECKING:
    from apispec import APISpec
    from apispec.ext.marshmallow import MarshmallowPlugin


def get_unique_schema_name(spec: APISpec, base_name: str) -> str:
    """Generate a unique schema name by appending a counter.

    Arguments:
        spec: The APISpec object
        base_name: The base schema name

    Returns:
        A unique schema name that doesn't exist in spec.components.schemas
    """
    counter = 1
    schema_name = base_name
    while schema_name in spec.components.schemas:
        schema_name = f'{base_name}{counter}'
        counter += 1
    return schema_name


def extract_pydantic_defs(schema_dict: dict[str, t.Any], parent_name: str) -> dict[str, t.Any]:
    """Extract $defs from Pydantic schema and return them with composed keys.

    Arguments:
        schema_dict: Schema dictionary from Pydantic model_json_schema()
        parent_name: Parent schema name for composing nested schema names

    Returns:
        Dictionary of extracted definitions with composed keys like "ParentName.ChildName"
    """
    # Keep the historical ``{parent}.{model}`` naming for backwards
    # compatibility with documents and tests generated before 3.2.0. The
    # extraction itself now happens on a copy so callers never mutate the
    # schema produced by the adapter (which may be exported more than once).
    _, definitions = extract_definitions(schema_dict)
    return {
        f'{parent_name}.{def_name}': def_schema for def_name, def_schema in definitions.items()
    }


class OpenAPIHelper:
    """Helper class for generating OpenAPI schemas from different schema types.

    Arguments:
        openapi_version: The OpenAPI Specification version used when
            converting schemas, e.g. `'3.0.3'` or `'3.1.0'`.

    *Version changed: 3.1.3*

    - Add parameter `openapi_version`.

    *Version added: 3.0.0*
    """

    def __init__(self, openapi_version: str) -> None:
        self.openapi_version = openapi_version
        self._marshmallow_plugin: MarshmallowPlugin | None = None
        self._marshmallow_plugin_initialized = False

    def get_marshmallow_plugin(self) -> MarshmallowPlugin | None:
        """Get or create marshmallow plugin for OpenAPI schema generation.

        Returns a MarshmallowPlugin with initialized converter, ready to use.
        Returns None if marshmallow is not installed.
        """
        if not self._marshmallow_plugin_initialized:
            try:
                from apispec import APISpec
                from apispec.ext.marshmallow import MarshmallowPlugin

                self._marshmallow_plugin = MarshmallowPlugin()
                # Initialize the plugin's converter by adding it to an APISpec
                APISpec(
                    title='_temp',
                    version='1.0.0',
                    openapi_version=self.openapi_version,
                    plugins=[self._marshmallow_plugin],
                )
                self._marshmallow_plugin.converter.add_parameter_attribute_function(  # type: ignore
                    self.delimited_list2param
                )

            except ImportError:
                self._marshmallow_plugin = None
            finally:
                self._marshmallow_plugin_initialized = True

        return self._marshmallow_plugin

    @property
    def is_openapi_30(self) -> bool:
        """Whether the helper targets the OpenAPI 3.0 dialect.

        *Version added: 3.2.0*
        """
        return is_openapi_30(self.openapi_version)

    def apply_openapi_version(self, schema: dict[str, t.Any]) -> dict[str, t.Any]:
        """Normalize a JSON Schema for the configured OpenAPI version.

        OpenAPI 3.1 schemas are returned as deep copies untouched. For
        OpenAPI 3.0, nullable types and unions, ``const`` values and other
        JSON Schema 2020-12-only constructs are converted to their 3.0
        equivalents. The input schema is never modified, so exporting the
        same application twice (once per OpenAPI version, or repeatedly for
        one version) always starts from the adapter's original output.

        Arguments:
            schema: A JSON Schema dict produced by a schema adapter.

        *Version added: 3.2.0*
        """
        schema_copy = copy.deepcopy(schema)
        if self.is_openapi_30:
            return convert_schema_to_openapi_30(schema_copy)
        return schema_copy

    def register_pydantic_schema(
        self,
        spec: APISpec,
        schema_dict: dict[str, t.Any],
        schema_name: str,
        registered_names: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Register a Pydantic JSON Schema and its nested ``$defs``.

        Nested models are hoisted into ``components/schemas`` under their
        own model names and local refs are rewritten to component refs. When
        several parent models share a nested model, the same component is
        reused instead of being emitted again, keeping the size of large
        reference graphs bounded by the number of distinct models.

        The whole registration works on deep copies and is therefore safe to
        run repeatedly with different OpenAPI versions: the adapter schema is
        never mutated and export order cannot change the output.

        Arguments:
            spec: The ``APISpec`` object receiving the components.
            schema_dict: The schema returned by ``model_json_schema``.
            schema_name: Component name of the top-level model.
            registered_names: Optional cache mapping component names already
                present in ``spec.components.schemas`` to themselves, shared
                across registrations within one spec generation.

        Returns:
            A ``{'$ref': ...}`` dict pointing at the top-level component.

        *Version added: 3.2.0*
        """
        if registered_names is None:
            registered_names = {}

        main_schema, raw_definitions = extract_definitions(schema_dict)

        # First pass: resolve every nested definition to a component name.
        # Definitions are keyed by the model's bare name in the shared cache,
        # so a nested model referenced by several parent models (or appearing
        # more than once in a large reference graph) is emitted into
        # components/schemas exactly once instead of once per parent.
        ref_map: dict[str, str] = {}
        component_definitions: dict[str, dict[str, t.Any]] = {}
        for def_name, def_schema in raw_definitions.items():
            component_name = registered_names.get(def_name)
            if component_name is None:
                # Resolve the component name from the nested model itself,
                # not from the parent that happened to be registered first,
                # so the same model maps to the same component regardless of
                # export order. The bare model name is order-independent;
                # the historical composed name is kept only as a fallback
                # for collision cases.
                # A free bare name is used even when a component of that
                # name already exists (it is then the same model registered
                # through another path); only pick a composed or suffixed
                # name when the bare name is taken by something else.
                taken_names = set(registered_names.values()) | set(
                    spec.components.schemas
                )
                if def_name not in taken_names or def_name in spec.components.schemas:
                    component_name = def_name
                else:
                    composed_name = f'{schema_name}.{def_name}'
                    if composed_name not in taken_names:
                        component_name = composed_name
                    else:
                        component_name = get_unique_schema_name(spec, def_name)
                registered_names[def_name] = component_name

            component_ref = f'#/components/schemas/{component_name}'
            # Pydantic's default refs point at #/$defs/{model}; with the
            # adapter's ref_template they already use the composed component
            # path. Cover both so either form is rewritten to the shared
            # component.
            ref_map[f'#/$defs/{def_name}'] = component_ref
            ref_map[f'#/components/schemas/{schema_name}.{def_name}'] = component_ref
            component_definitions.setdefault(component_name, def_schema)

        # Second pass: rewrite refs on copies, apply the version-specific
        # dialect conversion, then register. Definitions are registered before
        # the top-level schema so recursive refs always resolve.
        for component_name, def_schema in component_definitions.items():
            if component_name in spec.components.schemas:
                continue
            component_schema = rewrite_local_refs(copy.deepcopy(def_schema), ref_map)
            component_schema = self.apply_openapi_version(component_schema)
            spec.components.schema(component_name, component_schema)

        main_schema = rewrite_local_refs(copy.deepcopy(main_schema), ref_map)
        main_schema = self.apply_openapi_version(main_schema)

        # A self-referencing model is emitted by Pydantic as a top-level
        # ``$ref`` to its own hoisted definition. When that definition now
        # carries the requested top-level name, register it directly instead
        # of creating a redundant wrapper component with a suffixed name.
        if (
            isinstance(main_schema, dict)
            and set(main_schema) == {'$ref'}
            and main_schema.get('$ref') == f'#/components/schemas/{schema_name}'
        ):
            return {'$ref': main_schema['$ref']}

        # The same model may have been hoisted earlier as a nested
        # definition. Reuse the existing component for the top-level
        # registration so the output is independent of whether the model
        # first appeared nested or as a request/response schema.
        if schema_name in spec.components.schemas:
            return {'$ref': f'#/components/schemas/{schema_name}'}

        # Reuse the component when the same top-level model is registered
        # again within this export (e.g. as both a request body and a
        # response). The check above already covers a component created by
        # another registration path.
        top_level_cache_key = f'__top_level__:{schema_name}'
        cached_name = registered_names.get(top_level_cache_key)
        if cached_name is not None and cached_name in spec.components.schemas:
            return {'$ref': f'#/components/schemas/{cached_name}'}
        spec.components.schema(schema_name, main_schema)
        registered_names[top_level_cache_key] = schema_name
        # Let nested references to a model that also exists as a top-level
        # component resolve to that component instead of being duplicated.
        registered_names.setdefault(schema_name, schema_name)
        return {'$ref': f'#/components/schemas/{schema_name}'}

    def schema_to_spec(self, schema: t.Any) -> dict[str, t.Any]:
        """Convert a schema to OpenAPI specification.

        Arguments:
            schema: Schema object (marshmallow, Pydantic, etc.)

        Returns:
            OpenAPI schema dict

        *Version changed: 3.2.0*

        - Normalize the returned schema for the configured OpenAPI version
          instead of always returning the adapter's 3.1-style output.
        """
        try:
            adapter = registry.create_adapter(schema)
            return self.apply_openapi_version(adapter.get_openapi_schema())
        except Exception:
            # Fallback for unknown schema types
            return {'type': 'object'}

    def schema_to_json_schema(self, schema: t.Any) -> dict[str, t.Any]:
        """Convert a schema to full JSON schema with properties.

        This is different from schema_to_spec in that it returns the complete
        JSON schema definition including all properties, rather than potentially
        returning a reference. Used for base response schemas and other cases
        where the full schema definition is needed.

        Arguments:
            schema: Schema object (marshmallow, Pydantic, etc.)

        Returns:
            Full JSON schema dict with properties
        """
        try:
            adapter = registry.create_adapter(schema)

            # For marshmallow schemas, use schema2jsonschema
            if adapter.schema_type == 'marshmallow':
                plugin = self.get_marshmallow_plugin()
                if plugin is not None:
                    return plugin.converter.schema2jsonschema(adapter.schema)  # type: ignore[union-attr, no-any-return]

            # For other schema types, fall back to get_openapi_schema. The
            # version-specific conversion is applied by
            # register_pydantic_schema / apply_openapi_version at assembly
            # time, so this method always returns the raw adapter schema.
            return adapter.get_openapi_schema()
        except Exception:
            # Fallback for unknown schema types
            return {'type': 'object'}

    def schema_to_parameters(
        self,
        schema: t.Any,
        location: str = 'query',
        spec: APISpec | None = None,
        registered_names: dict[str, str] | None = None,
    ) -> list[dict[str, t.Any]]:
        """Convert schema to OpenAPI parameters.

        Arguments:
            schema: Schema object
            location: Parameter location ('query', 'header', etc.)
            spec: The APISpec object used to register nested schemas
                referenced by the parameters (e.g. Pydantic enums). When
                omitted, nested schemas are not registered.
            registered_names: Shared cache mapping bare nested model names to
                their component names, reused across one spec generation so
                the same nested model is registered only once.

        Returns:
            List of OpenAPI parameter definitions

        *Version changed: 3.1.2*

        - Add parameter `spec` to register nested schemas referenced by
          the generated parameters.

        *Version changed: 3.2.0*

        - Add parameter `registered_names` to share the nested-model
          component cache with body and response schema registration.
        """
        try:
            adapter = registry.create_adapter(schema)

            # Map location to OpenAPI 'in' field
            openapi_location = location
            if location == 'headers':
                openapi_location = 'header'
            elif location == 'view_args':
                openapi_location = 'path'
            elif location == 'querystring':
                openapi_location = 'query'
            elif location == 'cookies':
                openapi_location = 'cookie'

            # For marshmallow schemas, extract parameters directly from fields
            if adapter.schema_type == 'marshmallow':
                parameters = self._extract_marshmallow_parameters(
                    adapter.schema, location=openapi_location
                )

                # Normalize header names
                for param in (p for p in parameters if p.get('in') == 'header'):
                    param['name'] = _normalize_header_name(param['name'])

                return parameters

            # For other schema types, generate basic parameters
            schema_spec = adapter.get_openapi_schema()

            # Pydantic emits nested models (e.g. enums) into `$defs` and
            # points the property schemas at component refs built from the
            # ref template. Register them so those references resolve, the
            # same way body schemas are handled in
            # `APIFlask._register_schema_and_get_ref`, sharing the component
            # cache so a nested model used by several parents is emitted once.
            if adapter.schema_type == 'pydantic' and spec is not None:
                parameter_ref_map = self._register_pydantic_parameter_defs(
                    spec, schema_spec, adapter, registered_names
                )
            else:
                parameter_ref_map = {}

            parameters = []

            if 'properties' in schema_spec:
                required = schema_spec.get('required', [])
                for name, prop_spec in schema_spec['properties'].items():
                    param = {
                        'name': _normalize_header_name(name)
                        if openapi_location == 'header'
                        else name,
                        'in': openapi_location,
                        'required': name in required,
                        'schema': self.apply_openapi_version(
                            rewrite_local_refs(
                                copy.deepcopy(prop_spec), parameter_ref_map
                            )
                        ),
                    }
                    parameters.append(param)

            return parameters
        except Exception:
            return []

    def delimited_list2param(self, field, **kwargs) -> dict:  # type: ignore[no-untyped-def]
        """Set correct OpenAPI parameter attributes for DelimitedList fields."""
        ret: dict = {}
        if isinstance(field, DelimitedList):
            ret['explode'] = False
            ret['style'] = 'form'
        return ret

    def _extract_marshmallow_parameters(
        self, schema: t.Any, location: str
    ) -> list[dict[str, t.Any]]:
        """Extract parameters from marshmallow schema fields using apispec converter."""
        plugin = self.get_marshmallow_plugin()
        if plugin is None:
            return []

        return plugin.converter.schema2parameters(schema, location=location)  # type: ignore[union-attr, no-any-return]

    def _register_pydantic_parameter_defs(
        self,
        spec: APISpec,
        schema_spec: dict[str, t.Any],
        adapter: t.Any,
        registered_names: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """Register nested Pydantic ``$defs`` referenced by parameters.

        The parameter properties point at component refs produced by the
        :class:`PydanticAdapter` ref template, so the definitions are
        hoisted under matching component names and those refs are rewritten
        when a shared component already exists. Copies are used and the
        OpenAPI 3.0 conversion is applied so parameter exports match body
        exports for the same model without mutating the adapter's schema.

        *Version added: 3.2.0*
        """
        if registered_names is None:
            registered_names = {}
        schema_name = adapter.get_schema_name()
        _, raw_definitions = extract_definitions(schema_spec)
        ref_map: dict[str, str] = {}
        for def_name, nested_schema in raw_definitions.items():
            nested_name = registered_names.get(def_name)
            if nested_name is None:
                # Use the order-independent bare model name, matching the
                # body/response registration path; fall back to the composed
                # name and suffixed names on collisions.
                taken_names = set(registered_names.values()) | set(
                    spec.components.schemas
                )
                if def_name not in taken_names or def_name in spec.components.schemas:
                    nested_name = def_name
                else:
                    composed_name = f'{schema_name}.{def_name}'
                    if composed_name not in taken_names:
                        nested_name = composed_name
                    else:
                        nested_name = get_unique_schema_name(spec, def_name)
                registered_names[def_name] = nested_name
            component_ref = f'#/components/schemas/{nested_name}'
            # properties point at the composed ref generated by Pydantic's
            # ref_template; rewrite it when the component was deduped to a
            # name produced for another parent model
            ref_map[f'#/components/schemas/{schema_name}.{def_name}'] = component_ref
            ref_map[f'#/$defs/{def_name}'] = component_ref
            if nested_name in spec.components.schemas:
                continue
            component_schema = self.apply_openapi_version(copy.deepcopy(nested_schema))
            spec.components.schema(nested_name, component_schema)
        return ref_map

    def get_schema_name(self, schema: t.Any) -> str:
        """Get the name for a schema.

        Arguments:
            schema: Schema object

        Returns:
            Schema name string
        """
        try:
            adapter = registry.create_adapter(schema)
            return adapter.get_schema_name()
        except Exception:
            return 'Schema'
