"""Ordinary MP4 speech: audio-only provider bytes, owner origin and bounded cleanup."""
from datetime import datetime, timezone
import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from telegram import Chat, Message, Update, User, Video
from audio_validation import VoiceRejected
from video_note_audio import VideoNoteAudio
import test_video_note_dispatch as fixture
from test_dialog_voice import storage


class VideoAudioDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.VideoNoteDispatchTests.asyncSetUp
    cleanup_runtime=fixture.VideoNoteDispatchTests.cleanup_runtime
    event=fixture.VideoNoteDispatchTests.event
    replies=fixture.VideoNoteDispatchTests.replies
    notices=fixture.VideoNoteDispatchTests.notices
    emit=fixture.VideoNoteDispatchTests.emit
    settle=fixture.VideoNoteDispatchTests.settle
    until=fixture.VideoNoteDispatchTests.until
    attempts=fixture.VideoNoteDispatchTests.attempts
    new_runtime=fixture.VideoNoteDispatchTests.new_runtime
    key=fixture.VideoNoteDispatchTests.key
    flush=fixture.VideoNoteDispatchTests.flush
    unlink_mock=fixture.VideoNoteDispatchTests.unlink_mock

    async def save_audio(self,message,context):
        if not message.video:
            return None,None
        path=self.media/f'{message.chat.id}_{message.message_id}.mp4'
        path.write_bytes(self.raw_audio);path.chmod(0o600)
        return 'video',str(path)

    def video(self,message_id=1,*,owner=False,size=None,mime='video/mp4',duration=1):
        video=Video('synthetic-video',f'unique-video-{message_id}',width=640,height=360,
            duration=duration,file_size=len(self.raw_audio) if size is None else size,mime_type=mime)
        message=Message(message_id,datetime.now(timezone.utc),Chat(202,'private'),
            from_user=User(101 if owner else 202,'Synthetic',is_bot=False),video=video,
            business_connection_id='connection-a')
        return Update(message_id,business_message=message)

    async def test_video_transcribes_audio_once_keeps_source_and_removes_original(self):
        decoder=AsyncMock(return_value=(b'AUDIO_ONLY_WAV',VideoNoteAudio(1,1)))
        with patch('video_note_audio.decode_video_note',decoder),self.unlink_mock():
            await self.emit(self.video());await self.flush()
            await self.emit(self.video());await self.flush()
        self.transcribe.assert_awaited_once()
        self.assertEqual(self.transcribe.await_args.args[0],b'AUDIO_ONLY_WAV')
        self.assertEqual(storage.get_message(202,1)['media_type'],'video')
        self.assertIsNone(storage.get_message(202,1)['media_path'])
        self.assertEqual(storage.get_voice_transcript('connection-a',202,1),self.transcribe.return_value)
        self.assertEqual(self.dialog_ai.await_args.args[0].text,self.transcribe.return_value)
        self.assertFalse(list(self.media.glob('*.mp4')))
        self.assertEqual(self.attempts(),[(1,1,'transcribed')])

    async def test_owner_video_without_pause_archives_audio_text_without_false_human_origin(self):
        self.runtime.archive_speech=True
        self.memory.ensure_dialog(self.key(),'Synthetic')
        decoder=AsyncMock(return_value=(b'AUDIO_ONLY_WAV',VideoNoteAudio(1,1)))
        with patch.object(self.runtime,'_owner_pause_seconds',return_value=0), \
                patch('video_note_audio.decode_video_note',decoder),self.unlink_mock():
            await self.emit(self.video(owner=True));await self.flush()
        self.transcribe.assert_awaited_once();self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(),[])
        entries=self.memory.export_snapshot(self.key()).recent
        self.assertIn(('owner',self.transcribe.return_value,True),[(e.role,e.text,e.voice) for e in entries])
        self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_owner_video_during_takeover_uses_only_audio_for_later_context(self):
        self.runtime.archive_speech = True
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.runtime.video_understanding = AsyncMock()
        decoder = AsyncMock(return_value=(b'AUDIO_ONLY_WAV', VideoNoteAudio(1, 1)))
        with patch('video_note_audio.decode_video_note', decoder), self.unlink_mock():
            await self.emit(self.video(10, owner=True))
            await self.flush()
        self.runtime.video_understanding.process.assert_not_awaited()
        self.transcribe.assert_awaited_once()
        self.assertEqual(self.transcribe.await_args.args[0], b'AUDIO_ONLY_WAV')
        turn, = self.memory.export_snapshot(self.key()).retained
        self.assertEqual((turn.role, turn.text, turn.voice), ('owner', self.transcribe.return_value, True))
        self.assertIsNone(storage.get_message(202, 10)['media_path'])
        self.assertEqual(self.replies(), [])

    async def test_oversize_overlong_and_wrong_mime_never_reach_decoder_or_asr(self):
        decoder=AsyncMock()
        with patch('video_note_audio.decode_video_note',decoder):
            for index,params in enumerate(({'size':8*1024*1024+1},{'duration':181},{'mime':'text/html'}),1):
                await self.emit(self.video(index,**params));await self.flush()
        decoder.assert_not_awaited();self.transcribe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.attempts(),[])
        self.assertEqual(len(self.notices()),2)  # bounds share a deduped fixed notice
        self.assertTrue(all(item['chat_id']==101 for item in self.notices()))
        self.assertTrue(any('8 МиБ и 3 минут' in item['text'] for item in self.notices()))

    async def test_asr_failure_notifies_only_owner_once_and_never_retries_or_leaks(self):
        decoder=AsyncMock(return_value=(b'AUDIO_ONLY_WAV',VideoNoteAudio(1,1)))
        self.transcribe.side_effect=RuntimeError('PRIVATE_PROVIDER_DETAIL')
        with patch('video_note_audio.decode_video_note',decoder),self.unlink_mock():
            for message in (self.video(1),self.video(1),self.video(2)):
                await self.emit(message);await self.flush()
        self.assertEqual(self.transcribe.await_count,2);self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(),[]);self.assertEqual(len(self.notices()),1)
        self.assertEqual(self.notices()[0]['chat_id'],101)
        self.assertIn('Не удалось расшифровать',self.notices()[0]['text'])
        self.assertNotIn('PRIVATE_PROVIDER_DETAIL',str(self.notices()))

    async def test_owner_cancellation_during_failed_asr_does_not_raise_false_status(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def fail(*args):
            entered.set();await release.wait();raise RuntimeError('PRIVATE_PROVIDER_DETAIL')
        self.transcribe.side_effect=fail
        decoder=AsyncMock(return_value=(b'AUDIO_ONLY_WAV',VideoNoteAudio(1,1)))
        with patch('video_note_audio.decode_video_note',decoder),self.unlink_mock():
            await self.emit(self.video());await asyncio.wait_for(entered.wait(),5)
            await self.emit(self.event(20,owner=True));release.set();await self.flush()
        self.assertEqual(self.replies(),[]);self.assertEqual(self.notices(),[])

    async def test_missing_audio_rejects_before_paid_request_and_cleans_settled_video(self):
        decoder=AsyncMock(side_effect=VoiceRejected('invalid_video_note'))
        with patch('video_note_audio.decode_video_note',decoder),self.unlink_mock():
            await self.emit(self.video());await self.flush()
        self.transcribe.assert_not_awaited();self.dialog_ai.assert_not_awaited()
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
        self.assertIsNone(storage.get_message(202,1)['media_path'])
        self.assertEqual(self.attempts(),[])


if __name__=='__main__':unittest.main()
