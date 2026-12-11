Preview and commit
==================

``Schema.preview_load`` deserializes and validates data without running the
schema's own ``@post_load`` hooks.  The returned preview can be committed later
with ``Schema.commit_load`` (or the shorter aliases ``Schema.preview`` and
``Schema.commit``).  Cached field results are reused for unchanged input, so a
time-sensitive conversion cannot silently change between the value shown to a
user and the value that is finally persisted.

.. code-block:: python

    from marshmallow import Schema, fields

    class FormSchema(Schema):
        amount = fields.Int()
        tax = fields.Int()

    schema = FormSchema()
    preview = schema.preview_load({"amount": "7", "tax": "7"})
    preview.data       # {'amount': 7, 'tax': 7}
    preview.errors     # {}
    preview.token      # short-lived token

    # A later request, possibly using a different schema instance:
    FormSchema().commit_load(
        {"amount": "7", "tax": "7"},
        preview=preview.token,
    )

Pass ``indices=[...]`` to ``commit_load`` with ``many=True`` to confirm only a
subset of a large collection without recomputing the other rows.

.. autoclass:: marshmallow.preview.Preview
    :members:

.. autoclass:: marshmallow.preview.PreviewStore
    :members:

.. autoclass:: marshmallow.preview.CommitMetrics
    :members:
