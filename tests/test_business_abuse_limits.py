"""Real Business dispatch and durable budgets; all provider/decode I/O is synthetic."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import asyncio
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, Update, User, Video
import abuse_limits
from abuse_limits import AbuseLimits, AbuseRejected, admit_provider
import test_video_understanding as visual_fixture
import test_image_runtime as image_fixture
import test_document_runtime as document_fixture
import test_dialog_voice as voice_fixture



class VideoAdmissionTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = visual_fixture.VideoUnderstandingDispatchTests.cleanup_runtime
    event = visual_fixture.VideoUnderstandingDispatchTests.event
    replies = visual_fixture.VideoUnderstandingDispatchTests.replies
    notices = visual_fixture.VideoUnderstandingDispatchTests.notices
    emit = visual_fixture.VideoUnderstandingDispatchTests.emit
    settle = visual_fixture.VideoUnderstandingDispatchTests.settle
    until = visual_fixture.VideoUnderstandingDispatchTests.until
    attempts = visual_fixture.VideoUnderstandingDispatchTests.attempts
    new_runtime = visual_fixture.VideoUnderstandingDispatchTests.new_runtime
    key = visual_fixture.VideoUnderstandingDispatchTests.key
    flush = visual_fixture.VideoUnderstandingDispatchTests.flush
    unlink_mock = visual_fixture.VideoUnderstandingDispatchTests.unlink_mock
    save_audio = visual_fixture.VideoUnderstandingDispatchTests.save_audio
    video = visual_fixture.VideoUnderstandingDispatchTests.video

    async def asyncSetUp(self):
        await visual_fixture.VideoUnderstandingDispatchTests.asyncSetUp(self)
        self.limits = AbuseLimits(self.database, clock=lambda: 1791331200)
        limits = patch.object(abuse_limits, '_runtime', self.limits)
        limits.start()
        self.addCleanup(limits.stop)

    def budget_rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT video_id,reserved_micro_usd FROM abuse_videos ORDER BY video_id').fetchall()

    async def test_visual_budget_refusal_never_falls_through_to_audio_or_reply(self):
        self.describe.side_effect = AbuseRejected('video_budget_exceeded')
        with self.unlink_mock():
            await self.emit(self.video())
            await self.flush()
        self.decoder.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())
        self.assertTrue(any('0,20 $' in str(call) for call in self.bot.send_message.call_args_list))

    async def test_asr_budget_refusal_cannot_create_visual_placeholder_reply(self):
        self.transcribe.side_effect = AbuseRejected('video_budget_exceeded')
        with self.unlink_mock():
            await self.emit(self.video())
            await self.flush()
        self.describe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())
        self.assertIsNone(visual_fixture.storage.get_voice_transcript('connection-a', 202, 1))

    async def test_reply_inherits_original_video_budget_after_media_task_finishes(self):
        scopes = []

        async def visual(_):
            permit = admit_provider('video_visual', 'gpt-5.6-sol', 'visual')
            scopes.append(permit.scope)
            permit.runtime.reserve(permit, 10000)
            return 'Синтетические кадры.'

        async def audio(*_):
            permit = admit_provider('asr', 'gpt-4o-mini-transcribe-2025-12-15', 'audio')
            scopes.append(permit.scope)
            permit.runtime.reserve(permit, 30000)
            return 'Синтетическая речь.'

        async def reply(_):
            permit = admit_provider('dialog', 'gpt-5.6-sol', 'reply')
            scopes.append(permit.scope)
            permit.runtime.reserve(permit, 170000)
            self.fail('The reply must be stopped before the paid provider call')

        self.describe.side_effect, self.transcribe.side_effect, self.dialog_ai.side_effect = visual, audio, reply
        with self.unlink_mock():
            await self.emit(self.video())
            await self.flush()
        self.assertEqual(len(scopes), 3)
        self.assertTrue(scopes[0].video_ids)
        self.assertEqual(scopes[0].video_ids, scopes[1].video_ids)
        self.assertEqual(scopes[0].video_ids, scopes[2].video_ids)
        self.assertEqual(self.budget_rows(), [(scopes[0].video_ids[0], 40000)])
        self.assertFalse(self.replies())

    async def test_each_video_in_one_reply_batch_keeps_its_budget_identity(self):
        self.sample.return_value = replace(visual_fixture.SAMPLE, has_audio=False)
        captured = []

        # Preserve the existing valid synthetic analysis without following fixture imports.
        answer = self.dialog_ai.return_value
        async def combined_reply(_):
            permit = admit_provider('dialog', 'gpt-5.6-sol', 'combined')
            captured.append(permit.scope.video_ids)
            permit.runtime.reserve(permit, 120000)
            return answer
        self.dialog_ai.side_effect = combined_reply
        with self.unlink_mock():
            await self.emit(self.video(1))
            await self.until(lambda: not getattr(self.runtime,'_ingress_queues',{})
                and self.runtime.voice_jobs == 0
                and all(not state.ingesting for state in self.runtime.conversations.values()))
            await self.emit(self.video(2))
            await self.flush()
        self.assertEqual(len(captured), 1)
        self.assertEqual(len(captured[0]), 2)
        self.assertEqual([amount for _, amount in self.budget_rows()], [120000, 120000])

    async def test_fourth_video_is_refused_before_visual_or_audio_decode(self):
        with self.unlink_mock():
            for number in range(1, 5):
                await self.emit(self.video(number))
                await self.flush()
        self.assertEqual(self.sample.await_count, 3)
        self.assertEqual(self.decoder.await_count, 3)
        self.assertEqual(len(self.budget_rows()), 3)

    async def test_repeated_file_under_new_message_id_is_refused_before_decode(self):
        first = self.video(1)
        repeated = Video('synthetic-video', first.business_message.video.file_unique_id,
                         640, 360, 1, file_size=len(self.raw_audio), mime_type='video/mp4')
        update = Update(2, business_message=Message(2, datetime.now(timezone.utc), Chat(202, 'private'),
            from_user=User(202, 'Synthetic', False), video=repeated, business_connection_id='connection-a'))
        with self.unlink_mock():
            await self.emit(first)
            await self.flush()
            await self.emit(update)
            await self.flush()
        self.sample.assert_awaited_once()
        self.decoder.assert_awaited_once()
        self.dialog_ai.assert_awaited_once()

    async def test_active_unpriced_grok_rejects_before_any_decode_or_provider(self):
        voice_fixture.DialogVoiceTests.timed_grok(self, 'mock')
        with self.unlink_mock():
            await self.emit(self.video())
            await self.flush()
        self.sample.assert_not_awaited()
        self.decoder.assert_not_awaited()
        self.describe.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()

    async def test_legacy_visual_daily_limit_does_not_fall_through_to_asr(self):
        self.runtime.video_understanding.process = AsyncMock(side_effect=ValueError('video_daily_limit'))
        with self.unlink_mock():
            await self.emit(self.video())
            await self.flush()
        self.decoder.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()

    async def test_owner_takeover_keeps_spent_budget_but_cancels_video_reply(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def visual(_):
            permit = admit_provider('video_visual', 'gpt-5.6-sol', 'visual')
            permit.runtime.reserve(permit, 10000)
            entered.set()
            await release.wait()
            return 'Синтетический результат.'

        self.describe.side_effect = visual
        with self.unlink_mock():
            try:
                await self.emit(self.video())
                await asyncio.wait_for(entered.wait(), 5)
                await self.emit(self.event(2, 'Отвечу самостоятельно.', owner=True))
            finally:
                release.set()
            await self.flush()
        self.assertEqual([amount for _, amount in self.budget_rows()], [10000])
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())
        self.assertFalse(abuse_limits.has_video_budget())

    async def test_outgoing_owner_video_charges_visual_and_audio_to_one_budget(self):
        self.runtime.archive_speech = True
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        # Explicit zero permits owner-media processing; the separate hard-pause
        # tests require absolutely no visual/audio admission during takeover.
        from personalization import PersonalizationStore, PersonalizationError, policy_prompt_data
        from dialog_memory import DialogKey
        active = patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError, DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data, storage=visual_fixture.storage)
        active.start(); self.addCleanup(active.stop)
        store = PersonalizationStore(connect=lambda: sqlite3.connect(self.database), clock=lambda: self.now)
        timing = store.global_reply_timing(101)
        store.configure_reply_timing(101, expected_revision=timing.revision,
            expected_effective=timing, changes={'normal_owner_pause_seconds': 0, 'stealth_owner_pause_seconds': 0})
        self.runtime.personalization = store
        scopes = []

        async def visual(_):
            permit = admit_provider('video_visual', 'gpt-5.6-sol', 'owner_visual')
            scopes.append(permit.scope)
            permit.runtime.reserve(permit, 10000)
            return 'Владелец показывает расписание.'

        async def audio(*_):
            permit = admit_provider('asr', 'gpt-4o-mini-transcribe-2025-12-15', 'owner_audio')
            scopes.append(permit.scope)
            permit.runtime.reserve(permit, 30000)
            return 'Комментарий владельца.'

        self.describe.side_effect, self.transcribe.side_effect = visual, audio
        with self.unlink_mock():
            await self.emit(self.video(owner=True))
            await self.flush()
        self.assertEqual(len(scopes), 2)
        self.assertTrue(scopes[0].video_ids)
        self.assertEqual(scopes[0].video_ids, scopes[1].video_ids)
        self.assertEqual([amount for _, amount in self.budget_rows()], [40000])
        self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())


class DocumentAdmissionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = document_fixture.DocumentRuntimeTests.asyncSetUp
    cleanup_runtime = document_fixture.DocumentRuntimeTests.cleanup_runtime
    event = document_fixture.DocumentRuntimeTests.event
    replies = document_fixture.DocumentRuntimeTests.replies
    notices = document_fixture.DocumentRuntimeTests.notices
    emit = document_fixture.DocumentRuntimeTests.emit
    settle = document_fixture.DocumentRuntimeTests.settle
    until = document_fixture.DocumentRuntimeTests.until
    key = document_fixture.DocumentRuntimeTests.key
    save_audio = document_fixture.DocumentRuntimeTests.save_audio
    voice = document_fixture.DocumentRuntimeTests.voice
    attempts = document_fixture.DocumentRuntimeTests.attempts
    new_runtime = document_fixture.DocumentRuntimeTests.new_runtime
    document = document_fixture.DocumentRuntimeTests.document
    flush = document_fixture.DocumentRuntimeTests.flush

    async def test_work_exhaustion_refuses_archive_read_and_document_parse(self):
        with patch.object(abuse_limits, 'admit_work', side_effect=AbuseRejected('abuse_media_limit')):
            await self.emit(self.document())
            await self.flush()
        document_fixture.ns['archived_bytes'].assert_not_awaited()
        self.parse.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()


class ImageAdmissionTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = image_fixture.ImageRuntimeTests.asyncSetUp
    cleanup_runtime = image_fixture.ImageRuntimeTests.cleanup_runtime
    event = image_fixture.ImageRuntimeTests.event
    replies = image_fixture.ImageRuntimeTests.replies
    notices = image_fixture.ImageRuntimeTests.notices
    emit = image_fixture.ImageRuntimeTests.emit
    settle = image_fixture.ImageRuntimeTests.settle
    until = image_fixture.ImageRuntimeTests.until
    key = image_fixture.ImageRuntimeTests.key
    save_audio = image_fixture.ImageRuntimeTests.save_audio
    voice = image_fixture.ImageRuntimeTests.voice
    attempts = image_fixture.ImageRuntimeTests.attempts
    new_runtime = image_fixture.ImageRuntimeTests.new_runtime
    photo = image_fixture.ImageRuntimeTests.photo
    flush = image_fixture.ImageRuntimeTests.flush

    async def test_work_exhaustion_refuses_image_read_and_normalization(self):
        with patch.object(abuse_limits, 'admit_work', side_effect=AbuseRejected('abuse_media_limit')):
            await self.emit(self.photo())
            await self.flush()
        self.runtime.image_service.download.assert_not_awaited()
        image_fixture._pipeline['normalize_image'].assert_not_awaited()
        self.describe.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
