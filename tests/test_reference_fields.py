"""Tests for nested fields that accept objects or batched references."""

from dataclasses import dataclass

import pytest

from marshmallow import Schema, ValidationError, fields, post_load, validates


class DepartmentSchema(Schema):
    id = fields.Int(required=True)
    name = fields.Str(required=True)


def make_departments(*, calls, post_loaded, extra=None):
    database = {
        1: {"id": 1, "name": "Finance"},
        2: {"id": 2, "name": "Support"},
    }
    if extra:
        database.update(extra)

    class Department(DepartmentSchema):
        @validates("name")
        def not_blank(self, value, **kwargs):
            if not value.strip():
                raise ValidationError("Name may not be blank.")

        @post_load
        def remember(self, data, **kwargs):
            post_loaded.append(data["id"])
            return data

    def loader(identifiers):
        calls.append(list(identifiers))
        return {
            identifier: database.get(identifier)
            for identifier in identifiers
        }

    return Department, loader


def test_mixed_objects_and_references_use_one_batch_and_validate_once():
    calls = []
    post_loaded = []
    Department, loader = make_departments(
        calls=calls, post_loaded=post_loaded
    )

    class ApplicationSchema(Schema):
        applicant = fields.Str(required=True)
        department = fields.Nested(Department, loader=loader)

    result = ApplicationSchema(many=True).load(
        [
            {"applicant": "a", "department": 1},
            {
                "applicant": "b",
                "department": {"id": 1, "name": "Finance"},
            },
            {"applicant": "c", "department": 1},
            {"applicant": "d", "department": 2},
        ]
    )

    assert [row["department"]["id"] for row in result] == [1, 1, 1, 2]
    # Only simplified references need a lookup, and duplicate identifiers are
    # sent to the loader once.
    assert calls == [[1, 2]]
    # The full object and both references to department 1 share one nested
    # validation/post_load pass.
    assert post_loaded == [1, 2]


def test_partial_errors_keep_valid_rows_and_skip_failed_rows():
    calls = []
    post_loaded = []
    Department, loader = make_departments(
        calls=calls, post_loaded=post_loaded
    )

    class ApplicationSchema(Schema):
        applicant = fields.Str(required=True)
        department = fields.Relationship(Department, loader=loader)

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema(many=True).load(
            [
                {"applicant": "a", "department": 1},
                {"department": 2},  # applicant is missing
                {"applicant": "c", "department": 999},  # unknown reference
                {
                    "applicant": "d",
                    "department": {"id": 2, "name": "   "},
                },
            ]
        )

    assert excinfo.value.messages == {
        1: {"applicant": ["Missing data for required field."]},
        2: {
            "department": [
                "No matching object found for reference 999."
            ]
        },
        3: {"department": {"name": ["Name may not be blank."]}},
    }
    # Valid rows are still available for reconciliation, and the invalid row's
    # department was neither fetched nor post-loaded.
    assert excinfo.value.valid_data == [
        {"applicant": "a", "department": {"id": 1, "name": "Finance"}},
        {},
        {"applicant": "c"},
        {"applicant": "d"},
    ]
    assert calls == [[1, 999]]
    assert post_loaded == [1]


def test_row_post_load_runs_for_passing_rows_only():
    calls = []
    post_loaded = []
    Department, loader = make_departments(
        calls=calls, post_loaded=post_loaded
    )

    class ApplicationSchema(Schema):
        applicant = fields.Str(required=True)
        department = fields.Nested(Department, loader=loader)

        @post_load
        def commit(self, data, **kwargs):
            data = dict(data)
            data["committed"] = True
            return data

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema(many=True).load(
            [
                {"applicant": "a", "department": 1},
                {"applicant": "b", "department": 999},
            ]
        )

    assert excinfo.value.valid_data[0]["committed"] is True
    assert "committed" not in excinfo.value.valid_data[1]


def test_duplicate_references_keep_each_position_and_value():
    calls = []
    post_loaded = []
    Department, loader = make_departments(
        calls=calls, post_loaded=post_loaded
    )

    class ApplicationSchema(Schema):
        department = fields.Nested(Department, loader=loader)

    result = ApplicationSchema(many=True).load(
        [{"department": 1}, {"department": 1}, {"department": 2}]
    )

    assert [row["department"]["id"] for row in result] == [1, 1, 2]
    assert result[0]["department"] == result[1]["department"]
    assert result[0]["department"] is not result[1]["department"]
    assert calls == [[1, 2]]
    assert post_loaded == [1, 2]


def test_ambiguous_loader_result_is_reported_at_the_reference_index():
    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema,
            loader=lambda identifiers: [
                {"id": 1, "name": "Finance"},
                {"id": 1, "name": "Accounting"},
            ],
        )

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema(many=True).load([{"department": 1}])

    assert excinfo.value.messages == {
        0: {"department": ["Multiple objects match reference 1."]}
    }


def test_conflicting_objects_for_one_identifier_are_reported():
    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema,
            loader=lambda identifiers: {
                1: {"id": 1, "name": "Finance"}
            },
        )

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema(many=True).load(
            [
                {"department": {"id": 1, "name": "Finance"}},
                {"department": {"id": 1, "name": "Accounting"}},
                {"department": 1},
            ]
        )

    assert set(excinfo.value.messages) == {0, 1, 2}
    for index in (0, 1, 2):
        assert excinfo.value.messages[index] == {
            "department": [
                "Conflicting objects were supplied for identifier 1."
            ]
        }


def test_strict_false_allows_different_objects_for_the_same_identifier():
    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema,
            loader=lambda identifiers: {},
            strict=False,
        )

    result = ApplicationSchema(many=True).load(
        [
            {"department": {"id": 1, "name": "Finance"}},
            {"department": {"id": 1, "name": "Accounting"}},
        ]
    )

    assert [row["department"]["name"] for row in result] == [
        "Finance",
        "Accounting",
    ]


def test_nested_collection_indexes_are_preserved():
    class ApplicationSchema(Schema):
        departments = fields.List(
            fields.List(
                fields.Nested(
                    DepartmentSchema,
                    loader=lambda identifiers: {
                        1: {"id": 1, "name": "Finance"},
                        2: {"id": 2, "name": "Support"},
                    },
                )
            )
        )

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema().load({"departments": [[1, 999], [2]]})

    assert excinfo.value.messages == {
        "departments": {
            0: {
                1: [
                    "No matching object found for reference 999."
                ]
            }
        }
    }
    assert excinfo.value.valid_data == {
        "departments": [
            [
                {"id": 1, "name": "Finance"},
                None,
            ],
            [{"id": 2, "name": "Support"}],
        ]
    }


def test_many_relationship_and_indexed_errors():
    class ApplicationSchema(Schema):
        departments = fields.Relationship(
            DepartmentSchema,
            many=True,
            loader=lambda identifiers: {
                1: {"id": 1, "name": "Finance"},
            },
        )

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema().load({"departments": [1, 999]})

    assert excinfo.value.messages == {
        "departments": {
            1: ["No matching object found for reference 999."]
        }
    }
    assert excinfo.value.valid_data == {
        "departments": [{"id": 1, "name": "Finance"}, None]
    }


def test_many_relationship_accepts_mixed_objects_and_references():
    calls = []
    post_loaded = []
    Department, loader = make_departments(
        calls=calls, post_loaded=post_loaded
    )

    class ApplicationSchema(Schema):
        departments = fields.Relationship(
            Department, many=True, loader=loader
        )

    result = ApplicationSchema().load(
        {
            "departments": [
                1,
                {"id": 1, "name": "Finance"},
                2,
            ]
        }
    )

    assert [department["id"] for department in result["departments"]] == [
        1,
        1,
        2,
    ]
    assert calls == [[1, 2]]
    assert post_loaded == [1, 2]


def test_batch_false_resolves_each_reference_separately():
    calls = []

    def loader(identifiers):
        calls.append(list(identifiers))
        return {
            identifier: {"id": identifier, "name": f"Department {identifier}"}
            for identifier in identifiers
        }

    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema, loader=loader, batch=False
        )

    ApplicationSchema(many=True).load(
        [{"department": 1}, {"department": 1}]
    )
    assert calls == [[1], [1]]


def test_id_field_can_use_data_key_or_attribute():
    class Department(Schema):
        code = fields.Int(required=True, data_key="departmentCode")
        label = fields.Str(required=True)

    class ApplicationSchema(Schema):
        department = fields.Relationship(
            Department,
            id_field="code",
            loader=lambda identifiers: {
                7: {"departmentCode": 7, "label": "Legal"}
            },
        )

    assert ApplicationSchema().load({"department": 7}) == {
        "department": {"code": 7, "label": "Legal"}
    }


def test_loader_failure_is_a_field_error():
    def loader(identifiers):
        raise RuntimeError("backend unavailable")

    class ApplicationSchema(Schema):
        department = fields.Nested(DepartmentSchema, loader=loader)

    with pytest.raises(ValidationError) as excinfo:
        ApplicationSchema().load({"department": 1})

    assert excinfo.value.messages == {
        "department": [
            "Unable to load references: backend unavailable"
        ]
    }


def test_loader_can_return_objects():
    @dataclass
    class Department:
        id: int
        name: str

    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema,
            loader=lambda identifiers: {
                identifier: Department(identifier, "Finance")
                for identifier in identifiers
            },
        )

    assert ApplicationSchema().load({"department": 1}) == {
        "department": {"id": 1, "name": "Finance"}
    }


def test_large_batch_repeated_reference_is_one_loader_call():
    calls = []
    validated = []

    class Department(Schema):
        id = fields.Int(required=True)
        name = fields.Str(required=True)

        @post_load
        def remember(self, data, **kwargs):
            validated.append(data["id"])
            return data

    def loader(identifiers):
        calls.append(list(identifiers))
        return {
            identifier: {"id": identifier, "name": f"Department {identifier}"}
            for identifier in identifiers
        }

    class ApplicationSchema(Schema):
        department = fields.Nested(Department, loader=loader)

    count = 5_000
    result = ApplicationSchema(many=True).load(
        [{"department": 1 if index % 2 == 0 else 2} for index in range(count)]
    )

    assert len(result) == count
    assert calls == [[1, 2]]
    assert validated == [1, 2]


def test_schema_validate_reports_indexed_reference_errors():
    class ApplicationSchema(Schema):
        department = fields.Nested(
            DepartmentSchema,
            loader=lambda identifiers: {
                1: {"id": 1, "name": "Finance"}
            },
        )

    assert ApplicationSchema(many=True).validate(
        [{"department": 1}, {"department": 999}]
    ) == {
        1: {
            "department": [
                "No matching object found for reference 999."
            ]
        }
    }


def test_validate_does_not_run_nested_post_load():
    loaded = []

    class Department(Schema):
        id = fields.Int(required=True)
        name = fields.Str(required=True)

        @post_load
        def remember(self, data, **kwargs):
            loaded.append(data["id"])
            return data

    class ApplicationSchema(Schema):
        department = fields.Nested(
            Department,
            loader=lambda identifiers: {
                1: {"id": 1, "name": "Finance"}
            },
        )

    assert ApplicationSchema().validate({"department": 1}) == {}
    assert loaded == []
