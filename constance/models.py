from django.db import models
from django.utils.translation import gettext_lazy as _


class Constance(models.Model):
    key = models.CharField(max_length=255, unique=True)
    value = models.TextField(null=True, blank=True, editable=False)

    class Meta:
        verbose_name = _("constance")
        verbose_name_plural = _("constances")
        permissions = [
            ("change_config", "Can change config"),
            ("view_config", "Can view config"),
        ]

    def __str__(self):
        return self.key


class ConfigRelease(models.Model):
    """An explicit, versioned publication record for a grouped config change."""

    PREVIEW = "preview"
    COMMITTING = "committing"
    COMMITTED = "committed"
    FAILED = "failed"

    KIND_RELEASE = "release"
    KIND_RECOVERY = "recovery"

    NOTIFICATION_PENDING = "pending"
    NOTIFICATION_SENT = "sent"
    NOTIFICATION_FAILED = "failed"
    NOTIFICATION_SKIPPED = "skipped"

    STATUS_CHOICES = [
        (PREVIEW, _("Preview")),
        (COMMITTING, _("Committing")),
        (COMMITTED, _("Committed")),
        (FAILED, _("Failed")),
    ]
    KIND_CHOICES = [
        (KIND_RELEASE, _("Release")),
        (KIND_RECOVERY, _("Recovery")),
    ]
    NOTIFICATION_CHOICES = [
        (NOTIFICATION_PENDING, _("Pending")),
        (NOTIFICATION_SENT, _("Sent")),
        (NOTIFICATION_FAILED, _("Failed")),
        (NOTIFICATION_SKIPPED, _("Skipped")),
    ]

    preview_token = models.CharField(max_length=64, unique=True, db_index=True)
    version = models.PositiveIntegerField(null=True, blank=True, unique=True, db_index=True)
    kind = models.CharField(max_length=32, choices=KIND_CHOICES, default=KIND_RELEASE)
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=PREVIEW, db_index=True)
    group_name = models.CharField(max_length=128, blank=True, default="", db_index=True)
    base_version = models.PositiveIntegerField(default=0)
    actor = models.CharField(max_length=255, blank=True, default="")
    request_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    changes_json = models.TextField(blank=True, default="")
    receipt_json = models.TextField(blank=True, default="")
    error = models.TextField(blank=True, default="")
    notification_status = models.CharField(
        max_length=32, choices=NOTIFICATION_CHOICES, default=NOTIFICATION_PENDING
    )
    notification_attempts = models.PositiveIntegerField(default=0)
    recovery_of = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="recoveries",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    committed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("config release")
        verbose_name_plural = _("config releases")
        ordering = ("-version", "-created_at")

    def __str__(self):
        version = self.version if self.version is not None else self.preview_token[:8]
        return f"ConfigRelease({version}, {self.status})"


class ConfigReleaseItem(models.Model):
    """One field in a release, retaining the real before/after and observed state."""

    PLANNED = "planned"
    APPLIED = "applied"
    FAILED = "failed"
    DRIFT = "drift"
    ROLLED_BACK = "rolled_back"

    STATUS_CHOICES = [
        (PLANNED, _("Planned")),
        (APPLIED, _("Applied")),
        (FAILED, _("Failed")),
        (DRIFT, _("Drift")),
        (ROLLED_BACK, _("Rolled back")),
    ]

    release = models.ForeignKey(ConfigRelease, on_delete=models.CASCADE, related_name="items")
    key = models.CharField(max_length=255, db_index=True)
    group_name = models.CharField(max_length=128, blank=True, default="", db_index=True)
    sequence = models.PositiveSmallIntegerField(default=0)
    old_present = models.BooleanField(default=True)
    old_value_text = models.TextField(null=True, blank=True)
    new_value_text = models.TextField(null=True, blank=True)
    actual_value_text = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=32, choices=STATUS_CHOICES, default=PLANNED, db_index=True)
    error = models.TextField(blank=True, default="")

    class Meta:
        verbose_name = _("config release item")
        verbose_name_plural = _("config release items")
        ordering = ("release", "sequence", "id")
        unique_together = [("release", "key")]

    def __str__(self):
        return f"{self.release_id}:{self.key}:{self.status}"
