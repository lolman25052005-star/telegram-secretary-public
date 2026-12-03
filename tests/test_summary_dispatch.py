"""Actual main registration/update queue with synthetic summaries and owner events."""
import asyncio
from contextlib import redirect_stdout
import io
from types import SimpleNamespace
import time
import unittest
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
import abuse_limits

from telegram.ext import Application, ApplicationBuilder, CommandHandler
import test_owner_integration as fixture

main, storage, runtime_module = fixture.main, fixture.storage, fixture.runtime_module


class SummaryDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.OwnerDispatchTests.asyncSetUp
    event = fixture.OwnerDispatchTests.event
    emit = fixture.OwnerDispatchTests.emit
    until = fixture.OwnerDispatchTests.until
    settle = fixture.OwnerDispatchTests.settle

    async def make_application(self):
        # main() owns a process-wide ledger in production. This fixture starts
        # many synthetic applications in one process: restore that singleton
        # before its temporary database disappears, and bind main's lazy import
        # to the same storage facade as its already-imported callbacks.
        limits = patch.object(abuse_limits, '_runtime', None)
        limits.start()
        self.addCleanup(limits.stop)
        app = await fixture.OwnerDispatchTests.make_application(self)
        app.bot.send_document = AsyncMock()
        app.handlers.clear()
        app.bot.get_business_connection.return_value.user.is_bot = False
        daily = SimpleNamespace(run_daily=Mock())
        with patch.object(ApplicationBuilder, 'build', return_value=app), \
             patch.object(main, 'HealthReportingBot', return_value=app.bot), \
             patch.object(main, 'reset_health'), \
             patch.dict('sys.modules', {'storage': storage}), \
             patch.object(Application, 'job_queue', new_callable=PropertyMock, return_value=daily), \
             patch.object(Application, 'run_polling') as polling, redirect_stdout(io.StringIO()):
            main.main()
        polling.assert_called_once()
        self.scheduled = [call.args[0] for call in daily.run_daily.call_args_list]
        self.assertEqual(len(self.scheduled), 3)
        registered = [handler for group in app.handlers.values() for handler in group
                      if isinstance(handler, CommandHandler) and 'summary' in handler.commands]
        self.assertEqual(len(registered), 1)
        self.assertIs(registered[0].callback, main.manual_summary)
        self.assertTrue(registered[0].block)
        self.assertEqual(app.update_processor.max_concurrent_updates, 1)
        self.assertIsNone(app.updater)
        return app

    async def start_queue(self):
        await self.app.start()
        self.addAsyncCleanup(self.app.stop)

    async def progress(self, signal):
        # A generous deadlock watchdog, not a filesystem latency assertion.
        try:
            await asyncio.wait_for(signal.wait(), 5)
        except TimeoutError:
            self.fail('Owner Business update remained blocked behind a manual summary')

    async def finish_summary(self):
        runtime = self.app.bot_data.get('summary_runtime')
        if runtime is not None and runtime.task is not None:
            await asyncio.wait_for(asyncio.shield(runtime.task), 5)
        await asyncio.sleep(0)

    def archive(self, number=1):
        storage.save_message('connection-a', 202, number, 202, 'Synthetic sender', None,
                             'Synthetic original', None, None, fixture.analysis())

    async def test_owner_pause_progresses_while_registered_manual_send_is_blocked(self):
        self.assertTrue(await self.app.bot_data['business_runtime']._trusted_connection(SimpleNamespace(bot=self.app.bot),'connection-a'))
        entered, release, owner_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
        business = self.app.bot_data['business_runtime']
        original_submit = business.submit
        def observe(kind, update, context, **kwargs):
            result = original_submit(kind, update, context, **kwargs)
            owner_seen.set()
            return result
        async def hold(**kwargs):
            entered.set()
            await release.wait()
        self.app.bot.send_message.side_effect = hold
        with patch.object(business, 'submit', side_effect=observe):
            await self.start_queue()
            try:
                await self.app.update_queue.put(self.event(1, '/summary'))
                await asyncio.wait_for(entered.wait(), 5)
                await self.app.update_queue.put(self.event(2, 'Сам отвечу', chat=202,
                                                          kind='business_message'))
                await self.progress(owner_seen)
                self.assertFalse(release.is_set())
                self.assertGreater(storage.owner_activity_until('connection-a', 202), time.time())
                self.assertEqual(self.app.update_queue.qsize(), 0)
            finally:
                release.set()
                await asyncio.wait_for(self.app.update_queue.join(), 5)
                await self.finish_summary()

    async def test_owner_pause_progresses_while_registered_summary_lookup_is_blocked(self):
        business=self.app.bot_data['business_runtime']
        self.assertTrue(await business._trusted_connection(SimpleNamespace(bot=self.app.bot),'connection-a'))
        self.archive()
        entered, release, owner_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
        connection = self.app.bot.get_business_connection.return_value
        async def lookup(identifier):
            entered.set()
            await release.wait()
            return connection
        self.app.bot.get_business_connection.side_effect = lookup
        business = self.app.bot_data['business_runtime']
        original_submit = business.submit
        def observe(kind, update, context, **kwargs):
            result = original_submit(kind, update, context, **kwargs)
            owner_seen.set()
            return result
        with patch.object(business, 'submit', side_effect=observe):
            await self.start_queue()
            try:
                await self.app.update_queue.put(self.event(1, '/summary'))
                await asyncio.wait_for(entered.wait(), 5)
                await self.app.update_queue.put(self.event(2, 'Сам отвечу', chat=202,
                                                          kind='business_message'))
                await self.progress(owner_seen)
                self.assertFalse(release.is_set())
                self.assertGreater(storage.owner_activity_until('connection-a', 202), time.time())
                self.app.bot.send_message.assert_not_awaited()
                self.assertEqual(len(storage.get_unsummarized_messages()), 1)
            finally:
                release.set()
                await asyncio.wait_for(self.app.update_queue.join(), 5)
                await self.finish_summary()

    async def test_queued_owner_takeover_suppresses_late_ai_while_summary_send_is_blocked(self):
        ai_entered, ai_release = asyncio.Event(), asyncio.Event()
        summary_entered, summary_release, owner_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
        await self.app.bot_data['business_runtime'].close()
        async def analyze(text):
            ai_entered.set()
            await ai_release.wait()
            return fixture.analysis()
        business = runtime_module.BusinessRuntime(analyze_async=analyze,
            archive=AsyncMock(return_value=(None, None)), notify=main.notify_important_message,
            edited=main.process_edited_business_message, deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=0, owner_pause_seconds=60))
        self.app.bot_data['business_runtime'] = business
        original_submit = business.submit
        def observe(kind, update, context, **kwargs):
            result = original_submit(kind, update, context, **kwargs)
            if update.business_message.from_user.id == 101:
                owner_seen.set()
            return result
        async def send(**kwargs):
            if 'business_connection_id' not in kwargs:
                summary_entered.set()
                await summary_release.wait()
        self.app.bot.send_message.side_effect = send
        self.app.bot.send_document.side_effect = send
        with patch.object(business, 'submit', side_effect=observe):
            await self.start_queue()
            try:
                await self.app.update_queue.put(self.event(1, 'Synthetic external question?',
                                                          user=202, chat=202, kind='business_message'))
                await asyncio.wait_for(ai_entered.wait(), 5)
                await self.app.update_queue.put(self.event(2, '/summary'))
                await asyncio.wait_for(summary_entered.wait(), 5)
                await self.app.update_queue.put(self.event(3, 'Сам отвечу', chat=202,
                                                          kind='business_message'))
                await self.progress(owner_seen)
                ai_release.set()
                await self.until(lambda: not business.tasks)
                self.assertFalse(summary_release.is_set())
                self.assertFalse(any('business_connection_id' in call.kwargs
                                     for call in self.app.bot.send_message.await_args_list))
            finally:
                ai_release.set()
                summary_release.set()
                await asyncio.wait_for(self.app.update_queue.join(), 5)
                await self.finish_summary()

    async def test_manual_and_scheduled_triggers_share_one_slot_without_duplicate_marks(self):
        self.archive()
        entered, release = asyncio.Event(), asyncio.Event()
        async def hold(**kwargs):
            entered.set()
            await release.wait()
        self.app.bot.send_document.side_effect = hold
        context = SimpleNamespace(application=self.app, bot=self.app.bot)
        await self.start_queue()
        try:
            await self.app.update_queue.put(self.event(1, '/summary'))
            await asyncio.wait_for(entered.wait(), 5)
            runtime = self.app.bot_data['summary_runtime']
            task = runtime.task
            with patch.object(main, 'complete_summary_report', wraps=main.complete_summary_report) as mark:
                for number in range(2, 34):
                    await self.app.update_queue.put(self.event(number, '/summary'))
                    await self.scheduled[number % 3](context)
                await asyncio.wait_for(self.app.update_queue.join(), 5)
                self.assertIs(runtime.task, task)
                self.assertTrue(runtime.active)
                self.app.bot.send_document.assert_awaited_once()
                self.app.bot.send_message.assert_not_awaited()
                mark.assert_not_called()
                self.assertEqual(len(storage.get_unsummarized_messages()), 1)
                release.set()
                await self.finish_summary()
                mark.assert_called_once()
            self.assertEqual(storage.get_unsummarized_messages(), [])
            self.assertFalse(runtime.active)
            self.assertIsNone(runtime.task)
        finally:
            release.set()
            await self.finish_summary()

    async def test_owner_change_during_lookup_never_retargets_or_marks(self):
        self.archive()
        entered, release = asyncio.Event(), asyncio.Event()
        connection = self.app.bot.get_business_connection.return_value
        async def lookup(identifier):
            entered.set()
            await release.wait()
            return connection
        self.app.bot.get_business_connection.side_effect = lookup
        await self.emit(self.event(1, '/summary'))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            storage.set_setting('owner_user_id', 303)
            storage.set_setting('notification_chat_id', 303)
            release.set()
            await self.finish_summary()
            self.app.bot.send_message.assert_not_awaited()
            self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        finally:
            release.set()
            await self.finish_summary()

    async def test_shutdown_cancels_lookup_preserves_rows_and_rejects_late_triggers(self):
        self.archive()
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def lookup(identifier):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.app.bot.get_business_connection.side_effect = lookup
        await self.emit(self.event(1, '/summary'))
        await asyncio.wait_for(entered.wait(), 5)
        runtime = self.app.bot_data['summary_runtime']
        await asyncio.wait_for(main.stop_all_runtimes(self.app), 5)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)
        context = SimpleNamespace(application=self.app, bot=self.app.bot)
        for callback in self.scheduled:
            await callback(context)
        await self.emit(self.event(2, '/summary'))
        self.app.bot.get_business_connection.assert_awaited_once()
        self.app.bot.send_message.assert_not_awaited()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    async def test_owner_snapshot_and_shutdown_before_child_first_step(self):
        self.archive()
        await self.app.process_update(self.event(1, '/summary'))
        runtime = self.app.bot_data['summary_runtime']
        # process_update itself has no IO to await for the legitimate command;
        # the scheduled child has not been given an event-loop step yet.
        storage.set_setting('owner_user_id', 303)
        storage.set_setting('notification_chat_id', 303)
        await self.finish_summary()
        self.app.bot.get_business_connection.assert_not_awaited()
        self.app.bot.send_message.assert_not_awaited()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        self.assertFalse(runtime.active)

    async def test_suppressed_send_cancellation_cannot_send_next_parts_or_mark(self):
        self.archive()
        storage.update_message_analysis(202, 1, fixture.analysis(summary='x' * 10000))
        entered, cancellation_seen = asyncio.Event(), asyncio.Event()
        async def send(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancellation_seen.set()
                return  # Model a transport completing after cancellation.
        self.app.bot.send_document.side_effect = send
        await self.emit(self.event(1, '/summary'))
        await asyncio.wait_for(entered.wait(), 5)
        runtime = self.app.bot_data['summary_runtime']
        with patch.object(main, 'complete_summary_report', wraps=main.complete_summary_report) as mark:
            await asyncio.wait_for(main.stop_all_runtimes(self.app), 5)
            self.assertTrue(cancellation_seen.is_set())
            self.app.bot.send_document.assert_awaited_once()
            mark.assert_not_called()
        self.assertTrue(runtime.closing)
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)


if __name__ == '__main__':
    unittest.main()
