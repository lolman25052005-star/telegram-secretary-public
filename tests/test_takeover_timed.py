"""Synthetic wall-clock races for durable owner takeover and expiring Grok modes."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_business_runtime as base
import test_dialog_business as dialogue
import test_voice_integration as voice_fixture
from test_business_runtime import analysis, runtime_module, storage


class TimedGrokRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = dialogue.DialogBusinessTests.asyncSetUp
    new_runtime = dialogue.DialogBusinessTests.new_runtime
    event = dialogue.DialogBusinessTests.event
    key = dialogue.DialogBusinessTests.key
    intake = dialogue.DialogBusinessTests.intake
    advance = dialogue.DialogBusinessTests.advance
    flush = dialogue.DialogBusinessTests.flush
    change = dialogue.DialogBusinessTests.change
    deleted_event = dialogue.DialogBusinessTests.deleted_event
    emit = dialogue.DialogBusinessTests.emit
    settle = dialogue.DialogBusinessTests.settle
    replies = dialogue.DialogBusinessTests.replies
    notices = dialogue.DialogBusinessTests.notices
    cleanup_runtime = dialogue.DialogBusinessTests.cleanup_runtime
    wait_until = dialogue.DialogBusinessTests.wait_until

    def enable(self, mode='aggressive_mock', chat=202):
        self.memory.ensure_dialog(self.key(chat), 'Synthetic')
        self.change(chat=chat, style=mode)
        return self.memory.snapshot(self.key(chat))

    async def test_three_modes_start_without_collection_but_keep_individual_manual_models(self):
        for index, grok_mode in enumerate(('mock', 'aggressive', 'aggressive_mock')):
            chat = 202 + index
            self.enable(grok_mode, chat)
            self.change(chat=chat, mode=('auto', 'luna', 'sol')[index])
            await self.emit(self.event(index + 1, chat_id=chat))
            await self.settle()
            request = self.dialog_ai.await_args.args[0]
            self.assertEqual(request.grok_mode, grok_mode)
            self.assertTrue(request.harsh)
            self.assertEqual(request.mode, ('auto', 'luna', 'sol')[index])
        self.assertEqual(self.tick, 0)
        self.assertEqual(len(self.replies()), 3)

    async def test_minimum_pause_applies_to_legacy_policy_options_and_environment(self):
        self.assertEqual(self.runtime._timing(101)[1], 900)
        self.runtime.memory = None
        self.runtime.policy = runtime_module.ReplyPolicy(owner_pause_seconds=30)
        self.assertEqual(self.runtime._timing(101)[1], 900)
        self.runtime.policy = runtime_module.ReplyPolicy(owner_pause_seconds=1800)
        self.assertEqual(self.runtime._timing(101)[1], 1800)
        with patch.dict('os.environ', {'SECRETARY_OWNER_PAUSE_SECONDS': '30'}):
            self.assertEqual(runtime_module.ReplyPolicy.from_environment().owner_pause_seconds, 900)

    async def test_latest_real_owner_message_extends_lock_but_duplicate_and_bot_output_do_not(self):
        owner = self.event(10, owner=True)
        await self.emit(owner); await self.settle()
        first_deadline = self.now + 900
        self.assertEqual(storage.owner_activity_until('connection-a', 202), first_deadline)
        self.now += 200
        await self.emit(owner)
        await self.emit(self.event(11, owner=True, business_bot=True))
        await self.settle()
        self.assertEqual(storage.owner_activity_until('connection-a', 202), first_deadline)
        await self.emit(self.event(12, owner=True)); await self.settle()
        self.assertEqual(storage.owner_activity_until('connection-a', 202), self.now + 900)
        self.assertEqual(storage.owner_activity_until('connection-a', 303), 0)
        self.dialog_ai.assert_not_awaited()

    async def test_delayed_owner_dates_count_from_sent_time_and_old_events_never_shorten_lock(self):
        sent = datetime.fromtimestamp(self.now - 120, timezone.utc)
        await self.emit(self.event(10, owner=True, date=sent)); await self.settle()
        self.assertEqual(storage.owner_activity_until('connection-a', 202), self.now + 780)
        old = datetime.fromtimestamp(self.now - 2000, timezone.utc)
        await self.emit(self.event(11, owner=True, date=old)); await self.settle()
        self.assertEqual(storage.owner_activity_until('connection-a', 202), self.now + 780)
        await self.emit(self.event(12, owner=True, chat_id=303, date=old)); await self.settle()
        self.assertLessEqual(storage.owner_activity_until('connection-a', 303), self.now)
        await self.emit(self.event(13, chat_id=303)); await self.flush()
        self.assertEqual(len(self.replies()), 1)

    async def test_missing_naive_and_future_owner_dates_use_conservative_receipt_time(self):
        for date in (None, 'invalid', datetime.fromtimestamp(self.now - 60),
                     datetime.fromtimestamp(self.now + 600, timezone.utc)):
            with self.subTest(date_type=type(date).__name__):
                event = SimpleNamespace(date=date, business_connection_id='connection-a',
                                        chat=SimpleNamespace(id=202))
                self.assertEqual(self.runtime._owner_pause_until(event, 101), self.now + 900)

    async def test_all_modes_drop_lock_time_input_before_any_network_or_ingestion(self):
        for index, mode in enumerate(('normal', 'mock', 'aggressive', 'aggressive_mock')):
            chat = 202 + index
            self.memory.ensure_dialog(self.key(chat), 'Synthetic')
            if mode != 'normal':
                self.change(chat=chat, style=mode)
            await self.emit(self.event(100 + index, owner=True, chat_id=chat)); await self.settle()
            self.bot.get_business_connection.reset_mock()
            dropped = self.event(200 + index, chat_id=chat)
            await self.emit(dropped); await self.settle()
            self.bot.get_business_connection.assert_not_awaited()
            self.now += 901
            await self.emit(dropped); await self.settle()
            self.assertIsNone(storage.get_message(chat, 200 + index))
            self.assertFalse(any(e.message_id == 200 + index for e in self.memory.snapshot(self.key(chat)).recent))
            self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())
        await self.emit(self.event(300, chat_id=205)); await self.flush()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(len(self.replies()), 1)

    async def test_slow_intake_keeps_only_pre_pause_history_without_resuming_its_reply(self):
        self.enable()
        entered, release = asyncio.Event(), asyncio.Event()
        async def slow_connection(_):
            entered.set(); await release.wait(); return self.connection
        self.bot.get_business_connection.side_effect = slow_connection
        await self.emit(self.event(1, 'Вопрос до моего ответа'))
        await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2, 'Уже ответил сам', owner=True))
        self.now += 1
        await self.emit(self.event(3, 'Написано во время паузы'))
        self.now += 900
        release.set(); await self.settle()
        self.assertEqual(storage.get_message(202, 1)['current_text'], 'Вопрос до моего ответа')
        self.assertIsNone(storage.get_message(202, 3))
        entries = self.memory.export_snapshot(self.key()).retained
        self.assertEqual([(e.message_id, e.role) for e in entries], [(1, 'human'), (2, 'owner')])
        self.dialog_ai.assert_not_awaited()
        self.archive.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_owner_during_paid_request_suppresses_result_even_after_900_seconds(self):
        self.enable('aggressive')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(_):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Stale summary', importance=9)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2, owner=True))
        self.now += 901
        release.set(); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertFalse(self.replies()); self.assertFalse(self.notices())
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')

    async def test_restart_preserves_lock_and_never_replays_the_claimed_suppressed_message(self):
        self.enable('mock')
        await self.emit(self.event(10, owner=True)); await self.settle()
        deadline = storage.owner_activity_until('connection-a', 202)
        await self.runtime.close()
        self.runtime = self.new_runtime()
        self.application.bot_data['business_runtime'] = self.runtime
        suppressed = self.event(11)
        await self.emit(suppressed); await self.settle()
        self.dialog_ai.assert_not_awaited()
        self.now = deadline + 1
        await self.emit(suppressed); await self.settle()
        self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(12)); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(len(self.replies()), 1)

    async def test_first_received_backlog_after_restart_drops_sent_during_pause_messages(self):
        self.enable('aggressive')
        sent_owner = datetime.fromtimestamp(self.now, timezone.utc)
        await self.emit(self.event(10, owner=True, date=sent_owner)); await self.settle()
        deadline = storage.owner_activity_until('connection-a', 202)
        sent_in_pause = datetime.fromtimestamp(self.now + 300, timezone.utc)
        await self.runtime.close()
        self.now = deadline + 60
        self.runtime = self.new_runtime()
        self.application.bot_data['business_runtime'] = self.runtime
        backlog = self.event(11, date=sent_in_pause)
        await self.emit(backlog); await self.settle()
        self.assertIsNone(storage.get_message(202, 11))
        self.dialog_ai.assert_not_awaited(); self.assertFalse(self.replies())
        current = datetime.fromtimestamp(self.now, timezone.utc)
        await self.emit(self.event(12, date=current)); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(len(self.replies()), 1)

    async def test_expiry_while_waiting_for_paid_slot_starts_no_provider_or_normal_fallback(self):
        for index, mode in enumerate(('mock', 'aggressive', 'aggressive_mock')):
            chat = 202 + index
            snapshot = self.enable(mode, chat)
            self.runtime.ai_slots = base.ObservedSemaphore(0)
            await self.emit(self.event(index + 1, chat_id=chat))
            await asyncio.wait_for(self.runtime.ai_slots.blocked.wait(), 5)
            self.now = snapshot.grok_expires_at
            self.runtime.ai_slots.release()
            await self.settle()
            self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_expiry_during_reply_permission_lookup_starts_no_provider(self):
        snapshot = self.enable('mock')
        entered, release = asyncio.Event(), asyncio.Event()
        count = 0
        async def connection(_):
            nonlocal count
            count += 1
            if count == 2:
                entered.set(); await release.wait()
            return self.connection
        self.bot.get_business_connection.side_effect = connection
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        release.set(); await self.settle()
        self.dialog_ai.assert_not_awaited(); self.assertFalse(self.replies())

    async def test_grok_expiry_during_initial_lookup_never_relabels_input_as_normal(self):
        snapshot = self.enable('aggressive')
        self.now = snapshot.grok_expires_at - 1
        entered, release = asyncio.Event(), asyncio.Event()
        async def connection(_):
            entered.set(); await release.wait()
            return self.connection
        self.bot.get_business_connection.side_effect = connection
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        release.set()
        await self.flush()
        self.assertIsNotNone(storage.get_message(202, 1))
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies()); self.assertFalse(self.notices())
        # A new post-expiry input uses the ordinary path. The old event is not
        # replayed, even when it is delivered again alongside that new input.
        self.bot.get_business_connection.side_effect = None
        await self.emit(self.event())
        await self.emit(self.event(2, 'Новый вопрос после таймера?'))
        await self.flush()
        self.assertEqual(self.dialog_ai.await_count, 1)
        request = self.dialog_ai.await_args.args[0]
        self.assertEqual((request.grok_mode, request.text), ('normal', 'Новый вопрос после таймера?'))

    async def test_new_normal_input_during_old_grok_call_does_not_replay_expired_burst(self):
        snapshot = self.enable('aggressive_mock')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            if request.grok_mode != 'normal':
                entered.set(); await release.wait()
            return analysis(dialog_summary='Current only', importance=3)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        await self.emit(self.event(2, 'Новый обычный вопрос?'))
        await self.intake()
        self.advance()
        release.set(); await self.settle()
        requests = [call.args[0] for call in self.dialog_ai.await_args_list]
        self.assertEqual([(request.grok_mode, request.text) for request in requests],
                         [('aggressive_mock', 'Первый вопрос?'), ('normal', 'Новый обычный вопрос?')])
        self.assertEqual(len(self.replies()), 1)

    async def test_unknown_grok_admission_read_archives_without_ordinary_fallback(self):
        self.enable('mock')
        original = self.memory.snapshot
        failed = False
        def once(key):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError('synthetic unavailable settings')
            return original(key)
        with patch.object(self.memory, 'snapshot', side_effect=once):
            await self.emit(self.event()); await self.flush()
        self.assertIsNotNone(storage.get_message(202, 1))
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_expiry_between_loop_lease_check_and_preparation_cannot_start_normal_ai(self):
        snapshot = self.enable('mock')
        def expiry_inside_delay(state):
            self.now = snapshot.grok_expires_at
            return 0.0
        with patch.object(self.runtime, '_reply_delay', side_effect=expiry_inside_delay):
            await self.emit(self.event()); await self.settle()
        self.assertIsNotNone(storage.get_message(202, 1))
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_unknown_admission_during_paid_grok_does_not_retry_earlier_input(self):
        self.enable('aggressive')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Stale summary')
        self.dialog_ai.side_effect = provider
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        original = self.memory.snapshot
        failed = False
        def once(key):
            nonlocal failed
            if not failed:
                failed = True
                raise RuntimeError('synthetic unavailable settings')
            return original(key)
        with patch.object(self.memory, 'snapshot', side_effect=once):
            await self.emit(self.event(2, 'Новый вопрос с недоступными настройками?'))
            await self.intake()
        release.set(); await self.settle()
        self.dialog_ai.assert_awaited_once()
        self.assertIsNotNone(storage.get_message(202, 2))
        self.assertFalse(self.replies())

    async def test_expiry_between_analysis_child_schedule_and_provider_never_retries(self):
        snapshot = self.enable()
        original = self.runtime._run_analysis
        async def expire(*args):
            self.now = snapshot.grok_expires_at
            return await original(*args)
        self.runtime._run_analysis = expire
        await self.emit(self.event()); await self.settle()
        self.dialog_ai.assert_not_awaited(); self.assertFalse(self.replies())

    async def test_expiry_during_model_discards_summary_reply_and_notification(self):
        snapshot = self.enable('aggressive')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(_):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Expired summary', importance=9)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        release.set(); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.memory.snapshot(self.key()).style, 'normal')
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')
        self.assertFalse(self.replies()); self.assertFalse(self.notices())

    async def test_expiry_immediately_before_send_and_inside_started_send_blocks_stale_followups(self):
        snapshot = self.enable()
        self.dialog_ai.return_value = analysis(dialog_summary='Allowed summary', importance=9)
        original = runtime_module.update_message_analysis
        def expire_before_send(*args):
            original(*args)
            self.now = snapshot.grok_expires_at
        with patch.object(runtime_module, 'update_message_analysis', expire_before_send):
            await self.emit(self.event()); await self.settle()
        self.assertFalse(self.replies()); self.assertFalse(self.notices())
        snapshot = self.enable('mock')
        async def expire_during_send(**kwargs):
            self.now = snapshot.grok_expires_at
            return SimpleNamespace(message_id=7001)
        self.bot.send_message.side_effect = expire_during_send
        await self.emit(self.event(2)); await self.settle()
        self.assertEqual(len(self.replies()), 1)  # Already-started Telegram send is not recalled.
        self.assertFalse(self.notices())
        self.assertFalse(any(e.role == 'assistant' for e in self.memory.snapshot(self.key()).recent))

    async def test_expiry_inside_summary_commit_cannot_normalize_an_old_grok_reply(self):
        snapshot = self.enable('aggressive')
        self.dialog_ai.return_value = analysis(dialog_summary='Summary accepted before expiry', importance=9)
        original = self.memory.commit_summary
        def expire_in_commit(*args):
            result = original(*args)
            self.now = snapshot.grok_expires_at
            return result
        with patch.object(self.memory, 'commit_summary', side_effect=expire_in_commit):
            await self.emit(self.event()); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.memory.snapshot(self.key()).style, 'normal')
        self.assertFalse(self.replies())
        self.assertFalse(self.notices())

    async def test_expiry_inside_assistant_remember_cannot_normalize_an_old_grok_notice(self):
        snapshot = self.enable('mock')
        self.dialog_ai.return_value = analysis(dialog_summary='Current summary', importance=9)
        original = self.memory.remember
        def expire_in_remember(key, message_id, role, text, **kwargs):
            result = original(key, message_id, role, text, **kwargs)
            if role == 'assistant':
                self.now = snapshot.grok_expires_at
            return result
        with patch.object(self.memory, 'remember', side_effect=expire_in_remember):
            await self.emit(self.event()); await self.settle()
        self.assertEqual(len(self.replies()), 1)  # Reply began before expiry.
        self.assertEqual(self.memory.snapshot(self.key()).style, 'normal')
        self.assertFalse(self.notices())

    async def test_owner_identity_change_during_grok_request_blocks_all_delivery(self):
        self.enable()
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(_):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Old owner', importance=9)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(), 5)
        storage.set_setting('owner_user_id', 404)
        self.now += 901
        release.set(); await self.settle()
        self.assertFalse(self.replies()); self.assertFalse(self.notices())


class TimedTakeoverVoiceTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = voice_fixture.VoiceDispatchTests.asyncSetUp
    new_runtime = voice_fixture.VoiceDispatchTests.new_runtime
    cleanup_runtime = voice_fixture.VoiceDispatchTests.cleanup_runtime
    event = voice_fixture.VoiceDispatchTests.event
    voice = voice_fixture.VoiceDispatchTests.voice
    deleted_event = voice_fixture.VoiceDispatchTests.deleted_event
    replies = voice_fixture.VoiceDispatchTests.replies
    notices = voice_fixture.VoiceDispatchTests.notices
    emit = voice_fixture.VoiceDispatchTests.emit
    settle = voice_fixture.VoiceDispatchTests.settle
    save_audio = voice_fixture.VoiceDispatchTests.save_audio

    async def test_voice_arriving_in_lock_is_not_ingested_or_replayed_after_expiry(self):
        await self.emit(self.event(10, owner=True)); await self.settle()
        self.bot.get_business_connection.reset_mock()
        dropped = self.voice()
        await self.emit(dropped); await self.settle()
        self.bot.get_business_connection.assert_not_awaited()
        self.now += 901
        await self.emit(dropped); await self.settle()
        self.assertIsNone(storage.get_message(202, 1))
        self.archive.assert_not_awaited()
        self.transcribe.assert_not_awaited(); self.analyze.assert_not_called()
        self.assertFalse(self.replies())

    async def test_owner_during_paid_asr_still_discards_text_after_pause_expiry(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set(); await release.wait(); return 'Synthetic late speech'
        self.transcribe.side_effect = transcribe
        await self.emit(self.voice()); await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2, owner=True))
        self.now += 901
        release.set(); await self.settle()
        self.transcribe.assert_awaited_once(); self.analyze.assert_not_called()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertIsNotNone(storage.get_message(202, 1)['media_path'])
        self.assertFalse(self.replies())


if __name__ == '__main__':
    unittest.main()
