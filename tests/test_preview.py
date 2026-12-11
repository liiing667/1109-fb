import pytest

from marshmallow import (
    EXCLUDE,
    INCLUDE,
    RAISE,
    PreviewExpired,
    PreviewMismatch,
    PreviewStore,
    Schema,
    ValidationError,
    fields,
    post_load,
    pre_load,
    validates_schema,
)


CALLS = []
RATES = [3]


def _convert(value):
    CALLS.append(value)
    return int(value) * RATES[0]


class TimeSensitiveSchema(Schema):
    amount = fields.Int()
    tax = fields.Int()
    converted = fields.Function(deserialize=_convert)


class ItemSchema(Schema):
    name = fields.Str(required=True)
    tax = fields.Int(required=True)


class NestedFormSchema(Schema):
    items = fields.List(fields.Nested(ItemSchema))


@pytest.fixture(autouse=True)
def clear_calls():
    CALLS.clear()
    RATES[0] = 3
    yield
    CALLS.clear()
    RATES[0] = 3


def test_preview_and_commit_reuse_a_time_sensitive_conversion_across_sessions():
    data = {"amount": "7", "tax": "7", "converted": "7"}
    preview = TimeSensitiveSchema().preview_load(data)

    assert preview.data["converted"] == 21
    assert preview.errors == {}
    assert CALLS == ["7"]

    # A new schema instance models a confirmation request in another session.
    # The local conversion rate moved between preview and confirmation; the
    # value approved by the user must still win.
    RATES[0] = 5
    committed, metrics = TimeSensitiveSchema().commit_load(
        data, preview=preview.token, return_metrics=True
    )

    assert committed["converted"] == preview.data["converted"]
    assert CALLS == ["7"]
    assert metrics.items_reused == 1
    assert metrics.fields_converted == 0


def test_preview_has_no_commit_side_effects_and_does_not_mutate_input():
    persisted = []

    class FormSchema(Schema):
        amount = fields.Int()

        @pre_load
        def normalize(self, data, **kwargs):
            data["amount"] = str(int(data["amount"]) + 1)
            return data

        @post_load
        def persist(self, data, **kwargs):
            persisted.append(data.copy())
            return data

    data = {"amount": "1"}
    preview = FormSchema().preview_load(data)

    assert preview.data == {"amount": 2}
    assert preview.errors == {}
    assert persisted == []
    assert data == {"amount": "1"}

    committed = FormSchema().commit_load(data, preview=preview.token)
    assert committed == {"amount": 2}
    assert persisted == [{"amount": 2}]
    assert data == {"amount": "1"}


def test_changed_input_rechecks_only_the_affected_field():
    data = {"amount": "7", "tax": "7", "converted": "7"}
    preview = TimeSensitiveSchema().preview_load(data)
    assert CALLS == ["7"]

    changed = {**data, "amount": "9"}
    committed, metrics = TimeSensitiveSchema().commit_load(
        changed, preview=preview.token, return_metrics=True
    )

    assert committed == {"amount": 9, "tax": 7, "converted": 21}
    # The unrelated conversion was reused; only the changed amount was read.
    assert CALLS == ["7"]
    assert metrics.items_recomputed == 1
    assert metrics.fields_reused >= 1


def test_changed_converted_input_is_rechecked():
    data = {"amount": "7", "tax": "7", "converted": "7"}
    preview = TimeSensitiveSchema().preview_load(data)

    changed = {**data, "converted": "8"}
    committed = TimeSensitiveSchema().commit_load(
        changed, preview=preview.token
    )

    assert committed["converted"] == 24
    assert CALLS == ["7", "8"]


def test_time_sensitive_preprocessing_is_reused_until_the_input_changes():
    preprocess_calls = []
    local_rate = [1]

    class FormSchema(Schema):
        amount = fields.Int()

        @pre_load
        def local_conversion(self, data, **kwargs):
            preprocess_calls.append(data["amount"])
            data["amount"] = str(int(data["amount"]) + local_rate[0])
            return data

    data = {"amount": "7"}
    preview = FormSchema().preview_load(data)
    assert preview.data == {"amount": 8}
    assert preprocess_calls == ["7"]

    # The local rate moves before the user confirms.  Unchanged input still
    # commits the value that was shown in the preview.
    local_rate[0] = 5
    committed = FormSchema().commit_load(data, preview=preview.token)
    assert committed == {"amount": 8}
    assert preprocess_calls == ["7"]

    # A real input change is preprocessed again.
    changed = {"amount": "9"}
    committed = FormSchema().commit_load(changed, preview=preview.token)
    assert committed == {"amount": 14}
    assert preprocess_calls == ["7", "9"]


def test_expired_preview_is_rejected_and_can_be_recomputed():
    now = [1000.0]
    store = PreviewStore(clock=lambda: now[0])
    data = {"amount": "7", "tax": "7", "converted": "7"}
    preview = TimeSensitiveSchema().preview_load(data, ttl=10, store=store)

    now[0] += 11
    assert preview.expired
    with pytest.raises(PreviewExpired):
        TimeSensitiveSchema().commit_load(
            data, preview=preview.token, store=store
        )

    committed, metrics = TimeSensitiveSchema().commit_load(
        data,
        preview=preview.token,
        store=store,
        on_expired="recompute",
        return_metrics=True,
    )
    assert committed["converted"] == 21
    assert metrics.expired
    assert metrics.recomputed_from_expired
    assert CALLS == ["7", "7"]


def test_nested_errors_use_current_indices_and_stay_at_the_nested_layer():
    preview_data = {
        "items": [
            {"name": "first", "tax": "not-an-int"},
            {"name": "second", "tax": "2"},
        ]
    }
    preview = NestedFormSchema().preview_load(preview_data)

    assert preview.errors == {
        "items": {0: {"tax": ["Not a valid integer."]}}
    }

    # The same logical items are submitted in another order.  The receipt must
    # refer to the current row, not row 0 from the preview.
    committed_data = {
        "items": [
            {"name": "second", "tax": "2"},
            {"name": "first", "tax": "not-an-int"},
        ]
    }
    with pytest.raises(ValidationError) as excinfo:
        NestedFormSchema().commit_load(
            committed_data, preview=preview.token
        )

    errors = excinfo.value.messages
    assert errors == {"items": {1: {"tax": ["Not a valid integer."]}}}
    assert 0 not in errors["items"]
    assert "name" not in errors["items"][1]
    assert excinfo.value.valid_data == {
        "items": [
            {"name": "second", "tax": 2},
            {"name": "first"},
        ]
    }


def test_large_collection_only_rechecks_selected_changed_rows():
    count = 50_000
    data = [
        {"amount": str(index), "tax": str(index), "converted": str(index)}
        for index in range(count)
    ]
    preview = TimeSensitiveSchema(many=True).preview_load(data)
    assert preview.conversions == count * 3
    CALLS.clear()

    changed = [dict(item) for item in data]
    changed[0]["converted"] = "999"

    committed, metrics = TimeSensitiveSchema(many=True).commit_load(
        changed,
        preview=preview.token,
        indices=[0, count - 1],
        return_metrics=True,
    )

    assert committed == [
        {"amount": 0, "tax": 0, "converted": 2997},
        {
            "amount": count - 1,
            "tax": count - 1,
            "converted": (count - 1) * 3,
        },
    ]
    assert CALLS == ["999"]
    assert metrics.items_selected == 2
    assert metrics.items_reused == 1
    assert metrics.items_recomputed == 1
    # The unrelated 49,998 rows were not converted during confirmation.
    assert metrics.fields_converted < 10


def test_normal_load_is_unchanged():
    data = {"amount": "7", "tax": "7", "converted": "7"}

    first = TimeSensitiveSchema().load(data)
    second = TimeSensitiveSchema().load(data)

    assert first == second == {"amount": 7, "tax": 7, "converted": 21}
    assert CALLS == ["7", "7"]


def test_commit_validation_matches_load_and_reports_valid_data():
    data = {"name": "only-name"}
    schema = ItemSchema()
    preview = schema.preview_load(data)
    assert preview.errors == {"tax": ["Missing data for required field."]}

    with pytest.raises(ValidationError) as load_error:
        schema.load(data)
    with pytest.raises(ValidationError) as commit_error:
        schema.commit_load(data, preview=preview.token)

    assert commit_error.value.messages == load_error.value.messages
    assert commit_error.value.valid_data == load_error.value.valid_data


def test_preview_honours_partial_and_unknown_options():
    class FormSchema(Schema):
        name = fields.Str(required=True)
        age = fields.Int(required=True)

    data = {"name": "Monty", "extra": 42}
    preview = FormSchema().preview_load(
        data, partial=("name", "age"), unknown=EXCLUDE
    )
    assert preview.data == {"name": "Monty"}
    assert preview.errors == {}

    preview = FormSchema().preview_load(data, partial=True, unknown=INCLUDE)
    assert preview.data == {"name": "Monty", "extra": 42}
    assert preview.errors == {}

    preview = FormSchema().preview_load(data, partial=True, unknown=RAISE)
    assert preview.errors == {"extra": ["Unknown field."]}


def test_many_errors_can_be_flat_when_index_errors_is_disabled():
    class NoIndexSchema(Schema):
        amount = fields.Int()

        class Meta:
            index_errors = False

    data = [{"amount": "bad"}, {"amount": "also-bad"}]
    preview = NoIndexSchema(many=True).preview_load(data)
    assert preview.errors == {
        "amount": [
            "Not a valid integer.",
            "Not a valid integer.",
        ]
    }

    with pytest.raises(ValidationError) as excinfo:
        NoIndexSchema(many=True).commit_load(data, preview=preview.token)
    assert excinfo.value.messages == preview.errors


def test_skip_on_field_errors_matches_collection_wide_load_behaviour():
    class FormSchema(Schema):
        amount = fields.Int(required=True)

        @validates_schema
        def schema_check(self, data, **kwargs):
            raise ValidationError("schema-level")

    data = [{"amount": "1"}, {"amount": "bad"}]
    preview = FormSchema(many=True).preview_load(data)

    with pytest.raises(ValidationError) as load_error:
        FormSchema(many=True).load(data)
    assert preview.errors == load_error.value.messages
    assert preview.errors == {1: {"amount": ["Not a valid integer."]}}


def test_commit_rejects_a_different_schema_configuration():
    preview = TimeSensitiveSchema().preview_load(
        {"amount": "7", "tax": "7", "converted": "7"}
    )

    with pytest.raises(PreviewMismatch):
        TimeSensitiveSchema(only=("amount", "converted")).commit_load(
            {"amount": "7", "converted": "7"}, preview=preview.token
        )


def test_commit_load_works_when_the_schema_has_its_own_commit_hook():
    persisted = []

    class FormSchema(Schema):
        amount = fields.Int()

        @post_load
        def commit(self, data, **kwargs):
            persisted.append(data.copy())
            return data

    preview = FormSchema().preview_load({"amount": "7"})
    committed = FormSchema().commit_load(
        {"amount": "7"}, preview=preview.token
    )

    assert committed == {"amount": 7}
    assert persisted == [{"amount": 7}]


def test_post_load_mutation_does_not_corrupt_the_preview_cache():
    class FormSchema(Schema):
        amount = fields.Int()

        @post_load
        def annotate(self, data, **kwargs):
            data["count"] = data.get("count", 0) + 1
            return data

    preview = FormSchema().preview_load({"amount": "7"})
    assert preview.data == {"amount": 7}

    first = FormSchema().commit_load({"amount": "7"}, preview=preview.token)
    second = FormSchema().commit_load({"amount": "7"}, preview=preview.token)

    assert first == {"amount": 7, "count": 1}
    assert second == {"amount": 7, "count": 1}
    assert preview.data == {"amount": 7}
