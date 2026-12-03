"""Real PTB dispatch, temporary SQLite and deterministic six-second burst clock."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_business_runtime as fixture
from test_business_runtime import main, storage, runtime_module, analysis
from dialog_memory import DialogStore, DialogKey, OwnerCommand
import dialog_memory
from telegram import Message, Chat, User, Update


class DialogBusinessTests(unittest.IsolatedAsyncioTestCase):
    deleted_event = fixture.BusinessDispatchTests.deleted_event
    emit = fixture.BusinessDispatchTests.emit
    settle = fixture.BusinessDispatchTests.settle
    replies = fixture.BusinessDispatchTests.replies
    notices = fixture.BusinessDispatchTests.notices
    cleanup_runtime = fixture.BusinessDispatchTests.cleanup_runtime
    wait_until = fixture.BusinessDispatchTests.wait_until

    async def asyncSetUp(self):
        for name in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(name, side_effect=AssertionError('Offline test'))
            guard.start(); self.addCleanup(guard.stop)
        await fixture.BusinessDispatchTests.asyncSetUp(self)
        memory_storage = patch.object(dialog_memory, 'storage', storage)
        memory_storage.start(); self.addCleanup(memory_storage.stop)

    def new_runtime(self):
        self.memory = DialogStore(clock=lambda: self.now)
        self.tick = 0.0
        self.command_id = 9000
        self.dialog_ai = AsyncMock(return_value=analysis(dialog_summary='Подтверждённая краткая справка.'))
        self.bot.send_message.return_value = SimpleNamespace(message_id=7000)
        return runtime_module.BusinessRuntime(analyze=self.analyze, memory=self.memory,
            analyze_dialog=self.dialog_ai, archive=self.archive, notify=main.notify_important_message,
            edited=main.process_edited_business_message, deleted=main.process_deleted_business_messages,
            clock=lambda: self.now, monotonic=lambda: self.tick)

    def event(self, message_id=1, text='Первый вопрос?', *, owner=False, chat_id=202,
              edit=False, sender_bot=False, business_bot=False, chat_type='private', date=None, entities=None):
        message = Message(message_id, date or datetime.now(timezone.utc), Chat(chat_id, chat_type),
            from_user=User(101 if owner else chat_id, 'Synthetic', is_bot=sender_bot), text=text,
            business_connection_id='connection-a', entities=entities,
            sender_business_bot=User(999, 'Synthetic bot', is_bot=True) if business_bot else None,
            edit_date=datetime.now(timezone.utc) if edit else None)
        return Update(message_id, **{'edited_business_message' if edit else 'business_message': message})

    def key(self, chat=202):
        return DialogKey(101, 'connection-a', chat)

    async def intake(self):
        # Admission verifies previously unseen business connections before a
        # conversation may exist. Advance the fake clock only after that stage
        # and actual ingestion finish, never by pre-seeding a trusted connection.
        await self.wait_until(lambda: not getattr(self.runtime, '_ingress_queues', {})
            and all(not s.ingesting for s in self.runtime.conversations.values()))

    def advance(self, seconds=7):
        self.tick += seconds
        for state in self.runtime.conversations.values():
            state.wake.set()

    async def flush(self):
        await self.intake(); self.advance(); await self.settle()

    def change(self, chat=202, **changes):
        snapshot = self.memory.snapshot(self.key(chat))
        self.command_id += 1
        applied = self.memory.mutate_dialog(self.key(chat), OwnerCommand(999, 101, 101, self.command_id),
            expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision, **changes)
        self.assertTrue(applied)
        self.runtime.dialog_changed(101, 'connection-a', chat)

    async def test_six_seconds_restart_after_last_message_and_combine_burst(self):
        self.assertEqual(self.runtime._timing(101), (6.0, 900.0))
        await self.emit(self.event()); await self.intake()
        self.advance(5)
        await self.emit(self.event(2, 'Ещё уточнение?')); await self.intake()
        self.advance(5)
        # A scheduler barrier gives the worker a real chance to start if delay is wrong.
        await asyncio.sleep(.02)
        self.dialog_ai.assert_not_awaited()
        self.advance(1); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Первый вопрос?\n\nЕщё уточнение?')
        self.assertEqual(len(self.replies()), 1)

    async def test_summary_keeps_retained_human_and_delivered_reply_for_bounded_admission(self):
        await self.emit(self.event()); await self.flush()
        delivered = self.replies()[0]['text']
        await self.emit(self.event(7001, 'Следующий вопрос?')); await self.flush()
        request = self.dialog_ai.await_args.args[0]
        digest = __import__('json').loads(request.summary)
        self.assertEqual(digest['kind'], 'short_memory_v1')
        self.assertEqual(digest['source_count'], 2)
        self.assertEqual([item['role'] for item in digest['quotes']], ['human', 'assistant'])
        self.assertNotIn('Следующий вопрос?', request.summary)
        self.assertFalse(request.initial)
        # A summary advances its coverage marker but does not erase the retained
        # tail offered to the separate input-token admission gate. The incoming
        # burst itself must never appear twice in the request.
        self.assertEqual(request.history, (('human', 'Первый вопрос?', False),
                                           ('assistant', delivered, False)))
        self.assertEqual(request.text, 'Следующий вопрос?')
        self.analyze.assert_not_called()

    async def test_initial_history_uses_available_same_chat_then_is_consumed(self):
        for chat in (202, 303):
            storage.save_message('connection-a', chat, 500, chat, 'Synthetic', None,
                                 f'old-{chat}', None, None)
        await self.emit(self.event(501)); await self.flush()
        request = self.dialog_ai.await_args.args[0]
        self.assertTrue(request.initial)
        self.assertIn(('human', 'old-202', False), request.history)
        self.assertNotIn(('human', 'old-303', False), request.history)
        self.assertEqual(self.memory.snapshot(self.key()).initial, ())

    async def test_short_memory_budget_denial_does_not_start_main_reply(self):
        from claude_budget import ClaudeBudgetError
        with patch('short_memory.short_summary',AsyncMock(side_effect=ClaudeBudgetError('claude_monthly_limit'))):
            await self.emit(self.event()); await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(),[])
        self.assertTrue(any('бюджета Claude' in item.get('text','') for item in self.notices()))

    async def test_short_summary_and_main_reply_share_one_total_deadline(self):
        cancelled = asyncio.Event()
        async def summarize(*args, **kwargs):
            await asyncio.sleep(.1)
            return ''
        async def generate(request):
            try:
                await asyncio.sleep(2)
                return analysis()
            finally:
                cancelled.set()
        self.dialog_ai.side_effect = generate
        with patch('short_memory.short_summary',summarize), patch.object(runtime_module,'MAX_ASYNC_ANALYSIS_SECONDS',.4):
            await self.emit(self.event()); await self.flush()
        self.dialog_ai.assert_awaited_once()
        self.assertTrue(cancelled.is_set())
        self.assertEqual(self.replies(),[])
        self.assertTrue(any('не успел' in item.get('text','') for item in self.notices()))

    async def test_nonhuman_and_nonprivate_updates_never_reach_memory_or_ai(self):
        for event in (self.event(sender_bot=True), self.event(2, business_bot=True),
                      self.event(3, chat_type='group'), self.event(4, chat_type='channel')):
            await self.emit(event)
        await self.settle()
        self.assertEqual(self.memory.list_dialogs(101), ())
        self.dialog_ai.assert_not_awaited(); self.archive.assert_not_awaited()

    async def test_selected_dialog_harsh_and_manual_model_do_not_affect_other_human(self):
        for chat in (202, 303):
            self.memory.ensure_dialog(self.key(chat), 'Synthetic')
        self.change(style='harsh', mode='sol')
        await self.emit(self.event()); await self.flush()
        request = self.dialog_ai.await_args.args[0]
        self.assertTrue(request.harsh); self.assertEqual(request.mode, 'sol')
        self.assertEqual(request.grok_mode, 'aggressive_mock')
        await self.emit(self.event(2, chat_id=303)); await self.flush()
        request = self.dialog_ai.await_args.args[0]
        self.assertFalse(request.harsh); self.assertEqual(request.model, 'gpt-5.6-luna')

    async def test_grok_starts_at_same_clock_tick_but_other_dialog_keeps_six_seconds(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='harsh')
        await self.emit(self.event()); await self.settle()
        self.assertEqual(self.tick, 0.0)
        self.assertTrue(self.dialog_ai.await_args.args[0].harsh)
        self.assertEqual(len(self.replies()), 1)
        await self.emit(self.event(2, chat_id=303)); await self.intake()
        await asyncio.sleep(.02)
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.advance(6); await self.settle()
        self.assertFalse(self.dialog_ai.await_args.args[0].harsh)

    async def test_grok_answers_ack_but_normal_ack_and_commands_still_do_not_call_ai(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='harsh')
        await self.emit(self.event(text='ок')); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'ок')
        await self.emit(self.event(2, text='спасибо', chat_id=303)); await self.settle()
        await self.emit(self.event(3, text='/start')); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)

    async def test_grok_disable_during_provider_discards_reply_and_restores_normal_delay(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='harsh')
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Справка', suggested_reply='Старый резкий ответ')
        self.dialog_ai.side_effect = provider
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        self.change(style='normal'); release.set(); await self.settle()
        self.assertFalse(self.replies())
        self.dialog_ai.side_effect = None
        await self.emit(self.event(2)); await self.intake()
        await asyncio.sleep(.02)
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.advance(6); await self.settle()
        self.assertFalse(self.dialog_ai.await_args.args[0].harsh)
        self.assertEqual(len(self.replies()), 1)

    async def test_grok_keeps_owner_takeover_exclusion_and_no_duplicate_attempt(self):
        for chat in (202, 303):
            self.memory.ensure_dialog(self.key(chat), 'Synthetic')
        self.change(style='harsh')
        self.change(chat=303, style='harsh', excluded=True)
        await self.emit(self.event(10, owner=True)); await self.settle()
        await self.emit(self.event(11)); await self.settle()
        await self.emit(self.event(12, chat_id=303)); await self.settle()
        self.dialog_ai.assert_not_awaited()
        self.now += 901
        await self.emit(self.event(13)); await self.settle()
        await self.emit(self.event(13)); await self.settle()
        self.assertEqual(self.tick, 0.0)
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(len(self.replies()), 1)

    async def test_grok_owner_decision_uses_calm_disclosure_without_generated_promises(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='harsh')
        self.dialog_ai.return_value = analysis(dialog_summary='Вопрос о встрече',
            requires_owner_decision=True, suggested_reply='Обязательно приду завтра')
        await self.emit(self.event(text='Виктор придёт завтра?')); await self.settle()
        body = self.replies()[0]['text']
        self.assertEqual(body, runtime_module.HARSH_OWNER_DECISION_REPLY+'\n\n'+runtime_module.SIGNATURE)
        self.assertNotIn('приду', body)
        self.change(style='normal')
        await self.emit(self.event(2)); await self.flush()
        self.assertEqual(self.replies()[-1]['text'], runtime_module.OWNER_DECISION_REPLY+'\n\n'+runtime_module.SIGNATURE)

    async def test_grok_keeps_provider_slot_while_new_input_waits_and_only_latest_reply_sends(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='harsh')
        self.runtime.ai_slots = fixture.ObservedSemaphore(1)
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            if not entered.is_set():
                entered.set(); await release.wait()
            return analysis(dialog_summary='Справка', suggested_reply=request.text)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event(text='Первый вопрос?'))
        await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2, text='Уточнение?')); await self.intake()
        self.assertTrue(self.runtime.ai_slots.locked())
        self.assertEqual(self.dialog_ai.await_count, 1)
        release.set(); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 2)
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('Уточнение?', self.replies()[0]['text'])
        self.assertFalse(self.runtime.ai_slots.locked())

    async def test_manual_owner_activity_cancels_pending_and_pauses_fifteen_minutes(self):
        await self.emit(self.event()); await self.intake()
        await self.emit(self.event(2, 'Отвечу сам', owner=True)); await self.settle()
        self.assertEqual(storage.owner_activity_until('connection-a', 202), self.now + 900)
        self.dialog_ai.assert_not_awaited()
        self.assertIn(('owner','Отвечу сам'), [(e.role,e.text) for e in self.memory.snapshot(self.key()).recent])
        self.now += 901
        await self.emit(self.event(3, 'Позже можно уточнить?')); await self.flush()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn(('owner','Отвечу сам',False), self.dialog_ai.await_args.args[0].history)

    async def test_clear_during_provider_cannot_commit_send_or_retry_old_answer(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            entered.set(); await release.wait()
            return analysis(dialog_summary='Старая справка', importance=9)
        self.dialog_ai.side_effect = provider
        await self.emit(self.event()); await self.intake(); self.advance()
        await asyncio.wait_for(entered.wait(), 5)
        self.change(clear_memory=True)
        release.set(); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertFalse(self.replies()); self.assertFalse(self.notices())
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')
        self.assertEqual(self.memory.snapshot(self.key()).recent, ())

    async def test_clear_while_telegram_send_started_cannot_repopulate_or_notify(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.dialog_ai.return_value = analysis(dialog_summary='Справка', importance=9)
        async def send(**kwargs):
            entered.set(); await release.wait()
            return SimpleNamespace(message_id=7000)
        self.bot.send_message.side_effect = send
        await self.emit(self.event()); await self.intake(); self.advance()
        await asyncio.wait_for(entered.wait(), 5)
        self.change(clear_memory=True)
        release.set(); await self.settle()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.memory.snapshot(self.key()).recent, ())
        self.assertFalse(self.notices())

    async def test_legacy_archive_deletion_still_notifies_without_dialog_row(self):
        storage.save_message('connection-a', 202, 500, 202, 'Synthetic', None,
                             'Старый текст', None, None)
        await self.emit(self.deleted_event(500)); await self.settle()
        self.assertTrue(storage.get_message(202, 500)['deleted'])
        self.assertIn('Старый текст', '\n'.join(n['text'] for n in self.notices()))
        self.assertIsNone(self.memory.snapshot(self.key()))
        self.dialog_ai.assert_not_awaited()

    async def test_legacy_archive_edit_still_notifies_without_dialog_row(self):
        storage.save_message('connection-a', 202, 500, 202, 'Synthetic', None,
                             'Старый текст', None, None)
        await self.emit(self.event(500, 'Исправленный текст', edit=True)); await self.settle()
        self.assertEqual(storage.get_message(202, 500)['current_text'], 'Исправленный текст')
        self.assertTrue(self.notices()); self.dialog_ai.assert_not_awaited()

    async def test_positive_pause_keeps_corrected_owner_turn_in_its_original_position(self):
        await self.emit(self.event()); await self.flush()
        await self.emit(self.event(2, 'Буду в пятницу', owner=True)); await self.settle()
        await self.emit(self.event(3, 'Возьму документы', owner=True)); await self.settle()
        await self.emit(self.event(2, 'Буду в субботу', owner=True, edit=True)); await self.settle()
        entries = self.memory.export_snapshot(self.key()).retained
        self.assertEqual([(e.message_id,e.text) for e in entries if e.role=='owner'],
                         [(2,'Буду в субботу'),(3,'Возьму документы')])
        await self.emit(self.deleted_event(2)); await self.settle()
        self.assertNotIn(2, [e.message_id for e in self.memory.export_snapshot(self.key()).retained])

    async def test_clear_before_owner_child_first_step_does_not_restore_old_text(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        context = SimpleNamespace(bot=self.bot)
        # No await between admission and clear: the scheduled child has not run.
        self.runtime.submit('message', self.event(2, 'Старая реплика', owner=True), context)
        self.change(clear_memory=True)
        await self.settle()
        self.assertEqual(self.memory.snapshot(self.key()).recent, ())

    async def test_immediate_edit_replaces_queued_owner_text(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        context = SimpleNamespace(bot=self.bot)
        self.runtime.submit('message', self.event(10, 'Буду в пятницу', owner=True), context)
        self.runtime.submit('edit', self.event(10, 'Буду в субботу', owner=True, edit=True), context)
        await self.settle()
        entry, = self.memory.export_snapshot(self.key()).retained
        self.assertEqual((entry.message_id, entry.role, entry.text), (10, 'owner', 'Буду в субботу'))
        self.assertEqual(self.replies(), [])

    async def test_clear_while_intake_connection_lookup_waits_does_not_restore_input(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        entered, release = asyncio.Event(), asyncio.Event()
        async def lookup(*args):
            entered.set(); await release.wait(); return self.connection
        self.bot.get_business_connection.side_effect = lookup
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 5)
        self.change(clear_memory=True)
        release.set(); await self.settle()
        self.assertEqual(self.memory.snapshot(self.key()).recent, ())
        self.dialog_ai.assert_not_awaited()

    async def test_new_human_during_send_keeps_delivered_reply_and_important_notice(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.dialog_ai.side_effect = [analysis(dialog_summary='Первая справка', importance=9),
                                     analysis(dialog_summary='Новая справка')]
        async def send(**kwargs):
            if 'business_connection_id' in kwargs and not entered.is_set():
                entered.set(); await release.wait()
            return SimpleNamespace(message_id=7000 + self.bot.send_message.await_count)
        self.bot.send_message.side_effect = send
        await self.emit(self.event()); await self.intake(); self.advance()
        await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(7100, 'Дополнительный вопрос?')); await self.intake()
        release.set(); self.advance(); await self.settle()
        self.assertEqual(len(self.replies()), 2)
        self.assertEqual(len(self.notices()), 1)
        self.assertTrue(any(role == 'assistant' for role, _, _ in self.dialog_ai.await_args.args[0].history))

    async def test_edit_while_excluded_invalidates_old_summary_before_reenable(self):
        await self.emit(self.event()); await self.flush()
        self.change(excluded=True)
        await self.emit(self.event(1, 'Исправленные сведения', edit=True)); await self.settle()
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')
        self.change(excluded=False)
        self.assertNotIn('Первый вопрос?', [e.text for e in self.memory.snapshot(self.key()).recent])


if __name__ == '__main__':
    unittest.main()
