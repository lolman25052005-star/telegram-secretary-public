"""Synthetic polling health checks: no .env, database or external requests."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import runtime_health


class RuntimeHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.path = self.directory / "polling.json"
        self.env = patch.dict(os.environ, {"SECRETARY_HEALTH_FILE": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        # The overridden parent method is mocked; no HTTP client is needed.
        self.bot = object.__new__(runtime_health.HealthReportingBot)

    def write_marker(self, stamp=100, pid=None):
        self.path.write_text(json.dumps({"monotonic": stamp, "pid": os.getpid() if pid is None else pid}))

    async def test_successful_empty_poll_records_health_without_extra_requests(self):
        # Calling the unbound override avoids constructing a real HTTP client.
        with patch.object(runtime_health.ExtBot, "get_updates", new_callable=AsyncMock, return_value=()) as poll, \
             patch.object(runtime_health.time, "monotonic", return_value=100):
            updates = await self.bot.get_updates(timeout=10)
            self.assertEqual(updates, ())
            poll.assert_awaited_once_with(timeout=10)
            self.assertTrue(runtime_health.polling_is_healthy())
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    async def test_poll_failure_does_not_create_or_refresh_health(self):
        with patch.object(runtime_health.ExtBot, "get_updates", new_callable=AsyncMock, side_effect=RuntimeError("synthetic failure")):
            with self.assertRaises(RuntimeError):
                await self.bot.get_updates()
            self.assertFalse(self.path.exists())
            self.write_marker(stamp=10)
            before = self.path.read_bytes()
            with self.assertRaises(RuntimeError):
                await self.bot.get_updates()
            self.assertEqual(self.path.read_bytes(), before)

    async def test_received_updates_preserved_when_marker_write_fails(self):
        received = (object(),)
        with patch.object(runtime_health.ExtBot, "get_updates", new_callable=AsyncMock, return_value=received), \
             patch.object(runtime_health, "record_successful_poll", side_effect=PermissionError), \
             self.assertLogs(runtime_health.LOGGER, level="WARNING") as captured:
            self.assertIs(await self.bot.get_updates(), received)
        self.assertEqual(len(captured.output), 1)
        self.assertFalse(self.path.exists())

    def test_missing_stale_future_and_malformed_markers_fail(self):
        with patch.object(runtime_health.time, "monotonic", return_value=200):
            self.assertFalse(runtime_health.polling_is_healthy())
            for stamp in [79, 201, float("nan"), float("inf"), True, "100", None]:
                with self.subTest(stamp=stamp):
                    self.write_marker(stamp=stamp)
                    self.assertFalse(runtime_health.polling_is_healthy())
            for raw in ["", "not-json", "[]", "{}", "a" * 1025]:
                self.path.write_text(raw)
                self.assertFalse(runtime_health.polling_is_healthy())

    def test_fresh_marker_and_boundary_succeed(self):
        self.write_marker(stamp=100)
        for now in [100, 150, 220]:
            with patch.object(runtime_health.time, "monotonic", return_value=now):
                self.assertTrue(runtime_health.polling_is_healthy())
        for invalid_age in [0, -1, float("nan"), float("inf"), "120", None]:
            self.assertFalse(runtime_health.polling_is_healthy(invalid_age))

    def test_invalid_or_dead_process_fails(self):
        with patch.object(runtime_health.time, "monotonic", return_value=100):
            for pid in [0, -1, "123", True, 1.5]:
                self.write_marker(pid=pid)
                self.assertFalse(runtime_health.polling_is_healthy())
            self.write_marker()
            with patch.object(runtime_health, "health_path", return_value=self.path), \
                 patch.object(runtime_health.os, "name", "posix"), \
                 patch.object(runtime_health.os, "kill", side_effect=ProcessLookupError):
                self.assertFalse(runtime_health.polling_is_healthy())

    def test_reset_removes_previous_startup_marker(self):
        self.write_marker()
        runtime_health.reset_health()
        runtime_health.reset_health()
        self.assertFalse(self.path.exists())

    def test_unset_marker_keeps_local_mode_disabled(self):
        with patch.dict(os.environ, {"SECRETARY_HEALTH_FILE": ""}), \
             patch.object(runtime_health.Path, "write_text") as write:
            runtime_health.record_successful_poll()
            runtime_health.reset_health()
            self.assertFalse(runtime_health.polling_is_healthy())
            write.assert_not_called()

    def test_failed_replace_keeps_previous_complete_marker(self):
        self.write_marker(stamp=50)
        before = self.path.read_bytes()
        with patch.object(runtime_health.os, "replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                runtime_health.record_successful_poll()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.directory.iterdir()), [self.path])


if __name__ == "__main__":
    unittest.main()
