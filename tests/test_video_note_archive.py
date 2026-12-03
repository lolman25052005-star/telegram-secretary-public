"""Synthetic video-note decoder, pipeline, retention and source regressions."""
from dataclasses import replace
from contextlib import closing
import io
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
import wave

from audio_validation import VoiceRejected
from video_note_audio import decode_video_note, VideoNoteAudio
from test_video_frames import VIDEO
from voice_pipeline import VoiceDescriptor, VoicePolicy, VoiceService
from voice_runtime import descriptor
import test_text_archive as fixture
import text_archive


class VideoNoteDecodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_mp4_audio_is_decoded_to_bounded_wav_without_files(self):
        metadata = {'streams': [{'codec_type': 'video', 'codec_name': 'h264'},
                                {'codec_type': 'audio', 'codec_name': 'aac', 'channels': 1, 'sample_rate': '48000'}],
                    'format': {'duration': '1'}}
        process = AsyncMock(side_effect=[json.dumps(metadata).encode(), b'\0' * 32000])
        with patch('video_note_audio.shutil.which', side_effect=lambda name: name), \
                patch('miniapp_voice._process', process), \
                patch('builtins.open', side_effect=AssertionError('No files')):
            data, info = await decode_video_note(VIDEO, max_bytes=1024, max_seconds=180)
        self.assertEqual(info.duration_seconds, 1)
        with wave.open(io.BytesIO(data)) as wav:
            self.assertEqual((wav.getnchannels(), wav.getnframes(), wav.getframerate()), (1, 16000, 16000))
        for call in process.await_args_list:
            args = call.args[1]
            self.assertEqual(args[args.index('-protocol_whitelist') + 1], 'pipe')
            self.assertIn('pipe:0', args)
            self.assertEqual(args[args.index('-f') + 1], 'mov')

    async def test_invalid_streams_and_deceptive_duration_do_not_transcribe(self):
        invalid = [{'streams': []}, {'streams': [{'codec_type': 'audio'}]},
                   {'streams': [{'codec_type': 'video'}, {'codec_type': 'audio', 'codec_name': 'aac',
                                                         'channels': 1, 'sample_rate': 48000}],
                    'format': {'duration': '900'}}]
        with patch('video_note_audio.shutil.which', side_effect=lambda name: name):
            for metadata in invalid:
                process = AsyncMock(return_value=json.dumps(metadata).encode())
                with patch('miniapp_voice._process', process), self.assertRaises(VoiceRejected):
                    await decode_video_note(VIDEO, max_bytes=1024, max_seconds=180)
                self.assertEqual(process.await_count, 1)

    async def test_circles_use_same_durable_usage_reservation_and_stale_guard(self):
        item = VoiceDescriptor('trusted', 202, 1, 'file', 'unique', 4, 1, None, 'video_note')
        transcribe, reserve = AsyncMock(return_value='Что было сказано в кружке'), Mock(return_value=True)
        service = VoiceService(download=AsyncMock(return_value=b'fake'), transcribe=transcribe,
                               reserve_usage=reserve, policy=VoicePolicy(enabled=True))
        with patch('video_note_audio.decode_video_note', AsyncMock(return_value=(b'wav', VideoNoteAudio(1, 1)))):
            result = await service.process(item, guard=lambda _: True)
        self.assertEqual(result.text, 'Что было сказано в кружке')
        reserve.assert_called_once_with(item, 1)
        transcribe.assert_awaited_once()
        reserve.reset_mock()
        transcribe.reset_mock()
        with patch('video_note_audio.decode_video_note', AsyncMock(return_value=(b'wav', VideoNoteAudio(1, 1)))), \
                self.assertRaises(VoiceRejected):
            await service.process(item, guard=lambda stage: stage != 'before_transcription')
        reserve.assert_not_called()
        transcribe.assert_not_awaited()

    def test_telegram_video_note_descriptor_works_without_voice_mime(self):
        message = SimpleNamespace(voice=None, video_note=SimpleNamespace(duration=1, file_id='file',
            file_unique_id='unique', file_size=4), business_connection_id='trusted',
            chat=SimpleNamespace(id=202), message_id=1)
        self.assertEqual(descriptor(message).source, 'video_note')


class VideoNoteRetentionTests(unittest.TestCase):
    setUp = fixture.TextArchiveTests.setUp
    add_message = fixture.TextArchiveTests.add_message
    register = fixture.TextArchiveTests.register
    discard = fixture.TextArchiveTests.discard
    simulated_unlink = fixture.TextArchiveTests.simulated_unlink

    def test_failed_completed_speech_cleanup_checks_marker_and_never_mints_transcript(self):
        path = self.media / '202_1.mp4'
        path.write_bytes(b'SYNTHETIC-VIDEO'); path.chmod(0o600)
        self.add_message(1, kind='video_note', path=str(path))
        def discard(connection='synthetic-connection'):
            return text_archive.discard_failed_speech_archive(connection, 202, 1,
                connect=self.connect, media_dir=self.media)
        with self.simulated_unlink() as unlink:
            self.assertEqual(discard(), 'not_tracked')
            self.assertEqual(self.register(), 'registered')
            self.assertEqual(discard('foreign-connection'), 'not_tracked')
            unlink.assert_not_called()
            self.assertEqual(discard(), 'discarded')
        self.assertFalse(path.exists())
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM voice_transcripts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT media_type,media_path FROM messages').fetchone(), ('video_note', None))

    def test_failed_cleanup_refuses_replaced_registered_file(self):
        path = self.media / '202_1.mp4'
        path.write_bytes(b'SYNTHETIC-VIDEO'); path.chmod(0o600)
        self.add_message(1, kind='video_note', path=str(path))
        self.assertEqual(self.register(), 'registered')
        path.write_bytes(b'ANOTHER-UNRELATED-FILE')
        with self.simulated_unlink() as unlink:
            self.assertEqual(text_archive.discard_failed_speech_archive('synthetic-connection', 202, 1,
                connect=self.connect, media_dir=self.media), 'retention_unavailable')
            unlink.assert_not_called()
        self.assertTrue(path.exists())
    def test_transcribed_circle_cleans_only_registered_mp4_keeps_source_and_text(self):
        path = self.media / '202_1.mp4'
        path.write_bytes(b'SYNTHETIC-VIDEO'); path.chmod(0o600)
        self.add_message(1, kind='video_note', path=str(path))
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO voice_transcripts VALUES (?,?,?,?,?,?)',
                       ('synthetic-connection', 202, 1, 'Полная расшифровка кружка', 1, 'now'))
        self.assertEqual(self.register(), 'registered')
        with self.simulated_unlink():
            self.assertEqual(self.discard(), 'discarded')
        self.assertFalse(path.exists())
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT media_type,media_path FROM messages').fetchone(), ('video_note', None))
            self.assertEqual(db.execute('SELECT transcript FROM voice_transcripts').fetchone()[0], 'Полная расшифровка кружка')
