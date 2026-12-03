"""Synthetic video circle through PTB intake, ASR, scoped memory and raw cleanup."""
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import Chat, Message, Update, User, VideoNote
from audio_validation import VoiceRejected
import test_dialog_voice as fixture
from test_dialog_voice import storage
from video_note_audio import VideoNoteAudio


class VideoNoteDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.DialogVoiceTests.asyncSetUp
    cleanup_runtime = fixture.DialogVoiceTests.cleanup_runtime
    event = fixture.DialogVoiceTests.event
    replies = fixture.DialogVoiceTests.replies
    notices = fixture.DialogVoiceTests.notices
    emit = fixture.DialogVoiceTests.emit
    settle = fixture.DialogVoiceTests.settle
    until = fixture.DialogVoiceTests.until
    attempts = fixture.DialogVoiceTests.attempts
    new_runtime = fixture.DialogVoiceTests.new_runtime
    key = fixture.DialogVoiceTests.key
    flush = fixture.DialogVoiceTests.flush
    unlink_mock = fixture.DialogVoiceTests.unlink_mock

    async def save_audio(self, message, context):
        if not message.video_note:
            return None, None
        path = self.media / f'{message.chat.id}_{message.message_id}.mp4'
        path.write_bytes(self.raw_audio)
        path.chmod(0o600)
        return 'video_note', str(path)

    def circle(self, message_id=1):
        note = VideoNote('synthetic-circle', f'synthetic-circle-{message_id}', length=160,
                         duration=1, file_size=len(self.raw_audio))
        message = Message(message_id, datetime.now(timezone.utc), Chat(202, 'private'),
                          from_user=User(202, 'Synthetic', is_bot=False), video_note=note,
                          business_connection_id='connection-a')
        return Update(message_id, business_message=message)

    async def test_circle_transcript_is_used_once_and_source_kind_survives_raw_purge(self):
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        self.runtime.video_understanding = Mock(process=AsyncMock())
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.assertEqual(self.transcribe.await_args.args[0], b'SYNTHETIC_WAV_AUDIO')
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].text, self.transcribe.return_value)
        self.assertFalse(self.dialog_ai.await_args.args[0].has_attachments)
        self.runtime.video_understanding.process.assert_not_awaited()
        row = storage.get_message(202, 1)
        self.assertEqual(row['media_type'], 'video_note')
        self.assertIsNone(row['media_path'])
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), self.transcribe.return_value)
        entries = [entry for entry in self.memory.export_snapshot(self.key()).recent if entry.role == 'human']
        self.assertEqual([(entry.text, entry.voice) for entry in entries], [(self.transcribe.return_value, True)])
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])
        self.retention.register.assert_called_once_with('connection-a', 202, 1)
        self.retention.discard.assert_called_once_with('connection-a', 202, 1)
        self.assertFalse(list(self.media.glob('*.mp4')))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'Audio decoder is required')
    async def test_real_mp4_circle_audio_runs_through_business_to_timetable(self):
        from test_academic_reply_flow import tomorrow_schedule
        # Fragmented MP4 is piped directly into the normal synthetic PTB
        # update. The real decoder runs; only ASR, role lookup and send are local doubles.
        generated = subprocess.run([shutil.which('ffmpeg'), '-nostdin', '-v', 'error',
            '-f', 'lavfi', '-i', 'color=s=160x160:r=5:d=1', '-f', 'lavfi',
            '-i', 'sine=frequency=420:duration=1', '-c:v', 'mpeg4', '-c:a', 'aac',
            '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1'],
            check=True, capture_output=True, timeout=12)
        self.raw_audio = generated.stdout
        self.runtime.video_understanding = Mock(process=AsyncMock())
        self.transcribe.return_value = 'Что у нас завтра по парам?'
        with tomorrow_schedule(self.media), patch('group_timetable.membership',return_value=('own',1)), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        wav, info = self.transcribe.await_args.args
        self.assertEqual((wav[:4], info.content_type), (b'RIFF', 'audio/wav'))
        self.runtime.video_understanding.process.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('405', self.replies()[0]['text'])
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), self.transcribe.return_value)
        self.assertIsNone(storage.get_message(202, 1)['media_path'])

    async def test_invalid_circle_is_not_transcribed_or_replied_to(self):
        with patch('video_note_audio.decode_video_note', AsyncMock(side_effect=VoiceRejected('invalid_video_note'))), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.attempts(), [])
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertIsNone(storage.get_message(202, 1)['media_path'])

    async def test_unclear_circle_requests_repeat_without_storing_a_transcript_or_replaying(self):
        self.transcribe.side_effect = VoiceRejected('speech_unintelligible')
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('Можешь повторить', self.replies()[0]['text'])

    async def test_unclear_voice_followed_by_manual_reply_stays_silent(self):
        self.archive.side_effect = fixture.DialogVoiceTests.save_audio.__get__(self)
        self.transcribe.side_effect = VoiceRejected('speech_unintelligible')
        with self.unlink_mock():
            await self.emit(fixture.DialogVoiceTests.voice(self))
            await self.until(lambda: any(s.pending for s in self.runtime.conversations.values()))
            await self.emit(self.event(2, owner=True, text='Я отвечу сам'))
            await self.flush()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertEqual(self.replies(), [])
        self.dialog_ai.assert_not_awaited()

    async def test_unclear_voice_keeps_the_written_question_in_the_same_burst(self):
        self.archive.side_effect = fixture.DialogVoiceTests.save_audio.__get__(self)
        self.transcribe.side_effect = VoiceRejected('speech_unintelligible')
        with self.unlink_mock():
            await self.emit(fixture.DialogVoiceTests.voice(self))
            await self.until(lambda: any(s.pending for s in self.runtime.conversations.values()))
            await self.emit(self.event(2, text='Так в каком кабинете встречаемся?'))
            await self.flush()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Так в каком кабинете встречаемся?')
        self.assertEqual(len(self.replies()), 1)
        self.assertNotIn('Можешь повторить', self.replies()[0]['text'])

    async def test_revoked_reply_rights_suppress_asr_outage_hint(self):
        self.archive.side_effect = fixture.DialogVoiceTests.save_audio.__get__(self)
        self.transcribe.side_effect = RuntimeError('synthetic temporary outage')
        with self.unlink_mock():
            await self.emit(fixture.DialogVoiceTests.voice(self))
            await self.until(lambda: any(s.pending for s in self.runtime.conversations.values()))
            self.connection.rights.can_reply = False
            await self.flush()
        self.assertEqual(self.replies(), [])
        self.dialog_ai.assert_not_awaited()

    async def test_deleted_circle_suppresses_pending_repeat_prompt(self):
        self.transcribe.side_effect = VoiceRejected('speech_unintelligible')
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.until(lambda: any(s.pending for s in self.runtime.conversations.values()))
            await self.emit(fixture.DialogVoiceTests.deleted_event(self, 1))
            await self.flush()
        self.assertEqual(self.replies(), [])
        self.dialog_ai.assert_not_awaited()

    async def test_transcribed_circle_gets_peer_status_when_model_is_unavailable(self):
        from business_runtime import AnalysisFailure, SPEECH_FAILURE_HINT
        self.dialog_ai.side_effect = AnalysisFailure('model_unavailable')
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn(SPEECH_FAILURE_HINT, self.replies()[0]['text'])
        self.assertNotIn(self.transcribe.return_value, self.replies()[0]['text'])
        self.assertEqual(len(self.notices()), 1)

    async def test_disabled_replies_archive_circle_once_without_dialogue_ai(self):
        self.runtime.archive_speech = True
        storage.set_setting('auto_reply_enabled', '0')
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), self.transcribe.return_value)
        self.assertEqual(storage.get_message(202, 1)['media_type'], 'video_note')
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])

    async def test_paid_failed_asr_cleans_original_without_refund_or_false_transcript(self):
        self.transcribe.side_effect = RuntimeError('SYNTHETIC_PROVIDER_FAILURE')
        decoder = AsyncMock(return_value=(b'SYNTHETIC_WAV_AUDIO', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.circle())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('не удалось обработать запись', self.replies()[0]['text'])
        self.assertNotIn('разобрать слова', self.replies()[0]['text'])
        self.assertEqual(len(self.attempts()), 1)
        self.assertNotEqual(self.attempts()[0][2], 'transcribed')
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        self.assertIsNone(storage.get_message(202, 1)['media_path'])


if __name__ == '__main__':
    unittest.main()
