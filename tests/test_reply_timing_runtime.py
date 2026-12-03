"""Actual PTB intake/delivery with synthetic clocks and no external calls."""
import asyncio
from contextlib import closing, contextmanager
from types import SimpleNamespace
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Document, Message, PhotoSize, Update, User, Video, VideoNote, Voice

import test_personalized_runtime as fixture
from privacy_vault import PrivacyVault


class ReplyTimingRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.PersonalizedRuntimeTests.asyncSetUp
    new_runtime=fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime=fixture.PersonalizedRuntimeTests.cleanup_runtime
    result=fixture.PersonalizedRuntimeTests.result
    event=fixture.PersonalizedRuntimeTests.event
    emit=fixture.PersonalizedRuntimeTests.emit
    intake=fixture.PersonalizedRuntimeTests.intake
    settle=fixture.PersonalizedRuntimeTests.settle
    wait_until=fixture.PersonalizedRuntimeTests.wait_until
    replies=fixture.PersonalizedRuntimeTests.replies
    notices=fixture.PersonalizedRuntimeTests.notices
    advance=fixture.PersonalizedRuntimeTests.advance
    key=fixture.PersonalizedRuntimeTests.key
    change=fixture.PersonalizedRuntimeTests.change

    def timing(self, chat=None, notify=True, **changes):
        if chat is None:
            p=self.personal.global_reply_timing(101)
            result=self.personal.configure_reply_timing(101,expected_revision=p.revision,
                expected_effective=p,changes=changes)
        else:
            key=self.key(chat);p=self.personal.reply_timing(key)
            result=self.personal.configure_dialog_timing(key,expected_revision=p.revision,
                expected_global_revision=p.global_revision,expected_effective=p,changes=changes)
        if notify:self.runtime.reply_timing_changed(101,'connection-a' if chat else None,chat)
        return result

    async def wait_clock(self,seconds):
        self.advance(seconds);await asyncio.sleep(.025)

    @contextmanager
    def blocked_call(self):
        entered,release=asyncio.Event(),asyncio.Event()
        # Runtime shutdown deliberately drains an already-started provider. A
        # failed assertion/cancellation must never strand our deadline-free fake.
        self.addCleanup(release.set)
        try:
            yield entered,release
        finally:
            release.set()

    async def reached_barrier(self,entered):
        # These offline calls only yield to immediate mocks and local SQLite.
        # Bound scheduler turns, not disk latency: slow synchronous ingestion
        # must not expire a timer before its ready callback gets a loop turn.
        for _ in range(100):
            if entered.is_set():
                return
            await asyncio.sleep(0)
        self.assertTrue(entered.is_set(),'Synthetic call did not reach its barrier')

    async def test_zero_wait_still_collects_six_seconds_from_last_message(self):
        self.timing(normal_wait_seconds=0,burst_seconds=6)
        await self.emit(self.event());await self.intake()
        await self.wait_clock(5)
        self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(2,'Продолжение вопроса'));await self.intake()
        await self.wait_clock(5);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Первый вопрос?\n\nПродолжение вопроса')

    async def test_both_zero_remove_artificial_wait_without_skipping_guards(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0)
        await self.emit(self.event());await self.settle()
        self.dialog_ai.assert_awaited_once();self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.tick,0)

    async def test_late_series_extends_only_collection_beyond_first_owner_wait(self):
        self.timing(normal_wait_seconds=10,burst_seconds=6)
        await self.emit(self.event());await self.intake();self.advance(9)
        await self.emit(self.event(2,'Второе уточнение'));await self.intake()
        await self.wait_clock(1);self.dialog_ai.assert_not_awaited()
        await self.wait_clock(4);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle();self.assertEqual(len(self.replies()),1)

    async def test_thanks_while_waiting_keeps_the_unanswered_question_and_order(self):
        self.timing(normal_wait_seconds=10,burst_seconds=0)
        await self.emit(self.event());await self.intake();self.advance(4)
        await self.emit(self.event(2,'Спасибо!'));await self.intake()
        await self.wait_clock(5);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Первый вопрос?\n\nСпасибо!')
        self.assertEqual(len(self.replies()),1)

    async def test_lone_ack_and_command_do_not_create_paid_reply_after_wait(self):
        self.timing(normal_wait_seconds=10,burst_seconds=0)
        await self.emit(self.event(1,'Спасибо!'));await self.intake()
        self.advance(11);await self.settle();self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(2));await self.intake();self.advance(1)
        await self.emit(self.event(3,'/stop'));await self.intake()
        self.advance(11);await self.settle();self.dialog_ai.assert_not_awaited()

    async def test_private_recipient_stealth_uses_its_wait_and_auto_default(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        binding=patch('privacy_vault.storage',fixture.storage)
        binding.start();self.addCleanup(binding.stop)
        self.runtime.privacy=PrivacyVault()
        revision=self.runtime.privacy.overview(101,'connection-a')['revision']
        self.runtime.privacy.set_recipient(self.key(),expected_revision=revision,stealth=True)
        self.timing(normal_wait_seconds=30,stealth_wait_seconds=2,burst_seconds=0)
        await self.emit(self.event());await self.intake()
        await self.wait_clock(1);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_args.args[0].model,'gpt-5.6-luna')

    async def test_legacy_grok_zero_does_not_override_new_owner_wait(self):
        self.memory.ensure_dialog(self.key(),'Synthetic');self.change(style='aggressive_mock')
        self.timing(normal_wait_seconds=10,burst_seconds=0)
        await self.emit(self.event());await self.intake()
        await self.wait_clock(9);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle();self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_args.args[0].grok_style,'aggressive_mock')

    async def test_grok_expiry_during_long_wait_does_not_fallback_or_extend_lease(self):
        self.memory.ensure_dialog(self.key(),'Synthetic');self.change(style='aggressive_mock')
        self.timing(normal_wait_seconds=1201,burst_seconds=0)
        await self.emit(self.event());await self.intake()
        self.advance(1201);await self.settle()
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_off_archives_and_resume_never_replays_suppressed_message(self):
        self.timing(auto_enabled=False,normal_wait_seconds=0,burst_seconds=0)
        old=self.event()
        await self.emit(old);await self.settle()
        self.dialog_ai.assert_not_awaited();self.assertIsNotNone(fixture.storage.get_message(202,1))
        self.advance(1);self.timing(auto_enabled=True)
        await self.emit(old);await self.settle()
        self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(2));await self.settle();self.assertEqual(len(self.replies()),1)

    async def test_owner_reply_cancels_zero_delay_inflight_generation(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=0,stealth_owner_pause_seconds=0)
        with self.blocked_call() as (entered,release):
            async def provider(request):
                entered.set();await release.wait();return self.result()
            self.dialog_ai.side_effect=provider
            await self.emit(self.event());await self.reached_barrier(entered)
            self.dialog_ai.assert_awaited_once()
            self.assertEqual(self.tick,0)
            await self.emit(self.event(2,'Отвечаю сам',owner=True))
        await self.settle();self.assertEqual(self.replies(),[])

    async def test_interrupted_barrier_releases_provider_and_runtime_drains(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0)
        finished=asyncio.Event()
        with self.assertRaises(asyncio.CancelledError):
            with self.blocked_call() as (entered,release):
                async def provider(request):
                    entered.set()
                    try:
                        await release.wait()
                        return self.result()
                    finally:
                        finished.set()
                self.dialog_ai.side_effect=provider
                await self.emit(self.event());await self.reached_barrier(entered)
                self.assertFalse(release.is_set())
                raise asyncio.CancelledError('synthetic interrupted test')
        self.assertTrue(release.is_set())
        analysis_tasks={task for task in asyncio.all_tasks()
                        if task.get_name()=='secretary-business-analysis'}
        self.assertEqual(len(analysis_tasks),1)
        await asyncio.wait_for(self.runtime.close(),5)
        self.assertTrue(finished.is_set())
        self.assertTrue(all(task.done() for task in analysis_tasks))
        self.assertFalse(self.runtime.tasks)
        self.assertEqual(self.replies(),[])

    async def test_manual_pause_discards_input_and_only_new_post_pause_input_starts_wait(self):
        self.timing(normal_wait_seconds=10,burst_seconds=6,normal_owner_pause_seconds=20)
        await self.emit(self.event(1,'Отвечаю сам',owner=True));await self.intake()
        self.advance(2)
        await self.emit(self.event(2,'Вопрос во время отключения?'));await self.intake()
        await self.wait_clock(17);self.dialog_ai.assert_not_awaited()  # t=19, pause ends at20.
        self.advance(1);await self.settle()
        self.dialog_ai.assert_not_awaited()
        self.assertIsNone(fixture.storage.get_message(202,2))
        await self.emit(self.event(3,'Новый вопрос после отключения?'));await self.intake()
        await self.wait_clock(9);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Новый вопрос после отключения?')
        self.assertEqual(self.tick,30)  # New input starts max(wait=10, burst=6).

    async def test_stealth_zero_owner_pause_does_not_inherit_normal_pause(self):
        self.personal.configure_global(101,expected_revision=self.personal.global_settings(101).revision,
                                       global_stealth=True)
        self.timing(normal_wait_seconds=0,stealth_wait_seconds=0,burst_seconds=0,
                    normal_owner_pause_seconds=900,stealth_owner_pause_seconds=0)
        await self.emit(self.event(1,'Отвечаю сам',owner=True));await self.intake()
        await self.emit(self.event(2,'Следующий вопрос?'));await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.tick,0)
        self.assertFalse(self.dialog_ai.await_args.args[0].stealth)  # Footer remains enabled.

    async def test_stealth_owner_pause_is_separate_from_stealth_inactivity_wait(self):
        self.personal.configure_global(101,expected_revision=self.personal.global_settings(101).revision,
                                       global_stealth=True)
        self.timing(normal_wait_seconds=0,stealth_wait_seconds=2,burst_seconds=0,
                    normal_owner_pause_seconds=0,stealth_owner_pause_seconds=10)
        await self.emit(self.event(1,'Отвечаю сам',owner=True));await self.intake()
        await self.emit(self.event(2));await self.intake()
        await self.wait_clock(9);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle();self.dialog_ai.assert_not_awaited()
        self.assertIsNone(fixture.storage.get_message(202,2))
        await self.emit(self.event(3,'Новое сообщение после отключения'));await self.intake()
        await self.wait_clock(1);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle();self.assertEqual(len(self.replies()),1)
        self.assertFalse(self.dialog_ai.await_args.args[0].stealth)  # Footer remains enabled.

    async def test_new_owner_reply_cancels_waiting_input_even_with_zero_pause_then_only_new_input_replies(self):
        self.timing(normal_wait_seconds=5,burst_seconds=0,normal_owner_pause_seconds=0)
        await self.emit(self.event(1,'Старый вопрос?'));await self.intake()
        self.advance(1)
        await self.emit(self.event(2,'Уже ответил сам',owner=True));await self.intake()
        self.advance(10);await self.settle();self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(3,'Только новый вопрос?'));await self.intake()
        self.advance(5);await self.settle()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Только новый вопрос?')

    async def test_per_person_pause_changes_only_selected_chat(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.memory.ensure_dialog(self.key(303),'Other')
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=20)
        self.timing(chat=202,normal_owner_pause_seconds=0)
        for chat in (202,303):
            await self.emit(self.event(1,'Отвечаю сам',chat_id=chat,owner=True))
            await self.intake()
            await self.emit(self.event(2,'Новый вопрос?',chat_id=chat))
        await self.intake();await self.wait_until(lambda:len(self.replies())==1)
        self.assertEqual([r['chat_id'] for r in self.replies()],[202])
        self.advance(20);await self.settle()
        self.assertEqual([r['chat_id'] for r in self.replies()],[202])
        self.assertIsNone(fixture.storage.get_message(303,2))
        await self.emit(self.event(3,'Вопрос после отключения?',chat_id=303));await self.settle()
        self.assertEqual(sorted(r['chat_id'] for r in self.replies()),[202,303])

    async def test_delayed_old_owner_event_does_not_restart_pause_at_receipt(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        original=datetime.fromtimestamp(self.now,timezone.utc)
        self.advance(20)
        await self.emit(self.event(1,'Старый ручной ответ',owner=True,date=original));await self.intake()
        await self.emit(self.event(2));await self.settle()
        self.assertEqual(len(self.replies()),1)

    async def test_one_second_manual_pause_releases_at_exact_boundary(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=1)
        await self.emit(self.event(1,'Мой ответ',owner=True));await self.intake()
        await self.emit(self.event(2,'Новый вопрос?'));await self.intake()
        await self.wait_clock(.5);self.dialog_ai.assert_not_awaited()
        self.advance(.5);await self.settle();self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(3,'На точной границе'));await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'На точной границе')

    async def test_hard_pause_never_collects_text_media_or_starts_external_work(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=20)
        await self.emit(self.event(1,'Мой ручной ответ',owner=True));await self.settle()
        before=self.memory.export_snapshot(self.key())
        self.bot.get_business_connection.reset_mock()
        self.runtime.notify=AsyncMock()
        self.runtime.voice_service.process=AsyncMock()
        self.runtime._process_image=AsyncMock()
        self.runtime._process_document=AsyncMock()
        self.runtime.calendar_reply=AsyncMock()
        media=[{}, {'voice':Voice('f','u',1,file_size=128)},
               {'video_note':VideoNote('f','u',160,1,file_size=128)},
               {'video':Video('f','u',160,160,1,file_size=128)},
               {'photo':[PhotoSize('f','u',160,160,file_size=128)]},
               {'document':Document('f','u',file_name='synthetic.pdf',mime_type='application/pdf',file_size=128)}]
        for number,fields in enumerate(media,2):
            message=Message(number,datetime.fromtimestamp(self.now,timezone.utc),Chat(202,'private'),
                from_user=User(202,'Synthetic',False),business_connection_id='connection-a',
                text='IGNORED_TEXT' if not fields else None,**fields)
            await self.emit(Update(number,business_message=message))
        await self.settle()
        for number in range(2,8):self.assertIsNone(fixture.storage.get_message(202,number))
        self.assertEqual(self.memory.export_snapshot(self.key()),before)
        self.bot.get_business_connection.assert_not_awaited()
        self.archive.assert_not_awaited();self.dialog_ai.assert_not_awaited()
        self.runtime.voice_service.process.assert_not_awaited()
        self.runtime._process_image.assert_not_awaited();self.runtime._process_document.assert_not_awaited()
        self.runtime.calendar_reply.assert_not_awaited();self.runtime.notify.assert_not_awaited()
        self.assertEqual(self.replies(),[]);self.assertEqual(self.notices(),[])
        self.assertFalse(any(state.pending for state in self.runtime.conversations.values()))
        self.advance(25);await self.settle();self.dialog_ai.assert_not_awaited()

    async def test_owner_outgoing_voice_starts_pause_and_never_answers_peer_during_pause(self):
        self.assertTrue(await self.runtime._trusted_connection(SimpleNamespace(bot=self.bot),'connection-a'))
        self.bot.get_business_connection.reset_mock()
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.runtime.archive_speech=True
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=20)
        self.runtime.voice_service.process=AsyncMock()
        message=Message(1,datetime.fromtimestamp(self.now,timezone.utc),Chat(202,'private'),
            from_user=User(101,'Synthetic',False),business_connection_id='connection-a',
            voice=Voice('f','u',1,file_size=128))
        await self.emit(Update(1,business_message=message));await self.settle()
        self.bot.get_business_connection.assert_awaited()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(fixture.storage.get_message(202,1)['sender_id'],101)
        await self.emit(self.event(2,'Вопрос после моего голосового'));await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,2));self.dialog_ai.assert_not_awaited()

    async def test_zero_pause_keeps_owner_edit_memory_and_invalidates_stale_summary(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=0)
        await self.emit(self.event());await self.settle()
        await self.emit(self.event(2,'Буду в пятницу',owner=True));await self.settle()
        await self.emit(self.event(2,'Буду в субботу',owner=True,edit=True));await self.settle()
        snapshot=self.memory.snapshot(self.key())
        self.assertEqual(snapshot.summary,'')
        self.assertIn('Буду в субботу',[entry.text for entry in snapshot.recent])
        self.assertNotIn('Буду в пятницу',[entry.text for entry in snapshot.recent])

    async def test_first_owner_event_uses_global_stealth_pause_without_known_dialog(self):
        self.personal.configure_global(101,expected_revision=self.personal.global_settings(101).revision,
                                       global_stealth=True)
        self.timing(normal_wait_seconds=0,stealth_wait_seconds=0,burst_seconds=0,
                    normal_owner_pause_seconds=0,stealth_owner_pause_seconds=10)
        self.assertEqual(self.memory.list_dialogs(101),())
        await self.emit(self.event(1,'Первый мой ответ',owner=True));await self.settle()
        await self.emit(self.event(2,'Не собирать во время отключения'));await self.settle()
        self.assertEqual(self.memory.list_dialogs(101),())
        self.assertIsNone(fixture.storage.get_message(202,2));self.dialog_ai.assert_not_awaited()
        self.advance(10)
        await self.emit(self.event(3,'Новое сообщение'));await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertFalse(self.dialog_ai.await_args.args[0].stealth)  # Footer remains enabled.

    async def test_new_owner_reply_extends_hard_pause_without_a_delayed_backlog(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        await self.emit(self.event(1,'Мой ответ',owner=True));await self.settle()
        self.advance(8)
        await self.emit(self.event(2,'Ещё мой ответ',owner=True));await self.settle()
        self.advance(3)
        await self.emit(self.event(3,'Первый срок уже истёк, второй ещё нет'));await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,3));self.dialog_ai.assert_not_awaited()
        self.advance(7);await self.settle();self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(4,'Теперь новый вопрос'));await self.settle()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Теперь новый вопрос')

    async def test_restart_preserves_pause_and_delayed_paused_update_is_not_replayed(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        await self.emit(self.event(1,'Мой ответ',owner=True));await self.settle()
        self.advance(2)
        delayed=self.event(2,'Доставлено позже, написано во время отключения')
        await self.runtime.close()
        self.runtime=type(self.runtime)(analyze=self.analyze,archive=self.archive,
            notify=AsyncMock(),edited=AsyncMock(),deleted=AsyncMock(),memory=self.memory,
            analyze_dialog=self.dialog_ai,personalization=self.personal,
            clock=lambda:self.now,monotonic=lambda:self.tick)
        self.application.bot_data['business_runtime']=self.runtime
        await self.emit(self.event(3,'Всё ещё отключён после перезапуска'));await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,3))
        self.advance(10)
        await self.emit(delayed);await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,2));self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(4,'Свежий вопрос'));await self.settle()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Свежий вопрос')

    async def test_upgrade_uses_prior_owner_boundary_before_accepting_first_peer_message(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=20)
        self.personal.note_owner_message(self.key(),'prior-release-owner',sent_at=self.now,message_id=1)
        fixture.storage.claim_owner_activity('prior-release-event','connection-a',202,self.now)
        self.assertEqual(fixture.storage.owner_pause_scopes(101),[])
        self.advance(5)
        await self.emit(self.event(2,'Пришло после обновления, но во время отключения'));await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,2));self.dialog_ai.assert_not_awaited()
        self.assertEqual(fixture.storage.owner_pause_scopes(101),[('connection-a',202)])
        self.advance(15)
        await self.emit(self.event(3,'Новый вопрос после полного срока'));await self.settle()
        self.assertEqual(len(self.replies()),1)

    async def test_upgrade_zero_pause_does_not_restore_obsolete_legacy_pause(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=0)
        self.personal.note_owner_message(self.key(),'prior-release-owner',sent_at=self.now,message_id=1)
        fixture.storage.claim_owner_activity('prior-release-event','connection-a',202,self.now+900)
        self.assertEqual(fixture.storage.owner_pause_scopes(101),[])
        await self.emit(self.event(2,'Новый вопрос при нулевой паузе'));await self.settle()
        self.assertEqual(len(self.replies()),1)

    async def test_zero_setting_ends_active_pause_but_cannot_replay_its_old_messages(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=20)
        await self.emit(self.event(1,'Мой ответ',owner=True));await self.settle()
        self.advance(5)
        delayed=self.event(2,'Написано до отключения паузы')
        self.advance(3);self.timing(normal_owner_pause_seconds=0)
        await self.emit(self.event(3,'Новый вопрос после выбора нуля'));await self.settle()
        self.assertEqual(len(self.replies()),1)
        await self.emit(delayed);await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,2))
        self.assertEqual(self.dialog_ai.await_count,1)

    async def test_later_owner_activity_does_not_erase_earlier_paused_delivery_cutoff(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        await self.emit(self.event(1,'Первый мой ответ',owner=True));await self.settle()
        self.advance(5);delayed=self.event(2,'Старое сообщение из первой паузы')
        self.advance(6)
        await self.emit(self.event(3,'Второй мой ответ',owner=True));await self.settle()
        self.advance(11)
        await self.emit(delayed);await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,2));self.dialog_ai.assert_not_awaited()
        await self.emit(self.event(4,'Новое сообщение после обеих пауз'));await self.settle()
        self.assertEqual(len(self.replies()),1)

    async def test_owner_takeover_during_intake_prevents_late_archive_and_memory(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        with self.blocked_call() as (entered,release):
            async def connection(*args,**kwargs):
                entered.set();await release.wait();return self.connection
            self.bot.get_business_connection.side_effect=connection
            await self.emit(self.event(1,'Входящее ещё не обработано'))
            await self.reached_barrier(entered)
            await self.emit(self.event(2,'Отвечаю сам',owner=True))
        await self.settle()
        self.assertIsNone(fixture.storage.get_message(202,1))
        self.assertEqual(self.memory.list_dialogs(101),())
        self.dialog_ai.assert_not_awaited();self.archive.assert_not_awaited()
        self.assertEqual(self.notices(),[]);self.assertEqual(self.replies(),[])

    async def test_paused_edit_and_delete_do_not_trigger_archive_notifications(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        await self.emit(self.event(1,'До ручного ответа'));await self.settle()
        await self.emit(self.event(2,'Мой ответ',owner=True));await self.settle()
        self.runtime.edited=AsyncMock();self.runtime.deleted=AsyncMock()
        self.bot.send_message.reset_mock();self.bot.get_business_connection.reset_mock()
        await self.emit(self.event(1,'Изменено во время отключения',edit=True))
        from telegram import BusinessMessagesDeleted
        await self.emit(Update(90,deleted_business_messages=BusinessMessagesDeleted(
            'connection-a',Chat(202,'private'),[1])))
        await self.settle()
        self.runtime.edited.assert_not_awaited();self.runtime.deleted.assert_not_awaited()
        self.bot.get_business_connection.assert_not_awaited()
        snapshot=self.memory.export_snapshot(self.key())
        self.assertEqual(snapshot.summary,'')
        self.assertFalse(any(entry.message_id==1 for entry in snapshot.retained))
        row=fixture.storage.get_message(202,1)
        self.assertEqual(row['original_text'],'До ручного ответа')
        self.assertNotIn('Изменено во время отключения',row['current_text'])
        self.assertEqual((row['deleted'],row['summarized']),(1,1))
        self.assertEqual(self.notices(),[]);self.assertEqual(self.replies(),[])

    async def test_overtaken_accepted_peer_turn_remains_in_next_request(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.timing(normal_wait_seconds=0, burst_seconds=0, normal_owner_pause_seconds=10)
        self.runtime.connection_changed(self.connection)
        with self.blocked_call() as (entered, release):
            async def lookup(*args):
                entered.set()
                await release.wait()
                return self.connection
            self.bot.get_business_connection.side_effect = lookup
            await self.emit(self.event(10, 'Вопрос до перехвата'))
            await self.reached_barrier(entered)
            await self.emit(self.event(11, 'Отвечаю сам', owner=True))
            await self.emit(self.event(12, 'Игнорировать во время паузы'))
        await self.settle()
        self.assertIsNone(fixture.storage.get_message(202, 12))
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.advance(11)
        await self.emit(self.event(13, 'Новый вопрос после паузы'))
        await self.settle()
        self.assertEqual(self.dialog_ai.await_args.args[0].history, (
            ('human', 'Вопрос до перехвата', False), ('owner', 'Отвечаю сам', False)))

    async def test_paused_deletion_revokes_peer_turn_waiting_for_fresh_rights(self):
        from telegram import BusinessMessagesDeleted
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.timing(normal_wait_seconds=0, burst_seconds=0, normal_owner_pause_seconds=10)
        self.runtime.connection_changed(self.connection)
        with self.blocked_call() as (entered, release):
            async def lookup(*args):
                entered.set()
                await release.wait()
                return self.connection
            self.bot.get_business_connection.side_effect = lookup
            await self.emit(self.event(10, 'Уже удалённый вопрос'))
            await self.reached_barrier(entered)
            await self.emit(self.event(11, 'Отвечаю сам', owner=True))
            await self.emit(Update(90, deleted_business_messages=BusinessMessagesDeleted(
                'connection-a', Chat(202, 'private'), [10])))
        await self.settle()
        self.assertIsNone(fixture.storage.get_message(202, 10))
        self.assertEqual([e.message_id for e in self.memory.export_snapshot(self.key()).retained], [11])
        self.dialog_ai.assert_not_awaited()

    async def test_authenticated_send_receipt_survives_manual_takeover(self):
        self.timing(normal_wait_seconds=0, burst_seconds=0, normal_owner_pause_seconds=10)
        with self.blocked_call() as (entered, release):
            async def send(**kwargs):
                entered.set()
                await release.wait()
                return SimpleNamespace(message_id=62)
            self.bot.send_message.side_effect = send
            await self.emit(self.event(60, 'Есть новости?'))
            await self.reached_barrier(entered)
            await self.emit(self.event(61, 'Добавлю сам', owner=True))
        await self.settle()
        entries = self.memory.export_snapshot(self.key()).retained
        self.assertEqual(sorted((e.message_id, e.role) for e in entries),
                         [(60, 'human'), (61, 'owner'), (62, 'assistant')])
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT message_id,origin,reply_to FROM conversation_ledger').fetchall(),
                             [(62, 'assistant_auto', 60)])
        self.assertEqual(len(self.replies()), 1)

    async def test_late_owner_update_and_second_takeover_do_not_restore_paused_input(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.timing(normal_wait_seconds=0, burst_seconds=0, normal_owner_pause_seconds=10)
        self.runtime.connection_changed(self.connection)
        early_owner = self.event(10, 'Первый ручной ответ', owner=True)
        self.advance(1)
        with self.blocked_call() as (entered, release):
            async def lookup(*args):
                entered.set()
                await release.wait()
                return self.connection
            self.bot.get_business_connection.side_effect = lookup
            await self.emit(self.event(11, 'Отправлено во время первой паузы'))
            await self.reached_barrier(entered)
            await self.emit(early_owner)
            await self.emit(self.event(12, 'Второй ручной ответ', owner=True))
        await self.settle()
        self.assertIsNone(fixture.storage.get_message(202, 11))
        self.dialog_ai.assert_not_awaited()

    async def test_owner_takeover_during_failed_model_sends_no_late_error_notice(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        with self.blocked_call() as (entered,release):
            async def provider(request):
                entered.set();await release.wait();raise RuntimeError('synthetic model failure')
            self.dialog_ai.side_effect=provider
            await self.emit(self.event())
            await self.reached_barrier(entered)
            await self.emit(self.event(2,'Отвечаю сам',owner=True))
        await self.settle()
        self.assertEqual(self.replies(),[]);self.assertEqual(self.notices(),[])

    async def test_delayed_edit_uses_edit_date_to_revoke_without_processing_after_pause(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0,normal_owner_pause_seconds=10)
        original_date=datetime.fromtimestamp(self.now,timezone.utc)
        await self.emit(self.event(1,'ORIGINAL_BEFORE_PAUSE'));await self.settle()
        self.advance(2)
        await self.emit(self.event(2,'Мой ответ',owner=True));await self.settle()
        self.advance(3)
        edit_date=datetime.fromtimestamp(self.now,timezone.utc)
        self.advance(8)
        message=Message(1,original_date,Chat(202,'private'),from_user=User(202,'Synthetic',False),
            text='REPLACEMENT_DURING_PAUSE',business_connection_id='connection-a',edit_date=edit_date)
        self.runtime.edited=AsyncMock()
        self.bot.send_message.reset_mock();self.bot.get_business_connection.reset_mock()
        self.dialog_ai.reset_mock();self.archive.reset_mock()
        await self.emit(Update(91,edited_business_message=message));await self.settle()
        self.runtime.edited.assert_not_awaited();self.bot.get_business_connection.assert_not_awaited()
        self.dialog_ai.assert_not_awaited();self.archive.assert_not_awaited()
        row=fixture.storage.get_message(202,1)
        self.assertEqual(row['original_text'],'ORIGINAL_BEFORE_PAUSE')
        self.assertEqual((row['deleted'],row['summarized']),(0,1))
        self.assertNotIn('ORIGINAL_BEFORE_PAUSE',row['current_text'])
        self.assertNotIn('REPLACEMENT_DURING_PAUSE',row['current_text'])
        self.assertFalse(any(entry.message_id==1 for entry in self.memory.export_snapshot(self.key()).retained))
        self.assertEqual(self.notices(),[]);self.assertEqual(self.replies(),[])

    async def test_setting_change_during_model_await_rejected_even_without_runtime_callback(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0)
        with self.blocked_call() as (entered,release):
            async def provider(request):
                entered.set();await release.wait();return self.result()
            self.dialog_ai.side_effect=provider
            await self.emit(self.event());await self.reached_barrier(entered)
            self.timing(notify=False,normal_wait_seconds=1)
        await self.settle();self.assertEqual(self.replies(),[])

    async def test_local_change_cancels_one_person_only(self):
        self.timing(normal_wait_seconds=10,burst_seconds=0)
        await self.emit(self.event());await self.emit(self.event(2,chat_id=303));await self.intake()
        self.timing(chat=202,normal_wait_seconds=0)
        self.advance(10);await self.settle()
        self.assertEqual([r['chat_id'] for r in self.replies()],[303])

    async def test_change_does_not_replay_newly_received_but_old_timestamp(self):
        self.timing(normal_wait_seconds=0,burst_seconds=0)
        old=datetime.fromtimestamp(self.now,timezone.utc)
        self.advance(5);self.timing(burst_seconds=0)
        await self.emit(self.event(1,date=old));await self.settle()
        self.dialog_ai.assert_not_awaited();self.assertIsNotNone(fixture.storage.get_message(202,1))

    async def test_zero_and_local_true_cannot_bypass_global_off_or_emergency(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.timing(chat=202,auto_enabled=True,normal_wait_seconds=0,burst_seconds=0)
        self.timing(auto_enabled=False)
        await self.emit(self.event());await self.settle();self.dialog_ai.assert_not_awaited()
        self.advance(1);self.timing(auto_enabled=True)
        fixture.storage.set_setting('auto_reply_enabled','0')
        await self.emit(self.event(2));await self.settle();self.dialog_ai.assert_not_awaited()
