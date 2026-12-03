"""Synthetic visual/speech integration, durable limits and permission races."""
import asyncio
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock,patch

import test_video_audio_dispatch as fixture
from test_dialog_voice import storage
from voice_pipeline import VoiceDescriptor
from video_frames import VideoFrame,VideoFrames
from video_note_audio import VideoNoteAudio
import video_understanding
from video_understanding import VideoUnderstanding


SAMPLE=VideoFrames((VideoFrame(0,b'normalized frame'),),1,True)


class VideoUnderstandingLedgerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.database=Path(self.temp.name)/'synthetic.db'
        for item in (patch.object(storage,'DB_PATH',self.database),patch.object(video_understanding,'storage',storage)):
            item.start();self.addCleanup(item.stop)
        storage.initialize_storage();storage.set_setting('owner_user_id',101)
        self.read=AsyncMock(return_value=b'video');self.sample=AsyncMock(return_value=SAMPLE)
        for item in (patch('voice_runtime.archived_voice_bytes',self.read),patch('video_frames.extract_video_frames',self.sample)):
            item.start();self.addCleanup(item.stop)
        self.describe=AsyncMock(return_value='На кадре расписание.')
        self.service=VideoUnderstanding(self.describe)

    def voice(self,number=1,*,sender=202):
        storage.save_message('connection-a',202,number,sender,'Synthetic',None,'','video',None)
        return VoiceDescriptor('connection-a',202,number,'file','unique',5,1,'video/mp4','video')

    async def process(self,voice,*,service=None,guard=None,authorize=None,owner=101):
        return await (service or self.service).process(voice,owner,guard=guard or (lambda _:True),
                                                      authorize=authorize or AsyncMock(return_value=True))

    def attempts(self):
        with closing(sqlite3.connect(self.database)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_visual_attempts'").fetchone():return 0
            return db.execute('SELECT count(*) FROM video_visual_attempts').fetchone()[0]

    async def test_exact_identity_duplicate_restart_and_ten_per_day(self):
        voice=self.voice()
        sample,text=await self.process(voice)
        self.assertEqual(sample,SAMPLE);self.assertIn('промежутки между кадрами не просмотрены',text)
        other=VideoUnderstanding(AsyncMock())
        with self.assertRaisesRegex(ValueError,'video_duplicate'):await self.process(voice,service=other)
        other.describe.assert_not_awaited()
        for number in range(2,11):await self.process(self.voice(number))
        with self.assertRaisesRegex(ValueError,'video_daily_limit'):await self.process(self.voice(11))
        self.assertEqual(self.describe.await_count,10);self.assertEqual(self.attempts(),10)
        self.assertEqual(self.read.await_count,10);self.assertEqual(self.sample.await_count,10)

    async def test_timeout_invalid_output_and_provider_failure_keep_claim_no_retry(self):
        for number,error in enumerate((TimeoutError('private error'),RuntimeError('private text')),1):
            self.describe.side_effect=error;voice=self.voice(number)
            with self.assertRaisesRegex(ValueError,'^video_analysis_(timeout|failed)$'):await self.process(voice)
            with self.assertRaisesRegex(ValueError,'video_duplicate'):await self.process(voice)
        self.describe.side_effect=None;self.describe.return_value='bad\0content'
        with self.assertRaisesRegex(ValueError,'video_unavailable'):await self.process(self.voice(3))
        self.assertEqual(self.attempts(),3);self.assertEqual(self.describe.await_count,3)

    async def test_actual_timeout_cancels_bounded_provider_without_refund(self):
        async def wait_forever(_):await asyncio.Event().wait()
        self.describe.side_effect=wait_forever
        with patch.object(video_understanding,'DESCRIPTION_TIMEOUT_SECONDS',0.001):
            with self.assertRaisesRegex(ValueError,'video_analysis_timeout'):await self.process(self.voice())
        self.assertEqual(self.attempts(),1)

    async def test_guard_revoked_after_frames_does_not_call_provider(self):
        allowed=True
        async def sample(_):
            nonlocal allowed
            allowed=False;return SAMPLE
        self.sample.side_effect=sample
        with self.assertRaisesRegex(ValueError,'video_forbidden'):
            await self.process(self.voice(),guard=lambda _:allowed)
        self.describe.assert_not_awaited();self.assertEqual(self.attempts(),1)

    async def test_decode_failure_keeps_early_claim_and_cannot_redecode(self):
        self.sample.side_effect=ValueError('invalid_video')
        voice=self.voice()
        with self.assertRaisesRegex(ValueError,'invalid_video'):await self.process(voice)
        with self.assertRaisesRegex(ValueError,'video_duplicate'):await self.process(voice)
        self.sample.assert_awaited_once();self.read.assert_awaited_once()
        self.describe.assert_not_awaited();self.assertEqual(self.attempts(),1)

    async def test_revocation_during_authorize_and_provider_are_rechecked(self):
        allowed=True
        async def authorize():
            nonlocal allowed
            allowed=False;return True
        with self.assertRaisesRegex(ValueError,'video_forbidden'):
            await self.process(self.voice(),guard=lambda _:allowed,authorize=authorize)
        self.read.assert_not_awaited();self.describe.assert_not_awaited()
        allowed=True
        async def describe(_):
            nonlocal allowed
            allowed=False;return 'Old authorized result'
        self.describe.side_effect=describe
        with self.assertRaisesRegex(ValueError,'video_unavailable'):
            await self.process(self.voice(2),guard=lambda _:allowed)
        self.assertEqual(self.attempts(),1)

    async def test_ledger_rechecks_owner_deleted_message_sender_and_connection(self):
        voice=self.voice()
        for changed in (replace(voice,business_connection_id='other'),replace(voice,message_id=999),self.voice(2,sender=777)):
            with self.assertRaisesRegex(ValueError,'video_forbidden'):await self.process(changed)
        with closing(sqlite3.connect(self.database)) as db,db:
            db.execute('UPDATE messages SET deleted=1 WHERE message_id=1')
        with self.assertRaisesRegex(ValueError,'video_forbidden'):await self.process(voice)
        with self.assertRaisesRegex(ValueError,'video_forbidden'):await self.process(self.voice(3),owner=999)
        self.describe.assert_not_awaited();self.assertEqual(self.attempts(),0)

    async def test_cancellation_propagates_and_late_result_is_not_accepted(self):
        self.describe.side_effect=asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):await self.process(self.voice())
        self.assertEqual(self.attempts(),1)
        self.describe.side_effect=None;self.describe.return_value='late'
        with patch('video_understanding.monotonic',side_effect=[1,99]):
            with self.assertRaisesRegex(ValueError,'video_unavailable'):await self.process(self.voice(2))


class VideoUnderstandingDispatchTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime=fixture.VideoAudioDispatchTests.cleanup_runtime
    event=fixture.VideoAudioDispatchTests.event
    replies=fixture.VideoAudioDispatchTests.replies
    notices=fixture.VideoAudioDispatchTests.notices
    emit=fixture.VideoAudioDispatchTests.emit
    settle=fixture.VideoAudioDispatchTests.settle
    until=fixture.VideoAudioDispatchTests.until
    attempts=fixture.VideoAudioDispatchTests.attempts
    new_runtime=fixture.VideoAudioDispatchTests.new_runtime
    key=fixture.VideoAudioDispatchTests.key
    flush=fixture.VideoAudioDispatchTests.flush
    unlink_mock=fixture.VideoAudioDispatchTests.unlink_mock
    save_audio=fixture.VideoAudioDispatchTests.save_audio
    video=fixture.VideoAudioDispatchTests.video

    async def asyncSetUp(self):
        await fixture.VideoAudioDispatchTests.asyncSetUp(self)
        self.describe=AsyncMock(return_value='На видео человек показывает расписание.')
        self.sample=AsyncMock(return_value=SAMPLE)
        self.decoder=AsyncMock(return_value=(b'AUDIO_ONLY',VideoNoteAudio(1,1)))
        self.runtime.video_understanding=VideoUnderstanding(self.describe)
        for item in (patch.object(video_understanding,'storage',storage),
                     # Other fixtures import/reload main under a temporary
                     # storage alias. Bind the lazy visual archive reader to
                     # this test's same SQLite facade, regardless of load order.
                     patch('voice_runtime.get_message',storage.get_message),
                     patch('video_frames.extract_video_frames',self.sample),
                     patch('video_note_audio.decode_video_note',self.decoder)):
            item.start();self.addCleanup(item.stop)

    async def test_visual_plus_speech_one_reply_one_memory_item_and_raw_cleanup(self):
        with self.unlink_mock():
            await self.emit(self.video());await self.flush()
            await self.emit(self.video());await self.flush()
        self.describe.assert_awaited_once();self.transcribe.assert_awaited_once();self.dialog_ai.assert_awaited_once()
        self.assertEqual(len(self.replies()),1)
        text=self.dialog_ai.await_args.args[0].text
        self.assertIn(self.transcribe.return_value,text);self.assertIn(self.describe.return_value,text)
        self.assertIn('промежутки между кадрами не просмотрены',text)
        self.assertIsNone(storage.get_message(202,1)['media_path'])
        self.assertEqual(len([entry for entry in self.memory.export_snapshot(self.key()).recent if entry.role=='human']),1)

    async def test_silent_video_visual_reply_without_asr_and_without_false_audio(self):
        self.sample.return_value=replace(SAMPLE,has_audio=False)
        with self.unlink_mock():
            await self.emit(self.video());await self.flush()
        self.transcribe.assert_not_awaited();self.decoder.assert_not_awaited();self.dialog_ai.assert_awaited_once()
        text=self.dialog_ai.await_args.args[0].text
        self.assertIn('нет звуковой дорожки',text);self.assertIn(self.describe.return_value,text)
        self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_failed_audio_can_use_visual_only_with_explicit_missing_speech(self):
        self.transcribe.side_effect=RuntimeError('private provider error')
        with self.unlink_mock():
            await self.emit(self.video());await self.flush()
        self.dialog_ai.assert_awaited_once();self.assertEqual(len(self.replies()),1)
        text=self.dialog_ai.await_args.args[0].text
        self.assertIn('Речь из видео не расшифрована',text);self.assertIn(self.describe.return_value,text)
        self.assertNotIn('private provider error',text);self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_failed_visual_can_use_speech_without_claiming_to_see_video(self):
        self.describe.side_effect=TimeoutError('private provider error')
        with self.unlink_mock():
            await self.emit(self.video());await self.flush()
        self.dialog_ai.assert_awaited_once()
        text=self.dialog_ai.await_args.args[0].text
        self.assertIn('Изображение видео не разобрано',text);self.assertIn(self.transcribe.return_value,text)

    async def test_cleanup_waits_for_visual_then_speech_to_settle(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def describe(_):
            entered.set();await release.wait();return 'Виден лист.'
        self.describe.side_effect=describe
        with self.unlink_mock():
            try:
                await self.emit(self.video());await asyncio.wait_for(entered.wait(),5)
                self.assertTrue(Path(storage.get_message(202,1)['media_path']).is_file())
                self.retention.discard.assert_not_called();self.transcribe.assert_not_awaited()
            finally:release.set()
            await self.flush()
        self.retention.discard.assert_called_once();self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_revoke_during_visual_prevents_asr_memory_and_reply(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def describe(_):entered.set();await release.wait();return 'Отозванное описание.'
        self.describe.side_effect=describe
        with self.unlink_mock():
            try:
                await self.emit(self.video());await asyncio.wait_for(entered.wait(),5)
                self.connection.is_enabled=False;self.runtime.connection_changed(self.connection)
            finally:release.set()
            await self.flush()
        self.transcribe.assert_not_awaited();self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1));self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_revoke_during_asr_cannot_archive_visual_fallback_even_without_local_event(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def transcribe(*_):entered.set();await release.wait();raise RuntimeError('audio failed')
        self.transcribe.side_effect=transcribe
        with self.unlink_mock():
            try:
                await self.emit(self.video());await asyncio.wait_for(entered.wait(),5)
                self.connection.is_enabled=False
            finally:release.set()
            await self.flush()
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1));self.assertIsNone(storage.get_message(202,1)['media_path'])

    async def test_owner_video_without_pause_keeps_both_sources_but_never_auto_replies(self):
        self.runtime.archive_speech=True;self.memory.ensure_dialog(self.key(),'Synthetic')
        with patch.object(self.runtime,'_owner_pause_seconds',return_value=0),self.unlink_mock():
            await self.emit(self.video(owner=True));await self.flush()
        self.describe.assert_awaited_once();self.transcribe.assert_awaited_once();self.dialog_ai.assert_not_awaited()
        entries=self.memory.export_snapshot(self.key()).recent
        self.assertTrue(any(entry.role=='owner' and self.describe.return_value in entry.text for entry in entries))
        self.assertEqual(self.replies(),[])


if __name__=='__main__':unittest.main()
