"""Offline command regression tests with a temporary SQLite database."""
import importlib
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from contextlib import closing, redirect_stderr
import io
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, Update, User

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# Import handlers without loading .env or constructing an OpenAI client.
fake_config = ModuleType('config')
fake_config.TELEGRAM_BOT_TOKEN = 'offline-test-placeholder'
fake_ai = ModuleType('ai')
fake_ai.analyze_message = lambda *_: (_ for _ in ()).throw(AssertionError('Unexpected AI call'))
with patch.dict(sys.modules, {'config': fake_config, 'ai': fake_ai}):
    main = importlib.import_module('main')
    ui = importlib.import_module('ui')
    storage = importlib.import_module('storage')


class OwnerAccessTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(storage, 'DB_PATH', Path(self.temp.name) / 'test.db')
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.context = SimpleNamespace(bot=SimpleNamespace(id=999, username='SyntheticSecretary',
                                                           send_message=AsyncMock()),
                                       application=SimpleNamespace(bot_data={}))
        self.addAsyncCleanup(main.stop_summary_runtime, self.context.application)

    def update(self, user_id=101, chat_type='private', chat_id=None, *, sender_bot=False):
        message = Message(1, datetime.now(timezone.utc),
                          Chat(user_id if chat_id is None else chat_id, chat_type),
                          from_user=User(user_id, 'Synthetic user', is_bot=sender_bot), text='/start')
        message.set_bot(self.context.bot)
        update = Update(1, message=message)
        update.set_bot(self.context.bot)
        return update

    def assert_control_denied(self, handler, chat_id):
        # Silent rejection avoids replying to outsiders or group commands.
        self.context.bot.send_message.assert_not_awaited()

    def test_rejected_credential_is_not_logged_at_startup(self):
        output = io.StringIO()
        with patch.object(main, 'main', side_effect=main.InvalidToken('synthetic-private-credential')), redirect_stderr(output):
            result = main.run()
        self.assertEqual(result, 1)
        self.assertIn('Check the configured secret', output.getvalue())
        self.assertNotIn('synthetic-private-credential', output.getvalue())
        self.assertNotIn('Traceback', output.getvalue())

    def handlers(self):
        return [main.start, main.testnotify, main.manual_summary,
                ui.show_menu, ui.status_command, ui.help_command]

    async def test_outsider_denied_by_every_control_handler(self):
        for handler in self.handlers():
            with self.subTest(handler=handler.__name__):
                self.context.bot.send_message.reset_mock()
                update = self.update(202)
                with patch.object(main, 'get_unsummarized_messages') as read_main, \
                     patch.object(ui, 'get_unsummarized_messages') as read_ui, \
                     patch.object(main, 'mark_summarized') as mark:
                    await handler(update, self.context)
                    read_main.assert_not_called()
                    read_ui.assert_not_called()
                    mark.assert_not_called()
                self.assert_control_denied(handler, 202)
                self.assertEqual(storage.get_setting('notification_chat_id'), '101')
                self.assertEqual(storage.get_setting('owner_user_id'), '101')

    async def test_owner_commands_denied_in_groups(self):
        for handler in self.handlers():
            with self.subTest(handler=handler.__name__):
                self.context.bot.send_message.reset_mock()
                update = self.update(chat_type='supergroup', chat_id=-500)
                with patch.object(main, 'get_unsummarized_messages') as read_main, \
                     patch.object(ui, 'get_unsummarized_messages') as read_ui, \
                     patch.object(main, 'mark_summarized') as mark:
                    await handler(update, self.context)
                    read_main.assert_not_called()
                    read_ui.assert_not_called()
                    mark.assert_not_called()
                self.assert_control_denied(handler, -500)
        self.assertEqual(storage.get_setting('notification_chat_id'), '101')
        self.assertEqual(storage.get_setting('owner_user_id'), '101')

    async def test_start_cannot_claim_empty_database(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db, db:
            db.execute('DELETE FROM settings')
        update = self.update(202)
        await main.start(update, self.context)
        self.assertIsNone(storage.get_setting('owner_user_id'))
        self.assertIsNone(storage.get_setting('notification_chat_id'))
        self.context.bot.send_message.assert_not_awaited()

    async def test_malformed_owner_fails_closed(self):
        for value in ['invalid', '', '-1', '0']:
            storage.set_setting('owner_user_id', value)
            self.assertFalse(await ui.check_owner(self.update()))

    async def test_missing_identity_and_wrong_chat_fail_closed(self):
        for field in ['effective_user', 'effective_chat', 'effective_message']:
            # Malformed-shape unit inputs intentionally remain explicit stubs;
            # valid handler inputs above use immutable actual Telegram objects.
            update = SimpleNamespace(
                effective_user=SimpleNamespace(id=101, is_bot=False),
                effective_chat=SimpleNamespace(id=101, type='private'),
                effective_message=SimpleNamespace(reply_text=AsyncMock()))
            setattr(update, field, None)
            self.assertFalse(await ui.check_owner(update))
        self.assertFalse(await ui.check_owner(self.update(chat_id=202)))
        self.assertFalse(await ui.check_owner(self.update(sender_bot=True)))

    async def test_owner_start_and_ui_work_in_private(self):
        for handler in [main.start, ui.show_menu, ui.status_command, ui.help_command]:
            with self.subTest(handler=handler.__name__):
                self.context.bot.send_message.reset_mock()
                update = self.update()
                with patch.object(ui, 'get_unsummarized_messages', return_value=[]):
                    await handler(update, self.context)
                self.context.bot.send_message.assert_awaited_once()
                self.assertEqual(self.context.bot.send_message.await_args.kwargs['chat_id'], 101)
                self.assertNotEqual(self.context.bot.send_message.await_args.kwargs['text'], 'Доступ запрещён.')

    async def test_owner_notification_works(self):
        await main.testnotify(self.update(), self.context)
        self.context.bot.send_message.assert_awaited_once()
        self.assertEqual(self.context.bot.send_message.await_args.kwargs['chat_id'], 101)

    async def test_owner_manual_summary_works(self):
        with patch.object(main, 'send_summary', new_callable=AsyncMock) as summary:
            await main.manual_summary(self.update(), self.context)
            await self.context.application.bot_data['summary_runtime'].task
        summary.assert_awaited_once()
        self.assertEqual(summary.await_args.args, (self.context,))
        self.assertEqual(summary.await_args.kwargs['expected_owner'], 101)
        self.assertTrue(summary.await_args.kwargs['owner_guard']())

    async def test_scheduled_summary_still_works_without_update(self):
        with patch.object(main, 'get_unsummarized_messages', return_value=[]):
            await main.send_summary(self.context)
        self.context.bot.send_message.assert_awaited_once()
        self.assertEqual(self.context.bot.send_message.await_args.kwargs['chat_id'], 101)


if __name__ == '__main__':
    unittest.main()
