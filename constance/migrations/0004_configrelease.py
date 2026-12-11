from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("constance", "0003_drop_pickle"),
    ]

    operations = [
        migrations.CreateModel(
            name="ConfigRelease",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("preview_token", models.CharField(db_index=True, max_length=64, unique=True)),
                ("version", models.PositiveIntegerField(blank=True, db_index=True, null=True, unique=True)),
                (
                    "kind",
                    models.CharField(
                        choices=[("release", "Release"), ("recovery", "Recovery")],
                        default="release",
                        max_length=32,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("preview", "Preview"),
                            ("committing", "Committing"),
                            ("committed", "Committed"),
                            ("failed", "Failed"),
                        ],
                        db_index=True,
                        default="preview",
                        max_length=32,
                    ),
                ),
                ("group_name", models.CharField(blank=True, db_index=True, default="", max_length=128)),
                ("base_version", models.PositiveIntegerField(default=0)),
                ("actor", models.CharField(blank=True, default="", max_length=255)),
                ("request_id", models.CharField(blank=True, db_index=True, default="", max_length=128)),
                ("changes_json", models.TextField(blank=True, default="")),
                ("receipt_json", models.TextField(blank=True, default="")),
                ("error", models.TextField(blank=True, default="")),
                (
                    "notification_status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("sent", "Sent"),
                            ("failed", "Failed"),
                            ("skipped", "Skipped"),
                        ],
                        default="pending",
                        max_length=32,
                    ),
                ),
                ("notification_attempts", models.PositiveIntegerField(default=0)),
                (
                    "recovery_of",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=models.SET_NULL,
                        related_name="recoveries",
                        to="constance.configrelease",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("committed_at", models.DateTimeField(blank=True, null=True)),
            ],
            options={
                "verbose_name": "config release",
                "verbose_name_plural": "config releases",
                "ordering": ("-version", "-created_at"),
            },
        ),
        migrations.CreateModel(
            name="ConfigReleaseItem",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("key", models.CharField(db_index=True, max_length=255)),
                ("group_name", models.CharField(blank=True, db_index=True, default="", max_length=128)),
                ("sequence", models.PositiveSmallIntegerField(default=0)),
                ("old_present", models.BooleanField(default=True)),
                ("old_value_text", models.TextField(blank=True, null=True)),
                ("new_value_text", models.TextField(blank=True, null=True)),
                ("actual_value_text", models.TextField(blank=True, null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("planned", "Planned"),
                            ("applied", "Applied"),
                            ("failed", "Failed"),
                            ("drift", "Drift"),
                            ("rolled_back", "Rolled back"),
                        ],
                        db_index=True,
                        default="planned",
                        max_length=32,
                    ),
                ),
                ("error", models.TextField(blank=True, default="")),
                (
                    "release",
                    models.ForeignKey(
                        on_delete=models.CASCADE,
                        related_name="items",
                        to="constance.configrelease",
                    ),
                ),
            ],
            options={
                "verbose_name": "config release item",
                "verbose_name_plural": "config release items",
                "ordering": ("release", "sequence", "id"),
                "unique_together": {("release", "key")},
            },
        ),
    ]
