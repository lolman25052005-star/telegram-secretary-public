"""Synthetic sequential PTB dispatch through archive/ASR/reply, no network/keys."""
import asyncio
from dataclasses import replace
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, Update, User, Voice

import test_business_runtime as business_tests
from test_business_runtime import analysis, main, runtime_module, storage
from test_voice_pipeline import voice_bytes
from voice_pipeline import VoicePolicy
import media_archive


class VoiceDispatchTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = business_tests.BusinessDispatchTests.cleanup_runtime
    event = business_tests.BusinessDispatchTests.event
    deleted_event = business_tests.BusinessDispatchTests.deleted_event
    replies = business_tests.BusinessDispatchTests.replies
    notices = business_tests.BusinessDispatchTests.notices

    async def asyncSetUp(self):
        await business_tests.BusinessDispatchTests.asyncSetUp(self)
        self.media = Path(self.temp.name) / 'media'
        self.media.mkdir()
        self.media_patch = patch.object(media_archive, 'MEDIA_DIR', self.media)
        self.media_patch.start()
        self.addCleanup(self.media_patch.stop)
        self.raw_audio = voice_bytes()
        self.archive.side_effect = self.save_audio

    def new_runtime(self, **overrides):
        self.transcribe = AsyncMock(return_value='Позвоните по рабочему вопросу.')
        self.close_transcribe = AsyncMock()
        return runtime_module.BusinessRuntime(
            analyze=self.analyze, archive=self.archive, notify=main.notify_important_message,
            edited=main.process_edited_business_message, deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=0, owner_pause_seconds=60),
            clock=lambda: self.now, voice_policy=VoicePolicy(enabled=True),
            transcribe=self.transcribe, close_transcribe=self.close_transcribe,
        )

    async def emit(self, update):
        await asyncio.wait_for(self.application.process_update(update), 10)

    async def settle(self):
        async def wait():
            while self.runtime.tasks:
                await asyncio.gather(*tuple(self.runtime.tasks), return_exceptions=True)
                await asyncio.sleep(0)
        await asyncio.wait_for(wait(), 20)

    async def until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(0)
        await asyncio.wait_for(wait(), 10)

    async def save_audio(self, message, context):
        if not message.voice:
            return None, None
        target = self.media / f'{message.chat.id}_{message.message_id}.ogg'
        target.write_bytes(self.raw_audio)
        return 'voice', str(target)

    def voice(self, message_id=1, *, chat_id=202, size=None, duration=1, owner=False,
              caption=None, business_bot=False):
        voice = Voice('synthetic-file', f'synthetic-unique-{message_id}', duration,
                      mime_type='audio/ogg', file_size=size if size is not None else len(self.raw_audio))
        message = Message(message_id, datetime.now(timezone.utc), Chat(chat_id, 'private'),
                          from_user=User(101 if owner else 202, 'Synthetic', is_bot=False),
                          voice=voice, caption=caption, business_connection_id='connection-a',
                          sender_business_bot=User(999, 'Synthetic bot', is_bot=True) if business_bot else None)
        return Update(message_id, business_message=message)

    def attempts(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT message_id, reserved_seconds, status FROM voice_attempts ORDER BY message_id').fetchall()

    async def test_model_failure_after_asr_has_one_peer_hint_and_private_owner_status(self):
        self.analyze.side_effect = runtime_module.AnalysisFailure('model_timeout')
        self.transcribe.return_value = 'Текст тестового вопроса о расписании'
        for number in (1, 1, 2):
            await self.emit(self.voice(number))
            await self.settle()
        self.assertEqual(self.transcribe.await_count, 2)
        self.assertEqual(len(self.replies()), 1)
        self.assertIn(runtime_module.SPEECH_FAILURE_HINT, self.replies()[0]['text'])
        self.assertNotIn(self.transcribe.return_value, self.replies()[0]['text'])
        self.assertEqual(len(self.notices()), 1)

    async def test_reply_rights_revoked_before_failure_hint_suppress_peer_send(self):
        self.analyze.side_effect = runtime_module.AnalysisFailure('abuse_limit')
        async def send(**kwargs):
            if 'business_connection_id' not in kwargs:
                self.connection.rights.can_reply = False
        self.bot.send_message.side_effect = send
        await self.emit(self.voice())
        await self.settle()
        self.assertTrue(self.notices())
        self.assertFalse(self.replies())

    async def test_plain_text_model_failure_only_notifies_owner(self):
        self.analyze.side_effect = runtime_module.AnalysisFailure('model_unavailable')
        await self.emit(self.event(1, 'Обычный вопрос'))
        await self.settle()
        self.assertTrue(self.notices())
        self.assertFalse(self.replies())

    async def test_owner_manual_reply_supersedes_pending_speech_failure_hint(self):
        self.analyze.side_effect = runtime_module.AnalysisFailure('model_unavailable')
        owner_notice, release = asyncio.Event(), asyncio.Event()
        async def send(**kwargs):
            if 'business_connection_id' not in kwargs:
                owner_notice.set()
                await release.wait()
        self.bot.send_message.side_effect = send
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(owner_notice.wait(), 10)
            await self.emit(self.event(2, 'Отвечаю сам', owner=True))
            self.assertGreater(storage.owner_activity_until('connection-a', 202), self.now)
        finally:
            release.set()
        await self.settle()
        self.assertFalse(self.replies())

    async def test_voice_archives_original_and_transcript_and_uses_same_owner_decision_reply(self):
        self.analyze.return_value = analysis(importance=8, requires_owner_decision=True,
                                             suggested_reply='Я согласен на встречу.')
        await self.emit(self.voice(caption='Рабочая запись'))
        await self.settle()
        self.transcribe.assert_awaited_once()
        self.analyze.assert_called_once_with('Рабочая запись\n\nПозвоните по рабочему вопросу.')
        row = storage.get_message(202, 1)
        self.assertEqual(row['original_text'], 'Рабочая запись')
        self.assertEqual(row['current_text'], 'Рабочая запись')
        self.assertTrue(Path(row['media_path']).is_file())
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), 'Позвоните по рабочему вопросу.')
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])
        self.assertEqual(self.replies()[0]['text'], runtime_module.OWNER_DECISION_REPLY+'\n\n'+runtime_module.SIGNATURE)
        self.assertEqual(len(self.notices()), 1)

    async def test_owner_dispatch_while_archive_blocked_prevents_asr_and_reply(self):
        started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def archive(message, context):
            try:
                started.set()
                await release.wait()
                return await self.save_audio(message, context)
            except asyncio.CancelledError:
                cancelled.set();raise
        self.archive.side_effect = archive
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.event(2, 'Отвечаю сам', owner=True))
            self.assertGreater(storage.owner_activity_until('connection-a', 202), self.now)
        finally:
            release.set()
        await self.settle()
        self.transcribe.assert_not_awaited()
        self.analyze.assert_not_called()
        self.assertEqual(self.attempts(), [])
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        self.assertEqual(list(self.media.iterdir()), [])
        self.assertEqual(self.replies(), [])

    async def test_owner_during_asr_does_not_cancel_paid_request_and_discards_result(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Отложенный текст'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.event(2, 'Сам отвечаю', owner=True))
            self.assertEqual(self.runtime.voice_jobs, 1)
            self.assertEqual(self.attempts(), [(1, 1, 'reserved')])
        finally:
            release.set()
        await self.settle()
        self.transcribe.assert_awaited_once()
        self.analyze.assert_not_called()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertFalse(self.replies())

    async def test_duplicate_and_restart_never_repeat_asr_or_reply(self):
        update = self.voice()
        await self.emit(update)
        await self.settle()
        await self.emit(update)
        await self.settle()
        self.transcribe.assert_awaited_once()
        await self.runtime.close()
        self.close_transcribe.assert_awaited_once()
        self.runtime = self.new_runtime()
        self.application.bot_data['business_runtime'] = self.runtime
        await self.emit(update)
        await self.settle()
        self.transcribe.assert_not_awaited()
        self.assertEqual(len(self.replies()), 1)

    async def test_failed_asr_keeps_attempt_and_original_without_retry(self):
        self.transcribe.side_effect = RuntimeError('synthetic-private-placeholder')
        await self.emit(self.voice())
        await self.settle()
        self.transcribe.assert_awaited_once()
        self.analyze.assert_not_called()
        self.assertEqual(self.attempts(), [(1, 1, 'reserved')])
        self.assertTrue(Path(storage.get_message(202, 1)['media_path']).is_file())
        self.assertFalse(storage.reserve_voice_attempt('connection-a', 202, 1, .2,
                                                       limit_seconds=600, now=self.now + 86400))

    async def test_later_text_preserves_order_while_voice_in_progress(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Первое голосовое сообщение'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.event(2, 'Второе текстовое сообщение'))
            await self.until(lambda: storage.get_message(202, 2) is not None)
            self.analyze.assert_not_called()
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_called_once_with('Первое голосовое сообщение\n\nВторое текстовое сообщение')
        self.assertEqual(len(self.replies()), 1)

    async def test_late_voice_ack_does_not_discard_newer_text(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Ок'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.event(2, 'Новый рабочий вопрос?'))
            await self.until(lambda: storage.get_message(202, 2) is not None)
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_called_once_with('Новый рабочий вопрос?')

    async def test_rejected_later_voice_closes_earlier_inflight_voice_but_keeps_newer_text(self):
        first_started, release_first, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_reject = self.runtime._reject_voice
        def observe_rejection(state, cancellation, order):
            original_reject(state, cancellation, order)
            rejected.set()
        self.runtime._reject_voice = observe_rejection
        async def archive(message, context):
            if not message.voice:
                return None, None
            if message.message_id == 1:
                first_started.set()
                await release_first.wait()
            target = self.media / f'{message.message_id}.ogg'
            target.write_bytes(self.raw_audio if message.message_id == 1 else b'x' * len(self.raw_audio))
            return 'voice', str(target)
        self.archive.side_effect = archive
        try:
            await self.emit(self.voice(1))
            await asyncio.wait_for(first_started.wait(), 10)
            await self.emit(self.voice(2))
            await self.emit(self.event(3, 'Новый самостоятельный вопрос?'))
            await asyncio.wait_for(rejected.wait(), 10)
            await self.until(lambda: storage.get_message(202, 3) is not None)
            self.transcribe.assert_not_awaited()
        finally:
            release_first.set()
        await self.settle()
        self.transcribe.assert_not_awaited()
        self.analyze.assert_called_once_with('Новый самостоятельный вопрос?')
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertEqual(self.attempts(), [])

    async def test_owner_foreign_connection_and_business_bot_are_not_transcribed(self):
        await self.emit(self.voice(owner=True))
        await self.emit(self.voice(2, business_bot=True))
        self.connection.user.id = 303
        await self.emit(self.voice(3, chat_id=404))
        await self.settle()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        self.assertIsNone(storage.get_message(404, 3))

    async def test_rights_removed_at_last_check_prevent_reservation(self):
        count = 0
        async def get_connection(*args):
            nonlocal count
            count += 1
            self.connection.rights.can_reply = count < 3
            return self.connection
        self.bot.get_business_connection.side_effect = get_connection
        await self.emit(self.voice())
        await self.settle()
        self.assertEqual(count, 3)
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])

    async def test_edit_during_asr_preserves_caption_and_invalidates_old_transcript(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Устаревшая расшифровка'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice(caption='Исходная подпись'))
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.event(1, 'Исправленная подпись', edit=True))
            await self.until(lambda: storage.get_message(202, 1)['current_text'] == 'Исправленная подпись')
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_not_called()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertEqual(storage.get_message(202, 1)['original_text'], 'Исходная подпись')
        self.assertEqual(self.attempts(), [(1, 1, 'reserved')])

    async def test_invalid_metadata_and_corrupt_archive_never_reserve(self):
        await self.emit(self.voice(duration=181))
        await self.settle()
        self.raw_audio = b'invalid ogg bytes'
        await self.emit(self.voice(2))
        await self.settle()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        self.assertIsNotNone(storage.get_message(202, 2))

    async def test_bounded_queue_and_daily_reservation_limit(self):
        started, release = asyncio.Event(), asyncio.Event()
        self.runtime.voice_policy = replace(self.runtime.voice_policy, daily_seconds=2)
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Рабочий вопрос?'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            for item in range(2, 7):
                await self.emit(self.voice(item, chat_id=202 + item))
            await self.until(lambda: all(storage.get_message(202 + item, item) is not None for item in range(2, 7)))
            self.assertEqual(self.runtime.voice_jobs, 4)
            self.assertEqual(self.transcribe.await_count, 1)
        finally:
            release.set()
        await self.settle()
        self.assertEqual(self.transcribe.await_count, 2)
        self.assertEqual(len(self.attempts()), 2)
        self.assertEqual(self.runtime.voice_jobs, 0)

    async def test_delete_during_asr_keeps_original_media_and_suppresses_reply(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            started.set()
            await release.wait()
            return 'Уже удалённый вопрос'
        self.transcribe.side_effect = transcribe
        self.bot.send_voice = AsyncMock()
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(started.wait(), 10)
            await self.emit(self.deleted_event(1))
            await self.until(lambda: storage.get_message(202, 1)['deleted'] == 1)
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_not_called()
        self.assertFalse(self.replies())
        self.bot.send_voice.assert_awaited_once()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))

    async def test_delete_after_transcription_includes_separate_transcript(self):
        self.bot.send_voice = AsyncMock()
        await self.emit(self.voice())
        await self.settle()
        await self.emit(self.deleted_event(1))
        await self.settle()
        notice = self.notices()[0]['text']
        self.assertIn('Расшифровка голосового', notice)
        self.assertIn('Позвоните по рабочему вопросу.', notice)
        self.assertIsNone(storage.get_message(202, 1)['original_text'])

    async def test_shutdown_releases_workers_preserves_reservation_and_closes_client(self):
        started = asyncio.Event()
        async def transcribe(*args):
            started.set()
            await asyncio.Event().wait()
        self.transcribe.side_effect = transcribe
        await self.emit(self.voice())
        await asyncio.wait_for(started.wait(), 10)
        await self.runtime.close()
        self.assertFalse(self.runtime.tasks)
        self.assertEqual(self.runtime.voice_jobs, 0)
        self.assertEqual(self.attempts(), [(1, 1, 'reserved')])
        self.close_transcribe.assert_awaited_once()
        self.assertFalse(self.replies())
