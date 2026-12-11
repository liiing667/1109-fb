from unittest import mock

from django.db import OperationalError
from django.test import TestCase

from constance import settings as constance_settings
from constance import utils
from constance.backends import StoredValue
from constance.backends.database import DatabaseBackend
from constance.backends.memory import MemoryBackend
from constance.backends.redisd import CachingRedisBackend
from constance.backends.redisd import RedisBackend
from constance.base import Config
from constance.codecs import loads
from constance.models import Constance
from constance.signals import config_updated
from tests.redis_mockup import _shared_store


NOTIFY_CONFIG = {
    "NOTIFY_TARGET": ("old-default@example.com", "Notification recipients"),
}


class EmptyConfigStateDatabaseTests(TestCase):
    def setUp(self):
        super().setUp()
        self.backend = DatabaseBackend()
        self.config = Config()
        self.config._backend = self.backend
        self.events = []
        config_updated.connect(self._record_change)

    def tearDown(self):
        config_updated.disconnect(self._record_change)
        super().tearDown()

    def _record_change(self, **kwargs):
        self.events.append(kwargs)

    @mock.patch("constance.settings.CONFIG", NOTIFY_CONFIG)
    def test_explicit_empty_survives_restart_and_default_change(self):
        # A missing key uses the current code default and does not persist it.
        self.assertEqual(self.config.NOTIFY_TARGET, "old-default@example.com")
        self.assertFalse(Constance.objects.filter(key="NOTIFY_TARGET").exists())
        self.assertEqual(self.events, [])

        self.config.NOTIFY_TARGET = ""

        row = Constance.objects.get(key="NOTIFY_TARGET")
        self.assertEqual(loads(row.value), "")
        self.assertEqual(self.backend.get("NOTIFY_TARGET"), "")
        self.assertEqual(
            self.backend.get_state("NOTIFY_TARGET"),
            StoredValue.present(""),
        )
        self.assertEqual(self.backend.mget(["NOTIFY_TARGET"]), {"NOTIFY_TARGET": ""})
        self.assertEqual(len(self.events), 1)
        self.assertEqual(self.events[0]["old_value"], None)
        self.assertEqual(self.events[0]["new_value"], "")

        # A new process/backend reads the same durable location after the
        # configured default has changed.  The explicit empty value wins.
        restarted_config = Config()
        restarted_backend = DatabaseBackend()
        restarted_config._backend = restarted_backend
        with mock.patch(
            "constance.settings.CONFIG",
            {"NOTIFY_TARGET": ("new-default@example.com", "New default")},
        ):
            self.assertEqual(restarted_config.NOTIFY_TARGET, "")

        self.assertEqual(
            Constance.objects.get(key="NOTIFY_TARGET").value,
            row.value,
        )

    @mock.patch(
        "constance.settings.CONFIG",
        {"MISSING_KEY": ("current-default", "Missing")},
    )
    def test_truly_missing_key_falls_back_without_read_write_or_signal(self):
        self.assertEqual(self.config.MISSING_KEY, "current-default")
        self.assertFalse(Constance.objects.filter(key="MISSING_KEY").exists())
        self.assertEqual(self.events, [])

    @mock.patch("constance.settings.CONFIG", NOTIFY_CONFIG)
    def test_write_rejection_propagates_and_does_not_emit_change(self):
        self.config.NOTIFY_TARGET = ""
        self.events.clear()

        with mock.patch.object(Constance, "save", side_effect=OperationalError("read-only")):
            with self.assertRaises(OperationalError):
                self.config.NOTIFY_TARGET = "team@example.com"

        self.assertEqual(self.events, [])
        self.assertEqual(loads(Constance.objects.get(key="NOTIFY_TARGET").value), "")


class EmptyConfigStateRedisTests(TestCase):
    def setUp(self):
        super().setUp()
        _shared_store.clear()
        self.backend = RedisBackend()
        self.config = Config()
        self.config._backend = self.backend
        self.events = []
        config_updated.connect(self._record_change)

    def tearDown(self):
        config_updated.disconnect(self._record_change)
        _shared_store.clear()
        super().tearDown()

    def _record_change(self, **kwargs):
        self.events.append(kwargs)

    @mock.patch("constance.settings.CONFIG", NOTIFY_CONFIG)
    def test_redis_empty_string_is_consistent_across_single_and_batch_reads(self):
        self.config.NOTIFY_TARGET = ""

        self.assertEqual(self.backend.get("NOTIFY_TARGET"), "")
        self.assertEqual(
            self.backend.get_state("NOTIFY_TARGET"),
            StoredValue.present(""),
        )
        self.assertEqual(self.backend.mget(["NOTIFY_TARGET"]), {"NOTIFY_TARGET": ""})

        restarted = RedisBackend()
        self.assertEqual(restarted.get("NOTIFY_TARGET"), "")
        self.assertEqual(restarted.mget(["NOTIFY_TARGET"]), {"NOTIFY_TARGET": ""})

        with mock.patch(
            "constance.settings.CONFIG",
            {"NOTIFY_TARGET": ("new-redis-default", "New")},
        ):
            restarted_config = Config()
            restarted_config._backend = restarted
            self.assertEqual(restarted_config.NOTIFY_TARGET, "")

    def test_caching_redis_preserves_empty_and_negative_state(self):
        backend = CachingRedisBackend()
        backend._cache.clear()
        backend.set("NOTIFY_TARGET", "")

        fresh = CachingRedisBackend()
        fresh._cache.clear()
        self.assertEqual(fresh.get("NOTIFY_TARGET"), "")
        self.assertEqual(fresh.mget(["NOTIFY_TARGET"]), {"NOTIFY_TARGET": ""})

        missing = fresh.get_state("MISSING_KEY")
        self.assertFalse(missing.exists)
        self.assertIsNone(missing.value)
        self.assertFalse(fresh._cache["MISSING_KEY"][2])

    @mock.patch("constance.settings.CONFIG", NOTIFY_CONFIG)
    def test_redis_write_rejection_does_not_emit_signal(self):
        self.config.NOTIFY_TARGET = ""
        self.events.clear()

        def reject(*args, **kwargs):
            raise ConnectionError("redis unavailable")

        self.backend._rd.set = reject
        with self.assertRaises(ConnectionError):
            self.config.NOTIFY_TARGET = "ops@example.com"
        self.assertEqual(self.events, [])


class BulkResolutionPerformanceTests(TestCase):
    def test_thousand_keys_with_few_missing_uses_one_batch_read(self):
        class CountingMemoryBackend(MemoryBackend):
            def __init__(self):
                super().__init__()
                self.mget_calls = 0

            def mget(self, keys):
                self.mget_calls += 1
                return super().mget(keys)

        backend = CountingMemoryBackend()
        config = {f"KEY_{index:04d}": (f"default_{index}", "key") for index in range(1000)}
        for index in range(997):
            backend.set(f"KEY_{index:04d}", f"value_{index}")

        original_wrapped = utils.config._wrapped
        utils.config._wrapped = Config()
        utils.config._wrapped._backend = backend
        try:
            with mock.patch.object(constance_settings, "CONFIG", config):
                values = utils.get_values()
        finally:
            utils.config._wrapped = original_wrapped
            backend._storage.clear()

        self.assertEqual(len(values), 1000)
        self.assertEqual(values["KEY_0000"], "value_0")
        self.assertEqual(values["KEY_0996"], "value_996")
        self.assertEqual(values["KEY_0997"], "default_997")
        self.assertEqual(values["KEY_0998"], "default_998")
        self.assertEqual(values["KEY_0999"], "default_999")
        self.assertEqual(backend.mget_calls, 1)
