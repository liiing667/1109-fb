Models
======

TimeFramedModel
---------------

An abstract base class for any model that expresses a time-range. Adds
``start`` and ``end`` nullable DateTimeFields, and provides a new
``timeframed`` manager on the subclass whose queryset pre-filters results
to only include those which have a ``start`` which is not in the future,
and an ``end`` which is not in the past. If either ``start`` or ``end`` is
``null``, the manager will include it.

.. code-block:: python

    from model_utils.models import TimeFramedModel
    from datetime import datetime, timedelta
    class Post(TimeFramedModel):
        pass

    p = Post()
    p.start = datetime.utcnow() - timedelta(days=1)
    p.end = datetime.utcnow() + timedelta(days=7)
    p.save()

    # this query will return the above Post instance:
    Post.timeframed.all()

    p.start = None
    p.end = None
    p.save()

    # this query will also return the above Post instance, because
    # the `start` and/or `end` are NULL.
    Post.timeframed.all()

    p.start = datetime.utcnow() + timedelta(days=7)
    p.save()

    # this query will NOT return our Post instance, because
    # the start date is in the future.
    Post.timeframed.all()

Versioned handover schedules
----------------------------

``model_utils.schedules.PublicationSchedule`` provides transactional,
course-scoped editing for chains of versioned intervals such as course
announcements or publication versions. Intervals use the half-open
``[start, end)`` convention, so adjacent versions sharing a handover timestamp
are not both counted at that instant. A null ``end`` means the final version
remains open.

The service requires a publication model with a course foreign key,
``start``/``end`` fields, a status field containing the effective status, and a
monotonic ``revision`` field. It locks only the referenced course row, filters
every query by that course, checks optimistic revisions after acquiring the
lock, aligns adjacent boundaries in one transaction, and rolls the whole batch
back when validation or a concurrent constraint fails.

.. code-block:: python

    from model_utils.schedules import HandoverUpdate, PublicationSchedule

    schedule = PublicationSchedule(CoursePublication, course.pk)

    # At the shared handover exactly the new version is active.
    current = schedule.effective_at(handover_at)

    # Move two adjacent versions together; boundary endpoints are propagated
    # atomically and changed rows receive a new revision.
    schedule.reschedule([
        HandoverUpdate(version_2.pk, version_2_new_start,
                       expected_revision=version_2.revision),
        HandoverUpdate(version_3.pk, version_3_new_start,
                       expected_revision=version_3.revision),
    ])

Drafts and voided rows are excluded from the effective chain. A cancelled draft
can be retained for audit with ``schedule.void_draft(publication.pk, ...)``.


TimeStampedModel
----------------

This abstract base class just provides self-updating ``created`` and
``modified`` fields on any model that inherits from it.


StatusModel
-----------

Pulls together :ref:`StatusField`, :ref:`MonitorField` and :ref:`QueryManager`
into an abstract base class for any model with a "status."

Just provide a ``STATUS`` class-attribute (a :ref:`Choices` object or a
list of two-tuples), and your model will have a ``status`` field with
those choices, a ``status_changed`` field containing the date-time the
``status`` was last changed, and a manager for each status that
returns objects with that status only:

.. code-block:: python

    from model_utils.models import StatusModel
    from model_utils import Choices

    class Article(StatusModel):
        STATUS = Choices('draft', 'published')

    # ...

    a = Article()
    a.status = Article.STATUS.published

    # this save will update a.status_changed
    a.save()

    # this query will only return published articles:
    Article.published.all()


SoftDeletableModel
------------------

This abstract base class just provides a field ``is_removed`` which is
set to True instead of removing the instance. Entities returned in
manager ``available_objects`` are limited to not-deleted instances.

Note that relying on the default ``objects`` manager to filter out not-deleted
instances is deprecated. ``objects`` will include deleted objects in a future
release. Until then, the recommended course of action is to use the manager
``all_objects`` when you want to include all instances.

UUIDModel
------------------

This abstract base class provides ``id`` field on any model that inherits from it
which will be the primary key.

If you dont want to set ``id`` as primary key or change the field name, you can override it
with our `UUIDField`_

Also you can override the default uuid version. Versions 1,3,4 and 5 are now supported.

.. code-block:: python

    from model_utils.models import UUIDModel

    class MyAppModel(UUIDModel):
        pass


.. _`UUIDField`: https://github.com/jazzband/django-model-utils/blob/master/docs/fields.rst#uuidfield
