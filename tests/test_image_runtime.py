"""Real PTB dispatch and SQLite, synthetic photo/provider, no Telegram sends."""
import asyncio
import sqlite3
from datetime import datetime, timezone
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, PhotoSize, Update, User
import test_dialog_voice as fixture

# The dispatch fixture imports main inside patch.dict(sys.modules). Use the
# exact pipeline instance its runtime holds, including dataclass identities.
_pipeline = fixture.runtime_module.ImageRuntimeMixin._image_descriptor.__globals__['validate_descriptor'].__globals__
ImageAnalysis, ImagePolicy, ImageService = (_pipeline[name] for name in ('ImageAnalysis', 'ImagePolicy', 'ImageService'))


JPEG = b'\xff\xd8\xffsynthetic jpeg\xff\xd9'


class ImageRuntimeTests(unittest.IsolatedAsyncioTestCase):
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

    async def asyncSetUp(self):
        # Main's synthetic import fixture can hold a different storage module
        # when other test modules were imported first. Bind the actual methods
        # under test to its one temporary database, not a restored module.
        for namespace in (ImageService.process.__globals__,
                          fixture.runtime_module.ImageRuntimeMixin._process_image.__globals__):
            binding = patch.dict(namespace, {'storage': fixture.storage})
            binding.start()
            self.addCleanup(binding.stop)
        await fixture.DialogVoiceTests.asyncSetUp(self)
        self.archive.side_effect = None
        self.archive.return_value = ('photo', None)
        normalize = patch.dict(_pipeline, {'normalize_image': AsyncMock(return_value=JPEG)})
        normalize.start()
        self.addCleanup(normalize.stop)

    async def flush(self):
        await self.until(lambda: not getattr(self.runtime,'_ingress_queues',{})
                         and self.runtime.image_jobs == 0
                         and all(not state.ingesting for state in self.runtime.conversations.values()))
        self.tick += 7
        for state in self.runtime.conversations.values():
            state.wake.set()
        await self.settle()

    def new_runtime(self):
        runtime = fixture.DialogVoiceTests.new_runtime(self)
        runtime.archive_speech = True
        self.describe = AsyncMock(return_value=ImageAnalysis('Синтетическое расписание', 'Семинар завтра'))
        runtime.image_service = ImageService(describe=self.describe, download=AsyncMock(return_value=JPEG),
                                             policy=ImagePolicy(enabled=True))
        return runtime

    def photo(self, number=1, *, owner=False, caption='Что изображено?', edit=False):
        message = Message(number, datetime.now(timezone.utc), Chat(202, 'private'),
            from_user=User(101 if owner else 202, 'Synthetic', is_bot=False),
            caption=caption, photo=[PhotoSize('file', 'unique', 200, 200, len(JPEG))],
            business_connection_id='connection-a', edit_date=datetime.now(timezone.utc) if edit else None)
        return Update(number, **{'edited_business_message' if edit else 'business_message':message})

    async def test_incoming_photo_uses_caption_and_derived_text_in_one_reply(self):
        await self.emit(self.photo())
        await self.flush()
        self.describe.assert_awaited_once_with(JPEG)
        self.dialog_ai.assert_awaited_once()
        text = self.dialog_ai.await_args.args[0].text
        self.assertIn('Что изображено?', text)
        self.assertIn('[Изображение:', text)
        self.assertIn('Семинар завтра', text)
        recent = self.memory.export_snapshot(self.key()).retained
        self.assertTrue(any(entry.role == 'human' and '[Изображение:' in entry.text for entry in recent))
        await self.emit(self.photo())
        await self.flush()
        self.describe.assert_awaited_once()

    async def test_outgoing_owner_photo_is_memory_only_and_keeps_owner_origin(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        from personalization import PersonalizationStore, PersonalizationError, policy_prompt_data
        from dialog_memory import DialogKey
        binding=patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError,DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data,storage=fixture.storage)
        binding.start();self.addCleanup(binding.stop)
        self.runtime.personalization=PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH),clock=lambda:self.now)
        self.runtime.personalization.configure_reply_timing(101,expected_revision=0,
            changes={'normal_owner_pause_seconds':0})
        await self.emit(self.photo(owner=True, caption='Мое расписание'))
        await self.flush()
        self.describe.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        recent = self.memory.export_snapshot(self.key()).retained
        self.assertTrue(any(entry.role == 'owner' and 'Мое расписание' in entry.text
                            and '[Изображение:' in entry.text for entry in recent))

    async def test_unknown_outgoing_person_and_foreign_connection_never_bill(self):
        await self.emit(self.photo(owner=True))
        await self.flush()
        self.describe.assert_not_awaited()
        self.connection.user.id = 999
        await self.emit(self.photo(2))
        await self.flush()
        self.describe.assert_not_awaited()

    async def test_owner_takeover_discards_image_memory_without_stale_answer(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def describe(jpeg):
            entered.set()
            await release.wait()
            return ImageAnalysis('Синтетическое изображение')
        self.describe.side_effect = describe
        await self.emit(self.photo())
        await asyncio.wait_for(entered.wait(), 5)
        await self.emit(self.event(2, 'Отвечаю сам', owner=True))
        release.set()
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])
        self.describe.assert_awaited_once()
        self.assertFalse(any('[Изображение:' in entry.text for entry in self.memory.export_snapshot(self.key()).retained))

    async def test_memory_clear_during_image_processing_cannot_restore_old_context(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def describe(jpeg):
            entered.set()
            await release.wait()
            return ImageAnalysis('НЕ ДОЛЖНО ВЕРНУТЬСЯ')
        self.describe.side_effect = describe
        await self.emit(self.photo())
        await asyncio.wait_for(entered.wait(), 5)
        self.runtime.dialog_changed(101, 'connection-a', 202)
        release.set()
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.memory.export_snapshot(self.key()).retained, ())
