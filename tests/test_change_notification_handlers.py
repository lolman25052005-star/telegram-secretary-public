"""Real PTB update/handler dispatch, fake bot callbacks and temporary SQLite only."""
import asyncio
from collections import defaultdict
from contextlib import redirect_stdout
from datetime import datetime, timezone
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
fake_config = ModuleType('config')
fake_config.TELEGRAM_BOT_TOKEN = 'offline-notification-placeholder'
fake_ai = ModuleType('ai')
fake_ai.analyze_message = lambda *_: (_ for _ in ()).throw(AssertionError('Unexpected AI call'))
spec = importlib.util.spec_from_file_location('notification_handlers_main', ROOT / 'main.py')
main = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'config': fake_config, 'ai': fake_ai}):
    spec.loader.exec_module(main)
    import storage

from change_notifications import SIGNATURE, deliver_change_notification
from telegram import BusinessMessagesDeleted, Chat, Message, Update, User
from telegram.constants import ParseMode
from telegram.ext import Application, BusinessMessagesDeletedHandler, MessageHandler, filters


class NotificationHandlerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        db_patch = patch.object(storage, 'DB_PATH', self.base / 'synthetic.db')
        db_patch.start()
        self.addCleanup(db_patch.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.pause = AsyncMock()
        async def deliver(**kwargs):
            return await deliver_change_notification(**kwargs, sleep=self.pause)
        delivery_patch = patch.object(main, 'deliver_change_notification', side_effect=deliver)
        delivery_patch.start()
        self.addCleanup(delivery_patch.stop)
        self.bot = SimpleNamespace(id=999, initialize=AsyncMock(), shutdown=AsyncMock(),
            get_business_connection=AsyncMock(return_value=SimpleNamespace(
                id='connection-a', is_enabled=True, user=SimpleNamespace(id=101),
                rights=SimpleNamespace(can_reply=True))),
            send_message=AsyncMock(), send_voice=AsyncMock(), send_video_note=AsyncMock(),
            send_photo=AsyncMock(), send_video=AsyncMock(), send_audio=AsyncMock(),
            send_document=AsyncMock())
        self.application = Application.builder().bot(self.bot).updater(None).job_queue(None).build()
        self.application.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE,
                                                    main.edited_business_message_handler))
        self.application.add_handler(BusinessMessagesDeletedHandler(main.deleted_business_messages_handler))
        self.errors = []
        async def error(_update, context):
            self.errors.append(type(context.error).__name__)
        self.application.add_error_handler(error)
        await self.application.initialize()
        self.addAsyncCleanup(self.cleanup_application)
        self.context = SimpleNamespace(bot=self.bot)

    async def cleanup_application(self):
        await main.stop_business_runtime(self.application)
        await self.application.shutdown()
        self.assertEqual(self.errors, [])

    def archive(self, message_id=1, text='Original', *, media=None, transcript=None):
        path = self.base / f'{message_id}.bin' if media else None
        if path:
            path.write_bytes(b'synthetic original media')
        storage.save_message('connection-a', 202, message_id, 202, 'Sender <&>', 'sender',
                             text, media, str(path) if path else None)
        if transcript:
            self.assertTrue(storage.save_voice_transcript('connection-a', 202, message_id,
                                                          transcript, 1))
        return path

    def edit(self, text, message_id=1, *, connection='connection-a', sender=202):
        message = Message(message_id, datetime.now(timezone.utc), Chat(202, 'private'),
                          from_user=User(sender, 'Sender', is_bot=False), text=text,
                          edit_date=datetime.now(timezone.utc), business_connection_id=connection)
        return Update(message_id, edited_business_message=message)

    def deletion(self, *ids, connection='connection-a'):
        return Update(900, deleted_business_messages=BusinessMessagesDeleted(
            connection, Chat(202, 'private'), list(ids)))

    async def dispatch(self, update):
        await asyncio.wait_for(self.application.process_update(update), 10)
        runtime = self.application.bot_data.get('business_runtime')
        if runtime:
            async def settle():
                while runtime.tasks:
                    await asyncio.gather(*tuple(runtime.tasks), return_exceptions=True)
                    await asyncio.sleep(0)
            await asyncio.wait_for(settle(), 20)

    def decoded_notices(self):
        results = []
        for call in self.bot.send_message.await_args_list:
            args = call.kwargs
            self.assertEqual(args['chat_id'], 101)
            self.assertEqual(args['parse_mode'], ParseMode.HTML)
            self.assertTrue(args['link_preview_options'].is_disabled)
            root = ElementTree.fromstring('<root>' + args['text'] + '</root>')
            visible = ''.join(root.itertext())
            self.assertLessEqual(len(visible.encode('utf-16-le')) // 2, 4096)
            self.assertTrue(visible.endswith('\n\n' + SIGNATURE))
            self.assertIn('Sender <&>', visible)
            self.assertIn('Чат: 202', visible)
            results.append((root, visible))
        return results

    def full_sections(self):
        bodies = defaultdict(str)
        for root, _ in self.decoded_notices():
            last = root.findall('b')[-1]
            bodies[last.text[:-1]] += last.tail[1:-len('\n\n' + SIGNATURE)]
        return bodies

    async def test_actual_long_edit_preserves_both_versions_and_bounded_html(self):
        before, after = '<&>' * 1365 + 'x', '🙂' * 2048
        self.archive(text=before)
        await self.dispatch(self.edit(after))
        row = storage.get_message(202, 1)
        self.assertEqual((row['original_text'], row['current_text']), (before, after))
        self.assertGreater(self.bot.send_message.await_count, 1)
        bodies = self.full_sections()
        self.assertEqual(bodies['Было'], before)
        self.assertEqual(bodies['Стало'], after)
        self.bot.send_document.assert_not_awaited()

    async def test_full_transcript_caption_and_voice_original_survive_deletion(self):
        caption, transcript = 'c' * 4096, 'Текст <&>🙂' * 1200
        path = self.archive(text=caption, media='voice', transcript=transcript)
        await self.dispatch(self.deletion(1))
        self.assertEqual(storage.get_message(202, 1)['deleted'], 1)
        self.assertEqual(storage.get_voice_transcript('connection-a', 202, 1), transcript)
        bodies = self.full_sections()
        self.assertEqual(bodies['Удалённое сообщение'], caption)
        self.assertEqual(bodies['Расшифровка голосового'], transcript)
        self.bot.send_voice.assert_awaited_once()
        self.assertTrue(self.bot.send_voice.await_args.kwargs['voice'].closed)
        self.assertEqual(path.read_bytes(), b'synthetic original media')

    async def test_first_text_failure_does_not_skip_media_or_later_deleted_id(self):
        first = self.archive(1, media='voice')
        second = self.archive(2, media='document')
        calls = 0
        async def send(**_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError('PRIVATE-SYNTHETIC-SEND-ERROR')
        self.bot.send_message.side_effect = send
        output = io.StringIO()
        with redirect_stdout(output):
            await self.dispatch(self.deletion(1, 2))
        self.assertEqual([storage.get_message(202, number)['deleted'] for number in (1, 2)], [1, 1])
        self.assertEqual(calls, 2)
        self.bot.send_voice.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()
        self.assertTrue(first.is_file() and second.is_file())
        self.assertNotIn('PRIVATE', output.getvalue())

    async def test_first_media_failure_does_not_abort_later_deleted_id(self):
        self.archive(1, media='voice')
        self.archive(2, media='document')
        self.bot.send_voice.side_effect = RuntimeError('PRIVATE-SYNTHETIC-MEDIA-ERROR')
        with redirect_stdout(io.StringIO()):
            await self.dispatch(self.deletion(1, 2))
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(storage.get_message(202, 2)['deleted'], 1)

    async def test_formatting_failure_still_attempts_actual_media_helper(self):
        self.archive(media='voice')
        with patch.object(main, 'change_parts', side_effect=ValueError('PRIVATE-SYNTHETIC-FORMAT')):
            with redirect_stdout(io.StringIO()):
                await self.dispatch(self.deletion(1))
        self.bot.send_message.assert_not_awaited()
        self.bot.send_voice.assert_awaited_once()
        self.assertEqual(storage.get_message(202, 1)['deleted'], 1)

    async def test_foreign_connection_and_sender_do_not_modify_or_notify(self):
        self.archive()
        await main.process_edited_business_message(self.edit('Forged', connection='foreign'), self.context, expected_owner=101, owner_guard=lambda: True)
        await main.process_edited_business_message(self.edit('Forged', sender=303), self.context, expected_owner=101, owner_guard=lambda: True)
        await main.process_deleted_business_messages(self.deletion(1, connection='foreign'), self.context, expected_owner=101, owner_guard=lambda: True)
        row = storage.get_message(202, 1)
        self.assertEqual((row['current_text'], row['deleted']), ('Original', 0))
        self.bot.send_message.assert_not_awaited()

    async def test_duplicate_deletion_and_unchanged_edit_do_not_repeat_send(self):
        self.archive(media='voice')
        await self.dispatch(self.edit('Original'))
        self.bot.send_message.assert_not_awaited()
        update = self.deletion(1)
        await self.dispatch(update)
        await self.dispatch(update)
        self.bot.send_message.assert_awaited_once()
        self.bot.send_voice.assert_awaited_once()

    async def test_actual_media_helper_ack_missing_and_all_supported_types(self):
        path = self.archive(media='voice')
        for media_type, method in (('voice', 'send_voice'), ('video_note', 'send_video_note'),
                                   ('photo', 'send_photo'), ('video', 'send_video'),
                                   ('audio', 'send_audio'), ('document', 'send_document')):
            self.assertIs(await main.send_archived_media(self.context, 101, media_type, str(path)), True)
            getattr(self.bot, method).assert_awaited_once()
        self.assertIs(await main.send_archived_media(self.context, 101, 'voice', None), False)
        self.assertIs(await main.send_archived_media(self.context, 101, 'voice', str(self.base / 'missing')), False)
        self.assertIs(await main.send_archived_media(self.context, 101, 'unknown', str(path)), False)


if __name__ == '__main__':
    unittest.main()
