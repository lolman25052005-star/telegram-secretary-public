"""Actual PTB dispatch with the real archive callback and synthetic SDK retrieval."""
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import File, Update
import media_archive
import test_voice_integration as voice_tests
from test_business_runtime import storage


class MediaDispatchTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = voice_tests.VoiceDispatchTests.cleanup_runtime
    event = voice_tests.VoiceDispatchTests.event
    deleted_event = voice_tests.VoiceDispatchTests.deleted_event
    replies = voice_tests.VoiceDispatchTests.replies
    notices = voice_tests.VoiceDispatchTests.notices
    new_runtime = voice_tests.VoiceDispatchTests.new_runtime
    save_audio = voice_tests.VoiceDispatchTests.save_audio
    voice = voice_tests.VoiceDispatchTests.voice
    emit = voice_tests.VoiceDispatchTests.emit
    settle = voice_tests.VoiceDispatchTests.settle
    until = voice_tests.VoiceDispatchTests.until
    attempts = voice_tests.VoiceDispatchTests.attempts

    async def asyncSetUp(self):
        await voice_tests.VoiceDispatchTests.asyncSetUp(self)
        self.archive.side_effect = media_archive.archive_media
        # File contents remain real temporary files, but capacity is synthetic:
        # CI's 32 MiB tmpfs is intentionally below the production 2 GiB reserve.
        disk = patch.object(media_archive.shutil, 'disk_usage',
                            return_value=SimpleNamespace(free=64 * 1024**3))
        self.disk_usage = disk.start()
        self.addCleanup(disk.stop)
        self.request = SimpleNamespace(retrieve=AsyncMock(return_value=self.raw_audio))
        self.remote = File('synthetic-file', 'synthetic-unique-1', file_size=len(self.raw_audio),
                           file_path='https://example.invalid/offline-voice.ogg')
        self.remote.set_bot(SimpleNamespace(request=self.request))
        self.bot.get_file = AsyncMock(return_value=self.remote)
        self.sent_media = []
        async def send_voice(**kwargs):
            self.sent_media.append(kwargs['voice'].read())
        self.bot.send_voice = AsyncMock(side_effect=send_voice)

    async def test_valid_voice_real_archive_reaches_same_asr_and_analysis_policy(self):
        await self.emit(self.voice(caption='Synthetic caption'))
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual(row['original_text'], 'Synthetic caption')
        self.assertEqual(row['current_text'], 'Synthetic caption')
        self.assertEqual(row['media_type'], 'voice')
        self.assertEqual(Path(row['media_path']).read_bytes(), self.raw_audio)
        self.transcribe.assert_awaited_once()
        self.analyze.assert_called_once_with('Synthetic caption\n\nПозвоните по рабочему вопросу.')
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])
        self.assertEqual(len(self.replies()), 1)
        self.assertFalse(list(self.media.glob('*.part')))

    async def test_low_disk_reserve_retains_text_without_download_asr_or_reply(self):
        self.disk_usage.return_value = SimpleNamespace(free=32 * 1024**2)
        await self.emit(self.voice(caption='Keep caption when disk reserve is low'))
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual(row['current_text'], 'Keep caption when disk reserve is low')
        self.assertEqual(row['media_type'], 'voice')
        self.assertIsNone(row['media_path'])
        self.request.retrieve.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.analyze.assert_not_called()
        self.assertEqual(self.attempts(), [])
        self.assertEqual(self.replies(), [])
        self.assertEqual(list(self.media.iterdir()), [])
        self.assertEqual(media_archive._RESERVED_BYTES, {})

    async def test_oversized_voice_keeps_caption_and_delete_notice_without_download_or_asr(self):
        await self.emit(self.voice(size=8*1024*1024+1, caption='Keep rejected caption'))
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual(row['current_text'], 'Keep rejected caption')
        self.assertEqual(row['media_type'], 'voice')
        self.assertIsNone(row['media_path'])
        self.bot.get_file.assert_not_awaited()
        self.request.retrieve.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        await self.emit(self.deleted_event(1))
        await self.settle()
        self.assertTrue(storage.get_message(202, 1)['deleted'])
        self.assertTrue(any('Keep rejected caption' in value['text'] for value in self.notices()))
        self.bot.send_voice.assert_not_awaited()
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_edit_and_delete_during_real_download_preserve_text_and_completed_media(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def retrieve(*args, **kwargs):
            started.set()
            await release.wait()
            return self.raw_audio
        self.request.retrieve.side_effect = retrieve
        try:
            await self.emit(self.voice(caption='Before edit'))
            await asyncio.wait_for(started.wait(), 5)
            changed = self.voice(caption='After edit').business_message
            await self.emit(Update(2, edited_business_message=changed))
            await self.until(lambda: storage.get_message(202, 1)['current_text'] == 'After edit')
            await self.emit(self.deleted_event(1))
            self.bot.send_voice.assert_not_awaited()
            self.assertIsNone(storage.get_message(202, 1)['media_path'])
        finally:
            release.set()
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual(row['original_text'], 'Before edit')
        self.assertEqual(row['current_text'], 'After edit')
        self.assertTrue(row['deleted'])
        self.assertEqual(Path(row['media_path']).read_bytes(), self.raw_audio)
        self.assertEqual(self.sent_media, [self.raw_audio])
        self.assertTrue(any('After edit' in value['text'] for value in self.notices()))
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])

    async def test_corrupt_download_keeps_text_and_no_billable_reservation(self):
        self.request.retrieve.return_value = self.raw_audio + b'excess'
        await self.emit(self.voice(caption='Preserve text on bad file'))
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual(row['current_text'], 'Preserve text on bad file')
        self.assertIsNone(row['media_path'])
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        self.assertEqual(list(self.media.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
