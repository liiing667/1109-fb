Versioned grouped releases
==========================

The ordinary Constance admin form and ``constance set`` command update one
backend value at a time.  For a coordinated change that must pass a rule
review before any worker observes it, use :class:`constance.releases.ReleaseService`.

A release stores an explicit monotonic version, the requested fields, the
coerced values, per-field receipts and one release-level notification.
Preview is read-only with respect to Constance values; ``confirm`` performs the
real backend writes through the configured Constance backend.

Declare strict groups and rules in Django settings or pass them directly to
the service:

.. code-block:: python

    CONSTANCE_RELEASE_GROUPS = {
        "campaign": ["CAMPAIGN_COPY", "CAMPAIGN_LIMIT"],
    }
    CONSTANCE_RELEASE_RULES = {
        "CAMPAIGN_LIMIT": {"min_value": 1, "max_value": 100},
    }

.. code-block:: python

    from constance.releases import ReleaseService, Rule

    service = ReleaseService(
        groups={"campaign": ["CAMPAIGN_COPY", "CAMPAIGN_LIMIT"]},
        rules={"CAMPAIGN_LIMIT": Rule(min_value=1, max_value=100)},
    )

    preview = service.preview(
        {
            "CAMPAIGN_COPY": "New campaign copy",
            "CAMPAIGN_LIMIT": "25",
        },
        group="campaign",
        actor="operator",
        request_id="campaign-2026-12-12",
    )
    if not preview.valid:
        raise ValueError(preview.errors)

    receipt = service.confirm(preview)
    assert receipt.success
    assert receipt.version == service.current_version()

Only keys in the requested change set are read with one batch ``mget`` call.
A thousand configured settings therefore do not cause a full configuration
scan when a release touches only a few fields.

Readers using separate Constance backend instances see the same shared store.
The receipt contains the effective version and each field's observed value.
A successful confirmation invokes the configured notifier exactly once; the
default notifier sends the ``constance.releases.release_committed`` Django
signal with the receipt.

Failure recovery
-----------------

If a backend write fails after an earlier field was applied, the returned
receipt records the observed state of every field instead of only a global
failure.  Build a dry-run reconciliation plan against one or more readers:

.. code-block:: python

    report = service.reconcile_preview(
        release_id=receipt.release_id,
        readers=[backend_a, backend_b],
        action="rollback",  # or "complete"
    )
    recovery = service.confirm(report)

``rollback`` writes only fields whose new value is actually visible back to
their previous effective value.  ``complete`` writes missing or drifted
intended fields.  Confirming a plan creates a recovery release record and
its own receipt.

Management command
-----------------

The ``constance_release`` command exposes the same workflow:

.. code-block:: console

    $ ./manage.py constance_release preview \
        --set CAMPAIGN_COPY='New copy' \
        --set CAMPAIGN_LIMIT=25 \
        --group campaign \
        --groups-json '{"campaign":["CAMPAIGN_COPY","CAMPAIGN_LIMIT"]}' \
        --rules-json '{"CAMPAIGN_LIMIT":{"min_value":1,"max_value":100}}'
    $ ./manage.py constance_release confirm <preview-token>
    $ ./manage.py constance_release reconcile --release <release-token> --action rollback
    $ ./manage.py constance_release recover --release <release-token> --action rollback

Use ``--backend constance.backends.memory.MemoryBackend`` (or another dotted
backend class) to target a specific Constance backend in automation.
