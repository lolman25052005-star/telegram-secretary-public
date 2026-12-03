"""Actual private-owner callbacks, synthetic PTB/SQLite, no credential reads."""
import asyncio
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import Application

import owner_commands as commands
import owner_api
import storage
from owner_tasks import OwnerPolicy, OwnerRequest


class OwnerNoticeLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "synthetic.sqlite"
        db_patch = patch.object(storage, "DB_PATH", self.db)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        storage.initialize_storage()
        storage.set_setting("owner_user_id", 101)
        self.policy = patch.object(commands, "policy_from_environment", return_value=OwnerPolicy(enabled=True))
        self.policy_mock = self.policy.start()
        self.addCleanup(self.policy.stop)
        api_patch = patch.object(owner_api, "create_client", side_effect=AssertionError("AI client forbidden"))
        self.api_factory = api_patch.start()
        self.addCleanup(api_patch.stop)
        self.bot = SimpleNamespace(id=999, username="SyntheticSecretary", initialize=AsyncMock(),
                                   shutdown=AsyncMock(), send_message=AsyncMock())
        self.app = Application.builder().bot(self.bot).updater(None).job_queue(None).build()
        commands.register_owner_handler(self.app)
        self.errors = []
        async def error(update, context):
            self.errors.append(type(context.error).__name__)
        self.app.add_error_handler(error)
        await self.app.initialize()
        self.addAsyncCleanup(self.close_app)
        self.original_create = asyncio.create_task
        self.failed = []
        self.addCleanup(self.cleanup_failed)

    async def close_app(self):
        await commands.stop_owner_runtime(self.app)
        await self.app.shutdown()

    def cleanup_failed(self):
        # Baseline reproductions are intentionally broken, but never leak warnings.
        for coroutine in self.failed:
            coroutine.close()

    def request(self, message_id=1):
        return OwnerRequest(999, 101, 101, message_id, "Synthetic task")

    def event(self, message_id=1, text="/ask Synthetic task"):
        entity = MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text.split()[0]))
        message = Message(message_id, datetime.now(timezone.utc), Chat(101, "private"),
                          from_user=User(101, "Synthetic", is_bot=False), text=text, entities=[entity])
        message.set_bot(self.bot)
        update = Update(message_id, message=message)
        update.set_bot(self.bot)
        return update

    def fail_notice(self, coroutine, *args, **kwargs):
        if kwargs.get("name") == "secretary-owner-notice":
            self.failed.append(coroutine)
            raise RuntimeError("synthetic-private-scheduling-detail")
        return self.original_create(coroutine, *args, **kwargs)

    def fail_all(self, coroutine, *args, **kwargs):
        self.failed.append(coroutine)
        raise RuntimeError("synthetic-private-global-factory-detail")

    async def settle_notices(self):
        tasks = tuple(self.app.bot_data.get("owner_notice_tasks", ()))
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 5)
        await asyncio.sleep(0)  # Completion callback checkpoint, not a timed ordering assumption.
        self.assertFalse(self.app.bot_data.get("owner_notice_tasks", set()))

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db:
            return dict(db.execute("SELECT message_id,status FROM owner_task_attempts"))

    async def test_direct_failure_closes_unstarted_coroutine_without_output(self):
        error = None
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output), \
             patch.object(asyncio, "create_task", self.fail_notice):
            try:
                commands.queue_notice(self.app, self.request(), "Synthetic notice")
            except Exception as caught:
                error = type(caught).__name__
        self.assertIsNone(error)
        self.assertEqual(len(self.failed), 1)
        self.assertIsNone(self.failed[0].cr_frame)
        self.assertEqual(output.getvalue(), "")
        await self.settle_notices()
        self.bot.send_message.assert_not_awaited()

    async def test_baseexception_cleanup_then_rethrows_same_object(self):
        class StopNotice(BaseException):
            pass
        stop = StopNotice("synthetic-stop")
        def fail(coroutine, *args, **kwargs):
            self.failed.append(coroutine)
            raise stop
        with patch.object(asyncio, "create_task", fail):
            try:
                commands.queue_notice(self.app, self.request(), "Synthetic")
            except StopNotice as caught:
                self.assertIs(caught, stop)
            else:
                self.fail("Control BaseException was swallowed")
        self.assertIsNone(self.failed[0].cr_frame)
        await self.settle_notices()

    async def test_cancelled_error_during_creation_is_not_swallowed(self):
        cancelled = asyncio.CancelledError()
        def fail(coroutine, *args, **kwargs):
            self.failed.append(coroutine)
            raise cancelled
        with patch.object(asyncio, "create_task", fail):
            with self.assertRaises(asyncio.CancelledError) as caught:
                commands.queue_notice(self.app, self.request(), "Synthetic")
        self.assertIs(caught.exception, cancelled)
        self.assertIsNone(self.failed[0].cr_frame)
        await self.settle_notices()

    async def test_failed_notice_does_not_reappear_with_next_fresh_notice(self):
        with patch.object(asyncio, "create_task", self.fail_notice):
            try:
                commands.queue_notice(self.app, self.request(), "Old synthetic notice")
            except RuntimeError:
                pass  # Baseline failure remains visible through the coroutine assertion.
        self.assertIsNone(self.failed[0].cr_frame)
        commands.queue_notice(self.app, self.request(2), "Fresh synthetic notice")
        await self.settle_notices()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs["text"], "Fresh synthetic notice")

    async def test_existing_live_notice_survives_other_creation_failure(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(**kwargs):
            entered.set()
            await release.wait()
        self.bot.send_message.side_effect = send
        commands.queue_notice(self.app, self.request(), "Existing")
        await asyncio.wait_for(entered.wait(), 5)
        existing, = self.app.bot_data["owner_notice_tasks"]
        with patch.object(asyncio, "create_task", self.fail_notice):
            commands.queue_notice(self.app, self.request(2), "Failed")
        self.assertEqual(self.app.bot_data["owner_notice_tasks"], {existing})
        self.assertFalse(existing.done())
        release.set()
        await self.settle_notices()
        self.bot.send_message.assert_awaited_once()

    async def test_quota_two_and_shutdown_dont_construct_coroutines(self):
        commands.queue_notice(self.app, self.request(), "One")
        commands.queue_notice(self.app, self.request(2), "Two")
        original = set(self.app.bot_data["owner_notice_tasks"])
        with patch.object(asyncio, "create_task", self.fail_notice):
            commands.queue_notice(self.app, self.request(3), "Third")
        self.assertEqual(self.failed, [])
        self.assertEqual(self.app.bot_data["owner_notice_tasks"], original)
        await commands.stop_owner_runtime(self.app)
        with patch.object(asyncio, "create_task", self.fail_notice):
            commands.queue_notice(self.app, self.request(4), "After stop")
        self.assertEqual(self.failed, [])
        self.assertTrue(all(t.done() for t in original))
        self.bot.send_message.assert_not_awaited()

    async def test_prestart_cancel_cleanup_keeps_next_notice_available(self):
        commands.queue_notice(self.app, self.request(), "Cancelled")
        task, = self.app.bot_data["owner_notice_tasks"]
        task.cancel()
        await self.settle_notices()
        self.bot.send_message.assert_not_awaited()
        commands.queue_notice(self.app, self.request(2), "Fresh")
        await self.settle_notices()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs["text"], "Fresh")

    async def test_owner_change_before_delivery_still_denies_notice(self):
        commands.queue_notice(self.app, self.request(), "Old owner")
        storage.set_setting("owner_user_id", 202)
        await self.settle_notices()
        self.bot.send_message.assert_not_awaited()

    async def test_send_failure_has_no_retry_or_private_error_output(self):
        self.bot.send_message.side_effect = RuntimeError("synthetic-private-network-detail")
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            commands.queue_notice(self.app, self.request(), "Synthetic")
            await self.settle_notices()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(output.getvalue(), "")

    async def test_actual_ask_fallback_does_not_escape_failed_notice_creation(self):
        with patch.object(commands, "owner_runtime", side_effect=RuntimeError("synthetic-private-storage")), \
             patch.object(asyncio, "create_task", self.fail_notice):
            await self.app.process_update(self.event())
        self.assertFalse(self.errors)
        self.assertEqual(len(self.failed), 1)
        self.assertIsNone(self.failed[0].cr_frame)
        self.bot.send_message.assert_not_awaited()
        self.api_factory.assert_not_called()

    async def test_actual_disabled_ask_no_double_fallback_on_global_failure(self):
        self.policy_mock.return_value = OwnerPolicy(enabled=False)
        with patch.object(asyncio, "create_task", self.fail_all):
            await self.app.process_update(self.event())
        self.assertFalse(self.errors)
        self.assertEqual(len(self.failed), 1)
        self.assertTrue(all(c.cr_frame is None for c in self.failed))
        self.assertNotIn("owner_runtime", self.app.bot_data)
        self.bot.send_message.assert_not_awaited()
        self.api_factory.assert_not_called()

    async def test_actual_ask_with_queue_fix_and_global_factory_failure(self):
        # The support owner_tasks is the separately reviewed lifecycle prerequisite.
        with patch.object(asyncio, "create_task", self.fail_all):
            await self.app.process_update(self.event())
        self.assertFalse(self.errors)
        self.assertEqual(len(self.failed), 2)  # Assigned worker + its one fixed failure notice.
        self.assertTrue(all(c.cr_frame is None for c in self.failed))
        runtime = self.app.bot_data["owner_runtime"]
        await asyncio.wait_for(runtime.queue.join(), 5)
        self.assertFalse(runtime.queue.workers)
        self.assertEqual(self.rows(), {1: "storage_failed"})
        self.api_factory.assert_not_called()
        self.bot.send_message.assert_not_awaited()
        commands.queue_notice(self.app, self.request(2), "Fresh notice after factory recovers")
        await self.settle_notices()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.rows(), {1: "storage_failed"})


if __name__ == "__main__":
    unittest.main()
