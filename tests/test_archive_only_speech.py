"""Archive-only ASR keeps reply suppression while preserving authorized text."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock, patch
import unittest
from datetime import datetime, timezone

from telegram import Chat, Message, Update, User, VideoNote
from voice_pipeline import VoiceTranscript

import test_dialog_voice as fixture
from test_dialog_voice import storage


class ArchiveOnlySpeechTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.DialogVoiceTests.asyncSetUp
    cleanup_runtime = fixture.DialogVoiceTests.cleanup_runtime
    event = fixture.DialogVoiceTests.event
    replies = fixture.DialogVoiceTests.replies
    notices = fixture.DialogVoiceTests.notices
    emit = fixture.DialogVoiceTests.emit
    settle = fixture.DialogVoiceTests.settle
    until = fixture.DialogVoiceTests.until
    voice = fixture.DialogVoiceTests.voice
    attempts = fixture.DialogVoiceTests.attempts
    save_audio = fixture.DialogVoiceTests.save_audio
    key = fixture.DialogVoiceTests.key
    flush = fixture.DialogVoiceTests.flush
    unlink_mock = fixture.DialogVoiceTests.unlink_mock

    def new_runtime(self):
        runtime = fixture.DialogVoiceTests.new_runtime(self)
        runtime.archive_speech = True
        return runtime

    async def test_owner_pause_discards_speech_without_archive_ai_or_delayed_reply(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        with self.unlink_mock():
            await self.emit(self.event(10, 'Я отвечаю сам', owner=True))
            await self.settle()
            await self.emit(self.voice(11))
            await self.flush()
        self.transcribe.assert_not_awaited()
        self.archive.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 11))
        self.assertIsNone(storage.get_message(202, 11))
        self.now += 901
        await self.emit(self.event(12, 'Новый вопрос после паузы'))
        await self.flush()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Новый вопрос после паузы')
        self.assertNotIn(('human', self.transcribe.return_value, True), self.dialog_ai.await_args.args[0].history)

    async def test_disabled_auto_replies_preserves_speech_text_only_without_answer(self):
        storage.set_setting('auto_reply_enabled', '0')
        with self.unlink_mock():
            await self.emit(self.voice())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.analyze.assert_not_called()
        self.assertEqual(self.replies(), [])
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), self.transcribe.return_value)

    async def test_foreign_business_owner_never_archives_or_transcribes(self):
        self.connection.user.id = 999
        await self.emit(self.voice())
        await self.flush()
        self.archive.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.assertIsNone(storage.get_message(202, 1))

    async def test_owner_takeover_during_asr_discards_transcript_and_no_reply(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(*args):
            entered.set()
            await release.wait()
            return 'SYNTHETIC_ARCHIVED_DURING_PAUSE'
        self.transcribe.side_effect = provider
        with self.unlink_mock():
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(), 5)
            await self.emit(self.event(2, 'Отвечаю сам', owner=True))
            release.set()
            await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.transcribe.assert_awaited_once()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertFalse(any('SYNTHETIC_ARCHIVED_DURING_PAUSE' in entry.text
            for entry in self.memory.export_snapshot(self.key()).retained))
        self.assertIsNone(storage.get_message(202, 1)['media_path'])

    async def test_revoke_during_asr_rejects_transcript_and_cleans_settled_raw(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(*args):
            entered.set()
            await release.wait()
            return 'SYNTHETIC_REVOKED_RESULT'
        self.transcribe.side_effect = provider
        with self.unlink_mock():
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(), 5)
            self.connection.is_enabled = False
            self.runtime.connection_changed(self.connection)
            release.set()
            await self.flush()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])

    async def test_owner_outgoing_voice_and_text_saved_only_in_known_human_dialogue(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        from personalization import PersonalizationStore, PersonalizationError, policy_prompt_data
        from dialog_memory import DialogKey
        binding=patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError,DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data,storage=storage)
        binding.start();self.addCleanup(binding.stop)
        self.runtime.personalization=PersonalizationStore(connect=lambda:sqlite3.connect(storage.DB_PATH),clock=lambda:self.now)
        self.runtime.personalization.configure_reply_timing(101,expected_revision=0,
            changes={'normal_owner_pause_seconds':0})
        with self.unlink_mock():
            await self.emit(self.voice(1, owner=True))
            await self.flush()
            await self.emit(self.event(2, 'SYNTHETIC_OWNER_TEXT', owner=True))
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.assertEqual(storage.get_message(202, 1)['sender_id'], 101)
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), self.transcribe.return_value)
        self.assertEqual(storage.get_message(202, 2)['current_text'], 'SYNTHETIC_OWNER_TEXT')
        entries = self.memory.export_snapshot(self.key()).recent
        self.assertIn(('owner', self.transcribe.return_value, True), [(e.role, e.text, e.voice) for e in entries])

    async def test_owner_voice_survives_next_manual_turn_and_reaches_post_pause_question_in_order(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set(); await release.wait()
            return 'Встречаемся возле второго корпуса'
        self.transcribe.side_effect = transcribe
        with self.unlink_mock():
            await self.emit(self.voice(10, owner=True))
            await asyncio.wait_for(entered.wait(), 5)
            await self.emit(self.event(11, 'Принесу пропуск', owner=True))
            await self.emit(self.voice(12))
            self.now += 901
            await self.emit(self.event(13, 'Где тебя ждать?'))
            release.set(); await self.flush()
        self.transcribe.assert_awaited_once()
        self.assertIsNone(storage.get_message(202, 12))
        self.assertEqual(len(self.replies()), 1)
        turns = [turn for turn in self.dialog_ai.await_args.args[0].history if turn[0]=='owner']
        self.assertEqual(turns, [('owner','Встречаемся возле второго корпуса',True), ('owner','Принесу пропуск',False)])

    async def test_owner_circle_uses_audio_only_and_owner_role(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.runtime.video_understanding = AsyncMock()
        self.runtime.voice_service.process = AsyncMock(return_value=VoiceTranscript(
            'Начнём с третьего вопроса',1,'connection-a',202,10))
        self.archive.side_effect = None
        self.archive.return_value = ('video_note',None)
        circle = Message(10,datetime.fromtimestamp(self.now,timezone.utc),Chat(202,'private'),
            from_user=User(101,'Synthetic',False),business_connection_id='connection-a',
            video_note=VideoNote('file','unique',200,1,file_size=512))
        await self.emit(Update(10,business_message=circle)); await self.flush()
        self.runtime.video_understanding.process.assert_not_awaited()
        self.runtime.voice_service.process.assert_awaited_once()
        self.assertEqual(self.replies(), [])
        entry, = self.memory.export_snapshot(self.key()).retained
        self.assertEqual((entry.role,entry.text,entry.voice),('owner','Начнём с третьего вопроса',True))

    async def test_owner_speech_running_at_clear_does_not_restore_transcript(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set(); await release.wait()
            return 'Очищенная реплика'
        self.transcribe.side_effect = transcribe
        with self.unlink_mock():
            await self.emit(self.voice(1, owner=True))
            await asyncio.wait_for(entered.wait(), 5)
            self.runtime.dialog_changed(101, 'connection-a', 202)
            release.set(); await self.flush()
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
        self.assertEqual(self.memory.export_snapshot(self.key()).retained,())

    async def test_unknown_outgoing_counterpart_does_not_become_trusted_human(self):
        await self.emit(self.voice(owner=True))
        await self.flush()
        self.transcribe.assert_not_awaited()
        self.archive.assert_not_awaited()
        self.assertIsNone(storage.get_message(202, 1))

    async def test_clearing_dialogue_while_asr_runs_prevents_old_memory_return(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(*args):
            entered.set()
            await release.wait()
            return 'SYNTHETIC_CLEARED_MEMORY'
        self.transcribe.side_effect = provider
        with self.unlink_mock():
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(), 5)
            self.runtime.dialog_changed(101, 'connection-a', 202)
            release.set()
            await self.flush()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertEqual(self.memory.snapshot(self.key()).retained, ())
        self.dialog_ai.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
