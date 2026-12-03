"""Google lifecycle/config tests: synthetic credentials, temporary DB, no network."""
import asyncio
from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import google_runtime as runtime
from google_client import GoogleError, REQUIRED_SCOPES
from google_state import GoogleState
from owner_context import OwnerContextIdentity


SYNTHETIC_ACCOUNT = 'owner@example.com'
SYNTHETIC_PROJECT = 'synthetic-project'
IDENTITY_ENV = {'SECRETARY_GOOGLE_EXPECTED_ACCOUNT': SYNTHETIC_ACCOUNT,
                'SECRETARY_GOOGLE_EXPECTED_PROJECT': SYNTHETIC_PROJECT}


def bundle(**changes):
    result = {"schema_version": 1, "client_id": "synthetic-client",
              "client_secret": "synthetic-secret", "refresh_token": "synthetic-refresh",
              "expected_account": SYNTHETIC_ACCOUNT,
              "client_project_id": SYNTHETIC_PROJECT,
              "granted_scopes": sorted(REQUIRED_SCOPES)}
    result.update(changes)
    return json.dumps(result).encode("utf-8")


class BundleTests(unittest.TestCase):
    def setUp(self):
        binding = patch.dict(os.environ, IDENTITY_ENV)
        binding.start(); self.addCleanup(binding.stop)

    def test_missing_operator_identity_fails_closed_without_default_account(self):
        with patch.dict(os.environ, {'SECRETARY_GOOGLE_EXPECTED_ACCOUNT':'',
                                     'SECRETARY_GOOGLE_EXPECTED_PROJECT':''}):
            with self.assertRaises(runtime.GoogleConfigurationError):
                runtime.parse_bundle(bundle())

    def test_identity_is_read_at_use_and_matches_the_credential_bundle(self):
        with patch.dict(os.environ, {'SECRETARY_GOOGLE_EXPECTED_ACCOUNT':'second@example.org',
                                     'SECRETARY_GOOGLE_EXPECTED_PROJECT':'second-project'}):
            self.assertEqual(runtime.parse_bundle(bundle(expected_account='second@example.org',
                client_project_id='second-project')).expected_account,'second@example.org')
            with self.assertRaises(runtime.GoogleConfigurationError):
                runtime.parse_bundle(bundle())

    def test_exact_project_account_and_scope_bundle(self):
        credentials = runtime.parse_bundle(bundle())
        self.assertEqual(credentials.expected_account, SYNTHETIC_ACCOUNT)
        self.assertEqual(credentials.granted_scopes, REQUIRED_SCOPES)
        self.assertNotIn("synthetic-secret", repr(credentials))

    def test_wrong_account_project_scopes_duplicate_fields_and_shapes_are_redacted(self):
        variants = [bundle(expected_account="other@example.com"), bundle(client_project_id="other-project"),
                    bundle(granted_scopes=list(REQUIRED_SCOPES)[:-1]),
                    bundle(granted_scopes=list(REQUIRED_SCOPES) + ["extra"]),
                    bundle(granted_scopes=[next(iter(REQUIRED_SCOPES))] * 3),
                    bundle(schema_version=True), bundle(client_secret="PRIVATE SYNTHETIC"),
                    bundle(extra="PRIVATE-SYNTHETIC"), b'{"schema_version":1,"schema_version":1}',
                    b"[]", b"", b"x" * (runtime.MAX_BUNDLE_BYTES + 1), b"\xff", "not-bytes"]
        for raw in variants:
            with self.subTest(kind=type(raw).__name__), self.assertRaisesRegex(
                    runtime.GoogleConfigurationError, "^google_credentials_invalid$"):
                runtime.parse_bundle(raw)

    def test_read_bundle_requires_linux_private_regular_exact_mount_and_closes_descriptor(self):
        class FakePath(PurePosixPath):
            def is_symlink(self):
                return False
        raw = bundle()
        info = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=1000, st_size=len(raw))
        fake_os = SimpleNamespace(name="posix", O_RDONLY=0, O_NOFOLLOW=1, O_NONBLOCK=2,
            open=Mock(return_value=55), fstat=Mock(return_value=info), geteuid=lambda: 1000,
            read=Mock(return_value=raw), close=Mock(), getenv=os.getenv)
        with patch.object(runtime, "os", fake_os), patch.object(runtime, "Path", FakePath):
            self.assertEqual(runtime.read_bundle("/run/secrets/google_credentials").expected_account,
                             SYNTHETIC_ACCOUNT)
            fake_os.close.assert_called_once_with(55)
            for mode, uid, size in ((stat.S_IFREG | 0o640, 1000, len(raw)),
                                    (stat.S_IFDIR | 0o600, 1000, len(raw)),
                                    (stat.S_IFREG | 0o600, 2020, len(raw)),
                                    (stat.S_IFREG | 0o600, 1000, 0),
                                    (stat.S_IFREG | 0o600, 1000, runtime.MAX_BUNDLE_BYTES + 1)):
                info.st_mode, info.st_uid, info.st_size = mode, uid, size
                with self.assertRaisesRegex(runtime.GoogleConfigurationError, "^google_credentials_unavailable$"):
                    runtime.read_bundle("/run/secrets/google_credentials")
            for path in ("relative", "/tmp/google_credentials", "/run/secrets/sub/google_credentials"):
                with self.assertRaises(runtime.GoogleConfigurationError):
                    runtime.read_bundle(path)
            fake_os.name = "nt"
            with self.assertRaises(runtime.GoogleConfigurationError):
                runtime.read_bundle("/run/secrets/google_credentials")

    def test_module_execution_does_not_read_environment_credentials_or_initialize_clients(self):
        source = Path(runtime.__file__).read_text(encoding="utf-8")
        with patch("os.getenv", side_effect=AssertionError("No import-time configuration")), \
             patch("os.open", side_effect=AssertionError("No import-time files")), \
             patch("google_client.GoogleClient", side_effect=AssertionError("No import-time client")), \
             patch("google_state.GoogleState", side_effect=AssertionError("No import-time database")):
            namespace = {"__name__": "synthetic_google_runtime"}
            exec(compile(source, "synthetic_google_runtime", "exec"), namespace)
        self.assertIn("start_google", namespace)


class GoogleRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-runtime.db"
        self.owner = 101
        self.identity = OwnerContextIdentity(101, 101)
        self.state = GoogleState(lambda: sqlite3.connect(self.path))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.client = SimpleNamespace(
            verify_account=AsyncMock(return_value={"emailAddress": SYNTHETIC_ACCOUNT, "historyId": "100"}),
            list_labels=AsyncMock(return_value={"labels": []}), close=AsyncMock())
        self.app = SimpleNamespace(bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()),
                                   job_queue=SimpleNamespace(run_repeating=Mock()))
        self.env = patch.dict(os.environ, {**IDENTITY_ENV, "SECRETARY_GOOGLE_ENABLED": "1", "SECRETARY_ENV": "staging",
                                          "GOOGLE_CREDENTIALS_FILE": "/run/secrets/synthetic"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for target, replacement in (("configured_owner", lambda: self.owner),):
            binding = patch.object(runtime.owner_commands, target, replacement)
            binding.start()
            self.addCleanup(binding.stop)
        for target, value in (("read_bundle", runtime.parse_bundle(bundle())),
                              ("GoogleState", self.state), ("GoogleClient", self.client)):
            binding = patch.object(runtime, target, return_value=value)
            mock = binding.start()
            setattr(self, target + "_mock", mock)
            self.addCleanup(binding.stop)
        for target in ("socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Offline test"))
            guard.start()
            self.addCleanup(guard.stop)

    async def start(self):
        with redirect_stdout(io.StringIO()) as output:
            await runtime.start_google(self.app)
        self.assertNotIn("PRIVATE-SYNTHETIC", output.getvalue())

    async def test_disabled_and_development_do_not_read_credentials_or_create_clients(self):
        for enabled, environment in (("0", "staging"), ("false", "production"), ("1", "dev"), ("1", "unknown")):
            with patch.dict(os.environ, {"SECRETARY_GOOGLE_ENABLED": enabled, "SECRETARY_ENV": environment}):
                await self.start()
            self.assertEqual(self.app.bot_data[runtime.STATUS_KEY], "disabled")
        self.read_bundle_mock.assert_not_called()
        self.GoogleClient_mock.assert_not_called()

    async def test_start_configures_once_reuses_generation_and_schedules_singleflight_poll(self):
        await self.start()
        service = runtime.current_service(self.app)
        self.assertIsNotNone(service)
        self.assertEqual(self.app.bot_data[runtime.STATUS_KEY], "connected")
        self.assertEqual(self.state.get_cursor(service.account), "100")
        first_generation = service.account.generation
        job = self.app.job_queue.run_repeating.call_args
        self.assertEqual(job.args, (runtime.poll_google,))
        self.assertEqual(job.kwargs["job_kwargs"], {"max_instances": 1})
        await runtime.stop_google(self.app)
        self.client.verify_account.return_value["historyId"] = "300"
        await self.start()
        current = runtime.current_service(self.app)
        self.assertEqual(current.account.generation, first_generation)
        self.assertEqual(self.state.get_cursor(current.account), "100")

    async def test_failed_initial_service_start_is_not_reported_connected_or_scheduled(self):
        self.client.list_labels.side_effect = GoogleError("quota", 429)
        await self.start()
        self.assertEqual(self.app.bot_data[runtime.STATUS_KEY], "unavailable")
        self.assertIsNone(runtime.current_service(self.app))
        self.app.job_queue.run_repeating.assert_not_called()
        self.client.close.assert_awaited_once()

    async def test_owner_change_after_verify_never_creates_account_or_background_job(self):
        async def verify():
            self.owner = 202
            return {"emailAddress": SYNTHETIC_ACCOUNT, "historyId": "100"}
        self.client.verify_account.side_effect = verify
        await self.start()
        self.GoogleState_mock.assert_not_called()
        self.app.job_queue.run_repeating.assert_not_called()
        self.client.close.assert_awaited_once()

    async def test_verification_and_cleanup_errors_leave_main_bot_available(self):
        self.client.verify_account.side_effect = RuntimeError("PRIVATE-SYNTHETIC-VERIFY")
        self.client.close.side_effect = RuntimeError("PRIVATE-SYNTHETIC-CLOSE")
        await self.start()
        self.assertEqual(self.app.bot_data[runtime.STATUS_KEY], "unavailable")
        self.assertNotIn(runtime.RUNTIME_KEY, self.app.bot_data)

    async def test_start_cancellation_closes_client_and_propagates_without_publishing_service(self):
        self.client.verify_account.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await runtime.start_google(self.app)
        self.client.close.assert_awaited_once()
        self.assertNotIn(runtime.RUNTIME_KEY, self.app.bot_data)

    async def test_current_service_rejects_stopping_owner_and_generation_change(self):
        await self.start()
        service = runtime.current_service(self.app)
        self.app.bot_data["owner_stopping"] = True
        self.assertIsNone(runtime.current_service(self.app))
        self.app.bot_data["owner_stopping"] = False
        self.owner = 202
        self.assertIsNone(runtime.current_service(self.app))
        self.owner = 101
        self.state.configure_account(self.identity, SYNTHETIC_ACCOUNT, verified_email=SYNTHETIC_ACCOUNT)
        self.assertIsNone(runtime.current_service(self.app))
        self.assertFalse(self.state.account_is_current(service.account))

    async def test_poll_failures_are_nonfatal_and_stop_closes_only_google(self):
        await self.start()
        service = runtime.current_service(self.app)
        service.poll_mail = AsyncMock(side_effect=RuntimeError("PRIVATE-SYNTHETIC-POLL"))
        with redirect_stdout(io.StringIO()) as output:
            await runtime.poll_google(SimpleNamespace(application=self.app))
        self.assertNotIn("PRIVATE-SYNTHETIC", output.getvalue())
        self.app.bot_data["unrelated"] = "preserved"
        await runtime.stop_google(self.app)
        self.assertEqual(self.app.bot_data["unrelated"], "preserved")
        self.client.close.assert_awaited_once()

    async def test_google_close_failure_cannot_abort_other_runtime_shutdown(self):
        await self.start()
        self.client.close.side_effect = RuntimeError("PRIVATE-SYNTHETIC-CLOSE")
        with redirect_stdout(io.StringIO()) as output:
            await runtime.stop_google(self.app)
        self.assertNotIn("PRIVATE-SYNTHETIC", output.getvalue())
        self.assertNotIn(runtime.RUNTIME_KEY, self.app.bot_data)


if __name__ == "__main__":
    unittest.main()
