from django import template
from django.db.models import ForeignKey
from django.utils.text import capfirst

register = template.Library()


@register.simple_tag
def historical_related_values(obj):
    """
    Return the related values cached for a historical instance.

    ``SimpleHistoryAdmin.history_form_view()`` resolves these values at the
    historical record's point in time before rendering the form.  Keeping the
    lookup here means the template does not need to know about individual
    models or fields.
    """
    fields_cache = getattr(obj._state, "fields_cache", {})
    values = []
    for field in obj._meta.fields:
        if not isinstance(field, ForeignKey):
            continue
        if field.name not in fields_cache:
            continue
        values.append(
            {
                "label": capfirst(field.verbose_name),
                "value": fields_cache[field.name],
                "id_field": field.attname,
                "id": getattr(obj, field.attname),
                "history_unavailable": getattr(
                    fields_cache[field.name], "_history_name_unavailable", False
                ),
            }
        )
    return values
