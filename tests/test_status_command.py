"""Actual status handler/PTB messages, synthetic private DB/media only."""
from contextlib import contextmanager
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from xml.etree import ElementTree

from telegram import Chat, Message, Update, User

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import storage
import media_archive
spec = importlib.util.spec_from_file_location('status_ui', ROOT / 'ui.py')
ui = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ui)


class StatusCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.database = self.base / 'actual-store' / 'synthetic.db'
        self.media = self.base / 'actual-media'
        self.media.mkdir()
        for module, name, value in ((storage, 'DB_PATH', self.database),
                                     (media_archive, 'MEDIA_DIR', self.media)):
            patcher = patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.bot = SimpleNamespace(id=999, send_message=AsyncMock(),
                                   delete_message=AsyncMock(return_value=True))
        self.context = SimpleNamespace(bot=self.bot,
                                       application=SimpleNamespace(bot_data={}))
        patcher = patch.dict(os.environ, {'SECRETARY_OWNER_ASK_ENABLED': '0', 'SECRETARY_VOICE_ENABLED': '0'})
        patcher.start()
        self.addCleanup(patcher.stop)

    def event(self, owner=101):
        message = Message(1, datetime.now(timezone.utc), Chat(owner, 'private'),
                          from_user=User(owner, 'Synthetic user', is_bot=False), text='/status')
        message.set_bot(self.bot)
        return Update(1, message=message)

    async def status(self):
        await ui.status_command(self.event(), self.context)
        args = self.bot.send_message.await_args.kwargs
        self.assertEqual(args['chat_id'], 101)
        self.assertEqual(args['parse_mode'], 'HTML')
        self.assertIsNone(args.get('reply_markup'))
        root = ElementTree.fromstring('<r>' + args['text'] + '</r>')
        text = ''.join(root.itertext())
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 4096)
        self.assertNotIn(str(self.base), text)
        return text

    async def test_actual_paths_override_cwd_and_counts_do_not_load_message_bodies(self):
        storage.save_message('synthetic', 202, 1, 202, 'Sender', None, 'PRIVATE-CONTENT', None, None)
        for name in ('one.bin', 'two.bin'):
            (self.media / name).write_bytes(b'synthetic media')
        nested = self.media / 'nested'
        nested.mkdir()
        (nested / 'not-counted.bin').write_bytes(b'nested fixture')
        unrelated = self.base / 'other-cwd'
        unrelated.mkdir()
        old_cwd = Path.cwd()
        before = self.database.read_bytes()
        try:
            os.chdir(unrelated)
            with patch.object(ui, 'get_unsummarized_messages', side_effect=AssertionError('Do not load bodies')):
                text = await self.status()
        finally:
            os.chdir(old_cwd)
        self.assertIn('База данных: доступна', text)
        self.assertIn('Сообщений до сводки: 1', text)
        self.assertIn('Сохранённых медиафайлов: 2', text)
        self.assertNotIn('PRIVATE', text)
        self.assertEqual(self.database.read_bytes(), before)

    async def test_actual_disabled_flags_and_runtime_auto_reply_values(self):
        for value in ('0', 'false', 'off'):
            storage.set_setting('auto_reply_enabled', value)
            text = await self.status()
            self.assertIn('Автоответы: настроено: выключены', text)
            self.assertIn('Личные AI-задачи: настроено: выключено', text)
            self.assertIn('Распознавание голосовых: настроено: выключено', text)
        # Match the runtime's exact case-sensitive setting semantics.
        storage.set_setting('auto_reply_enabled', 'FALSE')
        self.assertIn('Автоответы: настроено: включены', await self.status())

    async def test_enabled_flags_are_configuration_not_live_acceptance(self):
        with patch.dict(os.environ, {'SECRETARY_OWNER_ASK_ENABLED': '1', 'SECRETARY_VOICE_ENABLED': '1'}):
            text = await self.status()
        self.assertIn('Личные AI-задачи: настроено: включено', text)
        self.assertIn('Распознавание голосовых: настроено: включено', text)
        self.assertIn('Приём Business-сообщений здесь не проверяется.', text)
        self.assertIn('06:00 · 15:00 · 21:00', text)

    async def test_invalid_feature_flag_does_not_echo_value(self):
        with patch.dict(os.environ, {'SECRETARY_OWNER_ASK_ENABLED': 'PRIVATE-INVALID',
                                    'SECRETARY_VOICE_ENABLED': 'yes'}):
            text = await self.status()
        self.assertIn('Личные AI-задачи: ошибка настройки', text)
        self.assertIn('Распознавание голосовых: ошибка настройки', text)
        self.assertNotIn('PRIVATE', text)

    async def test_outsider_denied_before_any_extra_filesystem_or_count_work(self):
        with patch.object(ui, '_status_database') as database, \
             patch.object(ui, '_status_media_count') as media, \
             patch.object(ui, '_status_feature_flag') as feature:
            await ui.status_command(self.event(202), self.context)
        database.assert_not_called()
        media.assert_not_called()
        feature.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    def test_missing_database_check_never_creates_it(self):
        missing = self.base / 'missing.db'
        with patch.object(storage, 'DB_PATH', missing):
            result = ui._status_database()
        self.assertEqual(result[0], 'не найдена')
        self.assertFalse(missing.exists())

    def test_database_is_opened_read_only_and_counts_only_metadata(self):
        opened, statements = [], []
        original = sqlite3.connect
        def connect(*args, **kwargs):
            opened.append((args, kwargs))
            db = original(*args, **kwargs)
            db.set_trace_callback(statements.append)
            return db
        with patch.object(ui.sqlite3, 'connect', side_effect=connect):
            result = ui._status_database()
        self.assertEqual(result[0], 'доступна')
        self.assertTrue(opened[0][0][0].endswith('?mode=ro'))
        self.assertTrue(opened[0][1]['uri'])
        self.assertEqual(statements, ["SELECT key, value FROM settings WHERE key IN ('notification_chat_id', 'auto_reply_enabled')",
                                      'SELECT COUNT(*) FROM messages WHERE summarized = 0'])

    def test_database_read_failure_is_safe_and_does_not_claim_enabled(self):
        with patch.object(ui.sqlite3, 'connect', side_effect=sqlite3.OperationalError('PRIVATE-ERROR')):
            result = ui._status_database()
        self.assertEqual(result, ('проверка недоступна', 'недоступно', 'настройка недоступна', 'настройка недоступна'))

    def test_media_scan_is_bounded_flat_and_does_not_follow_file_links(self):
        yielded = []
        entry = SimpleNamespace(is_file=Mock(return_value=True))
        def entries():
            for index in range(100_000):
                yielded.append(index)
                yield entry
        @contextmanager
        def scandir(_directory):
            yield entries()
        with patch.object(ui.os, 'scandir', side_effect=scandir):
            result = ui._status_media_count()
        self.assertEqual(result, 'не менее 1000 (проверка ограничена)')
        self.assertEqual(len(yielded), 1001)
        self.assertEqual(entry.is_file.call_count, 1000)
        self.assertTrue(all(call.kwargs == {'follow_symlinks': False} for call in entry.is_file.call_args_list))


if __name__ == '__main__':
    unittest.main()
