import json
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase

from constance import settings as constance_settings
from constance.backends.database import DatabaseBackend
from constance.backends.memory import MemoryBackend
from constance.models import ConfigRelease
from constance.models import ConfigReleaseItem
from constance.models import Constance
from constance.releases import ReleasePreviewError
from constance.releases import ReleaseService
from constance.releases import RecordingNotifier
from constance.releases import Rule


CAMPAIGN_GROUP = ["CAMPAIGN_COPY", "CAMPAIGN_LIMIT"]

TEST_CONFIG = {
    "CAMPAIGN_COPY": ("旧文案", "campaign announcement copy"),
    "CAMPAIGN_LIMIT": (10, "campaign rate limit"),
    "ORDINARY_TITLE": ("普通标题", "an ordinary scalar setting"),
    **{f"DECOY_{index:04d}": (index, "many unrelated settings") for index in range(997)},
}

RULES = {
    "CAMPAIGN_LIMIT": Rule(min_value=1, max_value=100),
}
GROUPS = {"campaign": CAMPAIGN_GROUP}


class FlakyBackend:
    """Delegate to a real Constance backend but fail one specified write."""

    def __init__(self, inner, fail_key, fail_times=1):
        self.inner = inner
        self.fail_key = fail_key
        self.fail_remaining = fail_times
        self.set_calls = []
        self.read_calls = []

    def mget(self, keys):
        self.read_calls.append(list(keys))
        return self.inner.mget(keys)

    def set(self, key, value):
        self.set_calls.append((key, value))
        if key == self.fail_key and self.fail_remaining > 0:
            self.fail_remaining -= 1
            raise RuntimeError("simulated commit failure")
        return self.inner.set(key, value)


class ReleaseWorkflowTestCase(TestCase):
    def setUp(self):
        self.config_patch = mock.patch.object(constance_settings, "CONFIG", TEST_CONFIG)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)

        self.notifier = RecordingNotifier()
        self.backend = DatabaseBackend()
        self.reader_a = DatabaseBackend()
        self.reader_b = DatabaseBackend()
        self.service = ReleaseService(
            self.backend,
            groups=GROUPS,
            rules=RULES,
            notifier=self.notifier,
        )

    def test_grouped_release_two_versions_two_readers_and_one_notification_each(self):
        with mock.patch.object(self.backend, "mget", wraps=self.backend.mget) as mget_spy:
            preview_v1 = self.service.preview(
                {"CAMPAIGN_COPY": "新文案一", "CAMPAIGN_LIMIT": "20"},
                group="campaign",
                actor="operator",
                request_id="request-1",
            )

        self.assertTrue(preview_v1.valid, preview_v1.errors)
        self.assertEqual(preview_v1.base_version, 0)
        self.assertEqual(preview_v1.next_version, 1)
        self.assertEqual(mget_spy.call_count, 1)
        self.assertEqual(
            set(mget_spy.call_args.args[0]),
            {"CAMPAIGN_COPY", "CAMPAIGN_LIMIT"},
        )

        receipt_v1 = self.service.confirm(preview_v1)
        self.assertTrue(receipt_v1.success, receipt_v1.to_dict())
        self.assertEqual(receipt_v1.version, 1)
        self.assertEqual(receipt_v1.effective_version, 1)
        self.assertTrue(receipt_v1.notified)
        self.assertEqual(len(self.notifier.events), 1)
        self.assertEqual(self.notifier.events[0].release_id, preview_v1.preview_id)
        self.assertEqual(ConfigRelease.objects.get(version=1).status, ConfigRelease.COMMITTED)

        for reader in (self.reader_a, self.reader_b):
            values = reader.mget(CAMPAIGN_GROUP)
            self.assertEqual(values["CAMPAIGN_COPY"], "新文案一")
            self.assertEqual(values["CAMPAIGN_LIMIT"], 20)

        preview_v2 = self.service.preview(
            {"CAMPAIGN_COPY": "新文案二", "CAMPAIGN_LIMIT": 30},
            group="campaign",
            request_id="request-2",
        )
        receipt_v2 = self.service.confirm(preview_v2)
        self.assertTrue(receipt_v2.success, receipt_v2.to_dict())
        self.assertEqual(receipt_v2.version, 2)
        self.assertEqual(receipt_v2.effective_version, 2)
        self.assertEqual(len(self.notifier.events), 2)
        self.assertEqual(self.service.current_version(), 2)

        current = self.reader_a.mget(CAMPAIGN_GROUP)
        self.assertEqual(current["CAMPAIGN_COPY"], "新文案二")
        self.assertEqual(current["CAMPAIGN_LIMIT"], 30)
        self.assertEqual(self.reader_b.mget(CAMPAIGN_GROUP), current)

    def test_invalid_range_is_rejected_before_any_write_or_version(self):
        stable = self.service.preview(
            {"CAMPAIGN_COPY": "稳定文案", "CAMPAIGN_LIMIT": "10"},
            group="campaign",
            request_id="stable-revision",
        )
        stable_receipt = self.service.confirm(stable)
        self.assertTrue(stable_receipt.success, stable_receipt.to_dict())
        self.assertEqual(stable_receipt.version, 1)

        preview = self.service.preview(
            {"CAMPAIGN_COPY": "must not publish", "CAMPAIGN_LIMIT": "999"},
            group="campaign",
        )

        self.assertFalse(preview.valid)
        self.assertIn("CAMPAIGN_LIMIT", preview.errors)
        self.assertTrue(any("greater than maximum" in message for message in preview.errors["CAMPAIGN_LIMIT"]))
        with self.assertRaises(ReleasePreviewError):
            self.service.confirm(preview)

        self.assertEqual(ConfigRelease.objects.count(), 1)
        self.assertEqual(ConfigRelease.objects.first().version, 1)
        self.assertEqual(Constance.objects.count(), 2)
        self.assertEqual(len(self.notifier.events), 1)
        self.assertEqual(self.service.current_version(), 1)

        for reader in (self.reader_a, self.reader_b):
            values = reader.mget(CAMPAIGN_GROUP)
            self.assertEqual(values["CAMPAIGN_COPY"], "稳定文案")
            self.assertEqual(values["CAMPAIGN_LIMIT"], 10)

    def test_strict_group_requires_every_declared_field(self):
        preview = self.service.preview(
            {"CAMPAIGN_COPY": "only the copy"},
            group="campaign",
        )

        self.assertFalse(preview.valid)
        self.assertTrue(
            any("CAMPAIGN_LIMIT" in error and "incomplete" in error for error in preview.group_errors)
        )
        self.assertEqual(Constance.objects.count(), 0)

    def test_unknown_field_is_rejected(self):
        preview = self.service.preview({"NOT_IN_CONFIG": "value"})
        self.assertFalse(preview.valid)
        self.assertIn("NOT_IN_CONFIG", preview.errors)

    def test_single_ordinary_value_uses_one_subset_write_and_one_notification(self):
        preview = self.service.preview({"ORDINARY_TITLE": "单项普通值"})
        self.assertTrue(preview.valid, preview.errors)
        with mock.patch.object(self.backend, "set", wraps=self.backend.set) as set_spy:
            receipt = self.service.confirm(preview)

        self.assertTrue(receipt.success, receipt.to_dict())
        self.assertEqual(receipt.version, 1)
        self.assertEqual(len(receipt.changes), 1)
        self.assertEqual(receipt.changes[0].key, "ORDINARY_TITLE")
        self.assertEqual([call.args[0] for call in set_spy.call_args_list], ["ORDINARY_TITLE"])
        self.assertEqual(len(self.notifier.events), 1)

        stored = Constance.objects.get(key="ORDINARY_TITLE")
        from constance.codecs import loads

        self.assertEqual(loads(stored.value), "单项普通值")
        self.assertEqual(self.reader_a.mget(["ORDINARY_TITLE"])["ORDINARY_TITLE"], "单项普通值")

    def test_real_constance_management_command_sets_ordinary_value(self):
        MemoryBackend._storage.clear()
        out = StringIO()
        call_command("constance", "set", "ORDINARY_TITLE", "CLI 普通值", stdout=out)
        from constance import config as global_config

        self.assertEqual(global_config.ORDINARY_TITLE, "CLI 普通值")

    def test_commit_failure_receipt_maps_effective_parts_and_rollback_recovery(self):
        MemoryBackend._storage.clear()
        inner = MemoryBackend()
        flaky = FlakyBackend(inner, "CAMPAIGN_LIMIT")
        notifier = RecordingNotifier()
        service = ReleaseService(flaky, groups=GROUPS, rules=RULES, notifier=notifier)

        preview = service.preview(
            {"CAMPAIGN_COPY": "失效恢复文案", "CAMPAIGN_LIMIT": "77"},
            group="campaign",
            request_id="failed-request",
        )
        receipt = service.confirm(preview)

        self.assertFalse(receipt.success)
        self.assertEqual(receipt.status, ConfigRelease.FAILED)
        self.assertEqual(receipt.version, 1)
        by_key = {change.key: change for change in receipt.changes}
        self.assertEqual(by_key["CAMPAIGN_COPY"].status, ConfigReleaseItem.APPLIED)
        self.assertEqual(by_key["CAMPAIGN_COPY"].actual_value, "失效恢复文案")
        self.assertEqual(by_key["CAMPAIGN_LIMIT"].status, ConfigReleaseItem.FAILED)
        self.assertIn("simulated commit failure", by_key["CAMPAIGN_LIMIT"].error)
        self.assertEqual(notifier.events, [])

        reader_one = MemoryBackend()
        reader_two = MemoryBackend()
        report = service.reconcile_preview(
            release_id=receipt.release_id,
            readers=[reader_one, reader_two],
            action="rollback",
        )
        action_keys = {action["key"] for action in report.actions}
        self.assertIn("CAMPAIGN_COPY", action_keys)
        self.assertNotIn("CAMPAIGN_LIMIT", action_keys)
        copy_action = next(action for action in report.actions if action["key"] == "CAMPAIGN_COPY")
        self.assertEqual(copy_action["value"], "旧文案")
        self.assertEqual(len(report.readers), 2)

        recovery = service.confirm(report)
        self.assertTrue(recovery.success, recovery.to_dict())
        self.assertEqual(recovery.version, 2)
        self.assertEqual(recovery.recovery_for, receipt.release_id)
        self.assertEqual(len(notifier.events), 1)

        values = reader_one.mget(CAMPAIGN_GROUP)
        self.assertEqual(values.get("CAMPAIGN_COPY"), "旧文案")
        self.assertNotIn("CAMPAIGN_LIMIT", values)
        self.assertEqual(reader_two.mget(CAMPAIGN_GROUP), values)

        parent = ConfigRelease.objects.get(preview_token=receipt.release_id)
        self.assertEqual(parent.status, ConfigRelease.FAILED)
        self.assertEqual(parent.recoveries.count(), 1)

    def test_commit_failure_can_complete_missing_field_after_reconcile_preview(self):
        MemoryBackend._storage.clear()
        inner = MemoryBackend()
        flaky = FlakyBackend(inner, "CAMPAIGN_LIMIT")
        notifier = RecordingNotifier()
        service = ReleaseService(flaky, groups=GROUPS, rules=RULES, notifier=notifier)

        preview = service.preview(
            {"CAMPAIGN_COPY": "待补齐文案", "CAMPAIGN_LIMIT": "42"},
            group="campaign",
        )
        failed = service.confirm(preview)
        self.assertFalse(failed.success)

        report = service.reconcile_preview(
            release_id=failed.release_id,
            readers=[MemoryBackend()],
            action="complete",
        )
        action_keys = {action["key"] for action in report.actions}
        self.assertEqual(action_keys, {"CAMPAIGN_LIMIT"})

        recovery = service.confirm(report)
        self.assertTrue(recovery.success, recovery.to_dict())
        self.assertEqual(recovery.version, 2)
        self.assertEqual(len(notifier.events), 1)

        values = MemoryBackend().mget(CAMPAIGN_GROUP)
        self.assertEqual(values["CAMPAIGN_COPY"], "待补齐文案")
        self.assertEqual(values["CAMPAIGN_LIMIT"], 42)

    def test_cli_preview_and_confirm_use_real_management_command(self):
        MemoryBackend._storage.clear()
        groups_json = json.dumps(GROUPS, ensure_ascii=False)
        rules_json = json.dumps({"CAMPAIGN_LIMIT": {"min_value": 1, "max_value": 100}})
        preview_out = StringIO()
        with mock.patch.object(constance_settings, "BACKEND", "constance.backends.memory.MemoryBackend"):
            call_command(
                "constance_release",
                "preview",
                "--set",
                "CAMPAIGN_COPY=CLI 发布文案",
                "--set",
                "CAMPAIGN_LIMIT=25",
                "--group",
                "campaign",
                "--groups-json",
                groups_json,
                "--rules-json",
                rules_json,
                "--backend",
                "constance.backends.memory.MemoryBackend",
                stdout=preview_out,
            )
            preview_data = json.loads(preview_out.getvalue())
            self.assertTrue(preview_data["valid"])
            token = preview_data["preview_id"]

            confirm_out = StringIO()
            call_command(
                "constance_release",
                "confirm",
                token,
                "--backend",
                "constance.backends.memory.MemoryBackend",
                stdout=confirm_out,
            )
            receipt_data = json.loads(confirm_out.getvalue())
            self.assertTrue(receipt_data["success"], receipt_data)
            self.assertEqual(receipt_data["version"], 1)

        values = MemoryBackend().mget(CAMPAIGN_GROUP)
        self.assertEqual(values["CAMPAIGN_COPY"], "CLI 发布文案")
        self.assertEqual(values["CAMPAIGN_LIMIT"], 25)
