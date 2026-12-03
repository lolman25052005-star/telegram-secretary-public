"""Real PTB dispatch and temporary SQLite; all callbacks are synthetic/offline."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_voice_integration as fixture
from test_business_runtime import analysis, runtime_module, storage


class IdleStateTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.VoiceDispatchTests.asyncSetUp
    cleanup_runtime = fixture.VoiceDispatchTests.cleanup_runtime
    new_runtime = fixture.VoiceDispatchTests.new_runtime
    save_audio = fixture.VoiceDispatchTests.save_audio
    event = fixture.VoiceDispatchTests.event
    voice = fixture.VoiceDispatchTests.voice
    emit = fixture.VoiceDispatchTests.emit
    settle = fixture.VoiceDispatchTests.settle
    until = fixture.VoiceDispatchTests.until
    replies = fixture.VoiceDispatchTests.replies
    notices = fixture.VoiceDispatchTests.notices
    attempts = fixture.VoiceDispatchTests.attempts

    async def verify_connection(self):
        # These lifecycle cases exercise an already verified owner connection.
        # Unknown/foreign ingress is covered separately without seeding trust.
        self.assertTrue(await self.runtime._trusted_connection(SimpleNamespace(bot=self.bot),'connection-a'))
        self.bot.get_business_connection.reset_mock()

    def state(self, chat=202):
        return self.runtime.conversations[('connection-a', chat)]

    def assert_drained(self):
        self.assertEqual(len(self.runtime.conversations), 0)
        self.assertFalse(self.runtime.tasks)
        self.assertFalse(self.runtime.media_tasks)
        self.assertEqual(self.runtime.voice_jobs, 0)
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_128_acks_and_128_owner_only_events_leave_no_completed_states(self):
        await self.verify_connection()
        for chat in range(1000, 1128):
            await self.emit(self.event(1, 'ок', chat_id=chat))
        await self.settle()
        self.assertEqual(len(self.runtime.conversations), 0)
        for chat in range(2000, 2128):
            await self.emit(self.event(1, 'Отвечу сам', owner=True, chat_id=chat))
        await self.settle()
        self.assert_drained()
        self.assertEqual(storage.owner_activity_until('connection-a', 2127), self.now + 900)
        self.assertIsNotNone(storage.get_message(1127, 1))
        self.archive.assert_not_awaited()
        self.analyze.assert_not_called()
        self.transcribe.assert_not_awaited()

    async def test_owner_only_does_not_create_state_and_pause_survives_recreation(self):
        await self.verify_connection()
        await self.emit(self.event(1, 'Отвечу сам', owner=True))
        self.assertEqual(len(self.runtime.conversations), 0)
        self.bot.get_business_connection.assert_not_awaited()
        await self.emit(self.event(2, 'Вопрос во время паузы?'))
        await self.settle()
        self.assert_drained()
        self.analyze.assert_not_called()
        self.assertIsNone(storage.get_message(202, 2))
        self.bot.get_business_connection.assert_not_awaited()
        self.now += 901
        await self.emit(self.event(3, 'Новый вопрос после паузы?'))
        await self.settle()
        self.assert_drained()
        self.assertEqual(len(self.replies()), 1)
        self.analyze.assert_called_once()
        await self.emit(self.event(3, 'Новый вопрос после паузы?'))
        await self.settle()
        self.assert_drained()
        self.analyze.assert_called_once()  # Retirement does not erase durable claims.

    async def test_pending_debounce_is_retained_until_owner_invalidates_it(self):
        from dataclasses import replace
        self.runtime.policy = replace(self.runtime.policy, delay_seconds=60)
        self.runtime.monotonic = lambda: 0.0
        await self.emit(self.event())
        await self.until(lambda: ('connection-a',202) in self.runtime.conversations and bool(self.state().pending))
        state = self.state()
        self.assertFalse(self.runtime._retire(state))
        self.assertIs(self.state(), state)
        await self.emit(self.event(2, 'Сам отвечаю', owner=True))
        await self.settle()
        self.assert_drained()
        self.analyze.assert_not_called()

    async def test_blocked_intake_keeps_identity_and_owner_pause_until_lookup_finishes(self):
        await self.verify_connection()
        entered, release = asyncio.Event(), asyncio.Event()
        async def lookup(*args):
            entered.set()
            await release.wait()
            return self.connection
        self.bot.get_business_connection.side_effect = lookup
        try:
            await self.emit(self.event())
            await asyncio.wait_for(entered.wait(), 5)
            state = self.state()
            self.assertTrue(state.ingest_lock.locked())
            self.assertFalse(self.runtime._retire(state))
            await self.emit(self.event(2, 'Сам отвечаю', owner=True))
            self.assertIs(self.state(), state)
            self.assertGreater(storage.owner_activity_until(*state.key), self.now)
        finally:
            release.set()
        await self.settle()
        self.assert_drained()
        self.analyze.assert_not_called()

    async def test_media_without_reply_or_asr_retains_state_until_archive_callback(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.runtime.transcribe = None
        async def archive(message, context):
            entered.set()
            await release.wait()
            return await self.save_audio(message, context)
        self.archive.side_effect = archive
        try:
            await self.emit(self.voice(caption='ок'))
            await asyncio.wait_for(entered.wait(), 5)
            await self.until(lambda: self.state().ingesting == 0)
            state = self.state()
            self.assertFalse(state.pending)
            self.assertIsNone(state.worker)
            self.assertFalse(self.runtime._retire(state))
            self.runtime.connection_changed(self.connection)
            self.assertIs(self.state(), state)
        finally:
            release.set()
        await self.settle()
        self.assert_drained()
        self.assertIsNotNone(storage.get_message(202, 1)['media_path'])
        self.analyze.assert_not_called()
        self.transcribe.assert_not_awaited()

    async def test_asr_keeps_state_after_owner_clears_pending_then_retires_stale_result(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set()
            await release.wait()
            return 'Synthetic stale transcript'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(), 5)
            state = self.state()
            await self.emit(self.event(2, 'Сам отвечаю', owner=True))
            self.assertFalse(state.pending)
            self.assertFalse(self.runtime._retire(state))
            self.assertIs(self.state(), state)
            self.assertEqual(self.runtime.voice_jobs, 1)
        finally:
            release.set()
        await self.settle()
        self.assert_drained()
        self.assertEqual(self.attempts(), [(1, 1, 'reserved')])
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.analyze.assert_not_called()

    async def test_cancelled_reply_and_close_hold_state_until_shielded_ai_drains(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def analyze_async(text):
            entered.set()
            await release.wait()
            return analysis()
        self.runtime.analyze_async = analyze_async
        self.runtime.analyze = None
        try:
            await self.emit(self.event())
            await asyncio.wait_for(entered.wait(), 5)
            state = self.state()
            worker = state.worker
            await self.emit(self.event(2, 'Сам отвечаю', owner=True))
            worker.cancel()
            closing = asyncio.create_task(self.runtime.close())
            await self.until(lambda: self.runtime.closing)
            self.assertFalse(closing.done())
            self.assertFalse(worker.done())
            self.assertIs(self.state(), state)
            self.assertFalse(self.runtime._retire(state))
        finally:
            release.set()
        await asyncio.wait_for(closing, 5)
        self.assert_drained()
        self.assertFalse(self.replies())
        self.assertFalse([task for task in asyncio.all_tasks()
                          if task.get_name() == 'secretary-business-analysis'])

    async def test_notification_callback_keeps_state_after_reply_pending_is_empty(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.analyze.return_value = analysis(importance=8)
        async def notify(*args, **kwargs):
            self.assertEqual(kwargs['expected_owner'], 101)
            self.assertTrue(kwargs['owner_guard']())
            entered.set()
            await release.wait()
        self.runtime.notify = notify
        try:
            await self.emit(self.event())
            await asyncio.wait_for(entered.wait(), 5)
            state = self.state()
            self.assertFalse(state.pending)
            self.assertFalse(self.runtime._retire(state))
            await self.emit(self.event(2, 'Сам отвечаю', owner=True))
            self.assertIs(self.state(), state)
        finally:
            release.set()
        await self.settle()
        self.assert_drained()

    async def test_old_completion_callback_does_not_delete_replacement_state(self):
        entered, release = asyncio.Event(), asyncio.Event()
        old = self.runtime._state(('connection-a', 202))
        async def callback():
            entered.set()
            await release.wait()
        self.runtime._spawn(callback(), state=old, intake=True)
        await asyncio.wait_for(entered.wait(), 5)
        new = runtime_module.Conversation(old.key, owner_id=101)
        self.runtime.conversations[old.key] = new
        self.assertFalse(self.runtime._retire(old))
        release.set()
        await self.settle()
        self.assertIs(self.state(), new)
        self.assertEqual(old.ingesting, 0)
        self.assertFalse(old.tasks)
        self.assertTrue(self.runtime._retire(new))
        self.assert_drained()

    async def test_cancel_intake_before_first_step_releases_state_without_lookup(self):
        await self.verify_connection()
        self.runtime.submit('message', self.event(), SimpleNamespace(bot=self.bot))
        state = self.state()
        self.assertEqual(state.ingesting, 1)
        for task in tuple(self.runtime.tasks):
            task.cancel()
        await self.settle()
        self.assertEqual(state.ingesting, 0)
        self.assert_drained()
        self.bot.get_business_connection.assert_not_awaited()
        self.assertIsNone(storage.get_message(202, 1))

    async def test_cancel_reply_before_first_step_clears_pending_and_releases_state(self):
        original = self.runtime._spawn
        def spawn(coroutine, **kwargs):
            name = coroutine.cr_code.co_name
            task = original(coroutine, **kwargs)
            if name == '_reply_worker':
                task.cancel()
            return task
        with patch.object(self.runtime, '_spawn', side_effect=spawn):
            await self.emit(self.event())
            await self.settle()
        self.assert_drained()
        self.analyze.assert_not_called()
        self.assertIsNotNone(storage.get_message(202, 1))

    async def test_cancel_voice_before_first_step_releases_counters_but_keeps_archive(self):
        original = self.runtime._spawn
        def spawn(coroutine, **kwargs):
            name = coroutine.cr_code.co_name
            task = original(coroutine, **kwargs)
            if name == '_process_voice':
                task.cancel()
            return task
        with patch.object(self.runtime, '_spawn', side_effect=spawn):
            await self.emit(self.voice())
            await self.settle()
        self.assert_drained()
        self.assertIsNotNone(storage.get_message(202, 1)['media_path'])
        self.assertEqual(self.attempts(), [])
        self.transcribe.assert_not_awaited()
        self.analyze.assert_not_called()

    async def test_task_creation_failure_releases_state_and_intake_reservation(self):
        with patch.object(runtime_module.asyncio, 'create_task', side_effect=RuntimeError('synthetic creation failure')):
            with self.assertRaisesRegex(RuntimeError, 'synthetic creation failure'):
                self.runtime.submit('message', self.event(), SimpleNamespace(bot=self.bot))
        self.assert_drained()
        self.bot.get_business_connection.assert_not_awaited()

    async def test_reply_creation_failure_does_not_replay_abandoned_text_on_next_input(self):
        create = asyncio.create_task
        def failing_reply(coroutine, *args, **kwargs):
            if coroutine.cr_code.co_name == '_reply_worker':
                raise RuntimeError('synthetic reply creation failure')
            return create(coroutine, *args, **kwargs)
        with patch.object(runtime_module.asyncio, 'create_task', side_effect=failing_reply):
            await self.emit(self.event(1, 'Abandoned question before creation failure?'))
            await self.settle()
        self.assert_drained()
        self.analyze.assert_not_called()
        self.assertIsNotNone(storage.get_message(202, 1))
        await self.emit(self.event(2, 'New question after creation failure?'))
        await self.settle()
        self.assert_drained()
        self.analyze.assert_called_once_with('New question after creation failure?')
        self.assertEqual(len(self.replies()), 1)

    async def test_close_removes_idle_residue_only_after_all_work_is_drained(self):
        await self.emit(self.event(1, 'ок'))
        await self.settle()
        await self.emit(self.event(2, 'Сам отвечаю', owner=True, chat_id=303))
        await self.runtime.close()
        self.assert_drained()
        self.assertGreater(storage.owner_activity_until('connection-a', 303), self.now)


if __name__ == '__main__':
    unittest.main()
