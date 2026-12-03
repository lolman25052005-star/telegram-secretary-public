"""Synthetic values, actual PTB objects/handlers and temporary SQLite; no API."""
import ast
from collections import defaultdict
from datetime import datetime, timezone
import importlib.util
from pathlib import Path
import sys
import tempfile
from types import ModuleType, SimpleNamespace
from typing import Optional
import unittest
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree
from html.parser import HTMLParser

from pydantic import BaseModel, Field
from telegram import Chat, Message, Update, User
from telegram.constants import ParseMode


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
fake_config, fake_ai = ModuleType('config'), ModuleType('ai')
fake_config.TELEGRAM_BOT_TOKEN = 'offline-summary-placeholder'
fake_ai.analyze_message = lambda *_: (_ for _ in ()).throw(AssertionError('No AI allowed'))
spec = importlib.util.spec_from_file_location('summary_format_main', ROOT / 'main.py')
main = importlib.util.module_from_spec(spec)
with patch.dict(sys.modules, {'config': fake_config, 'ai': fake_ai}):
    spec.loader.exec_module(main)
    import storage

from analysis_notifications import important_parts, summary_parts
from change_notifications import SIGNATURE

# Load the real pinned schema without importing the real client or config.
schema_source = ROOT / 'ai.py' if (ROOT / 'ai.py').is_file() else ROOT / 'base/ai.py'
schema = next(node for node in ast.parse(schema_source.read_text(encoding='utf-8')).body
              if isinstance(node, ast.ClassDef) and node.name == 'MessageAnalysis')
namespace = {'BaseModel': BaseModel, 'Field': Field, 'Optional': Optional}
exec(compile(ast.Module(body=[schema], type_ignores=[]), 'pinned-analysis-schema', 'exec'), namespace)
MessageAnalysis = namespace['MessageAnalysis']


def analysis(**kwargs):
    values = dict(importance=7, category='synthetic', summary='Synthetic summary',
                  action_required=False, action=None, requires_owner_decision=True,
                  event_detected=False, event_date=None, event_time=None, location=None,
                  suggested_reply='Synthetic reply')
    values.update(kwargs)
    return MessageAnalysis(**values)


def parsed(markup):
    root = ElementTree.fromstring('<root>' + markup + '</root>')
    assert all(node.tag in {'root', 'b', 'code', 'a'} for node in root.iter())
    assert all(node.attrib.get('href','').startswith('tg://user?id=') for node in root.iter('a'))
    visible = ''.join(root.itertext())
    assert len(visible.encode('utf-16-le')) // 2 <= 4096
    assert visible.endswith('\n\n' + SIGNATURE)
    return root, visible


def field_text(parts, labels):
    """Reconstruct field bodies from independently valid rendered HTML messages."""
    result = defaultdict(str)
    for part in parts:
        root, _ = parsed(part)
        for node in root.findall('b'):
            if node.text not in {label + ':' for label in labels}:
                continue
            tail = node.tail
            assert tail.startswith('\n')
            body = tail[1:]
            for suffix in ('\n\n' + SIGNATURE, '\n\n• ', '\n\n'):
                if body.endswith(suffix):
                    body = body[:-len(suffix)]
                    break
            else:
                raise AssertionError('Unknown section boundary')
            result[node.text[:-1]] += body
    return result


def document_text(content):
    class DocumentText(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []
        def handle_data(self, data):
            self.parts.append(data)
    parser = DocumentText()
    parser.feed(content.decode('utf-8') if isinstance(content, bytes) else content)
    return ''.join(parser.parts)


class AnalysisNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storage, 'DB_PATH', Path(self.temp.name) / 'synthetic.db')
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.parts = []
        self.documents = []
        self.seen_pending = []
        self.bot = SimpleNamespace(send_message=AsyncMock(side_effect=self.send),
                                   send_document=AsyncMock(side_effect=AnalysisNotificationTests.send_document.__get__(self)),
                                   get_business_connection=AsyncMock(return_value=SimpleNamespace(
                                       id='connection-a', is_enabled=True,
                                       user=SimpleNamespace(id=101, is_bot=False))))
        self.context = SimpleNamespace(bot=self.bot, application=SimpleNamespace(bot_data={}))
        self.addAsyncCleanup(main.stop_summary_runtime, self.context.application)
        self.pause = AsyncMock()
        patcher = patch.object(main.asyncio, 'sleep', self.pause)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.sender = User(202, 'Sender <&>', is_bot=False, username='sender')
        self.message = Message(1, datetime.now(timezone.utc), Chat(202, 'private'),
                               from_user=self.sender, text='Original synthetic message')

    async def send(self, **kwargs):
        self.assertEqual(kwargs['chat_id'], 101)
        self.assertEqual(kwargs['parse_mode'], ParseMode.HTML)
        self.assertTrue(kwargs['link_preview_options'].is_disabled)
        parsed(kwargs['text'])  # Telegram-like length gate, after HTML parsing.
        self.parts.append(kwargs['text'])
        self.seen_pending.append(len(storage.get_unsummarized_messages()))

    async def send_document(self, **kwargs):
        self.assertEqual(kwargs['chat_id'], 101)
        self.assertTrue(kwargs['filename'].endswith('.html'))
        self.assertIsInstance(kwargs['document'], bytes)
        self.assertIn('<!doctype html>', kwargs['document'].decode('utf-8'))
        self.documents.append(kwargs['document'])
        self.seen_pending.append(len(storage.get_unsummarized_messages()))

    def archive(self, value, number=1, *, deleted=False):
        storage.save_message('connection-a', 202, number, 202, 'Sender <&>', 'sender',
                             self.message.text, None, None, value)
        if deleted:
            storage.mark_deleted(202, number)

    async def test_actual_important_all_unbounded_schema_fields_lossless(self):
        values = dict(summary='<&>🙂\n ' * 1100, action=' a<&>🙂\n' * 900,
                      event_date='date<&>' * 650, event_time='time🙂' * 850,
                      location='место & ' * 800)
        value = analysis(**values, action_required=True, event_detected=True)
        await main.notify_important_message(self.message, value, self.context, expected_owner=101, owner_guard=lambda: True)
        self.assertGreater(len(self.parts), 5)
        actual = field_text(self.parts, ['Суть', 'Требуется действие', 'Дата', 'Время', 'Место'])
        for label, key in [('Суть', 'summary'), ('Требуется действие', 'action'),
                           ('Дата', 'event_date'), ('Время', 'event_time'), ('Место', 'location')]:
            self.assertEqual(actual[label], values[key])
        for part in self.parts:
            _, visible = parsed(part)
            # Claude N-17: retain sender/username and clickable identity, not raw IDs.
            self.assertNotIn('Telegram ID:', visible)
            self.assertIn('@sender', visible)
            self.assertIn('Sender <&>', visible)
        self.assertEqual(sum(call.args == (1.05,) for call in self.pause.await_args_list),
                         len(self.parts) - 1)

    async def test_actual_long_summary_preserves_db_edits_deletion_and_fields(self):
        value = analysis(summary='summary<&>🙂\n ' * 750,
                         action_required=True, action='action🙂 & ' * 600)
        self.archive(value, deleted=True)
        storage.update_message_text(202, 1, 'Edited original')
        before = dict(storage.get_message(202, 1))
        await main.send_summary(self.context)
        self.assertEqual(len(self.documents), 1)
        visible = document_text(self.documents[0])
        self.assertIn(value.summary, visible)
        self.assertIn(value.action, visible)
        after = dict(storage.get_message(202, 1))
        self.assertEqual(after, {**before, 'summarized': 1})
        self.assertTrue(all(count == 1 for count in self.seen_pending))
        self.assertIn('удалено в Telegram', visible)
        self.assertIn('@sender', visible)
        self.assertIn('Telegram ID 202', visible)
        self.assertEqual(self.parts, [])

    async def test_many_short_rows_pack_without_header_only_message(self):
        for number in range(1, 62):
            self.archive(analysis(summary=f'Synthetic row {number:02d}'), number)
        self.assertEqual(len(storage.get_unsummarized_messages()), 61)
        await main.send_summary(self.context)
        self.assertEqual(len(self.documents), 1)
        self.assertEqual(self.parts, [])
        joined = document_text(self.documents[0])
        for number in range(1, 62):
            self.assertEqual(joined.count(f'Synthetic row {number:02d}'), 1)
        self.assertIn('Sender <&>', joined)
        self.assertEqual(storage.get_unsummarized_messages(), [])

    async def test_important_threshold_and_unconfigured_chat_still_filter(self):
        for importance in (0, 6):
            await main.notify_important_message(self.message, analysis(importance=importance), self.context, expected_owner=101, owner_guard=lambda: True)
        self.bot.send_message.assert_not_awaited()
        await main.notify_important_message(self.message, analysis(importance=7), self.context, expected_owner=101, owner_guard=lambda: True)
        self.bot.send_message.assert_awaited_once()
        self.bot.send_message.reset_mock()
        storage.set_setting('notification_chat_id', '')
        await main.notify_important_message(self.message, analysis(), self.context, expected_owner=101, owner_guard=lambda: True)
        await main.send_summary(self.context)
        self.bot.send_message.assert_not_awaited()

    async def test_empty_summary_one_signed_message_without_mark(self):
        with patch.object(main, 'mark_summarized') as marker:
            await main.send_summary(self.context)
        self.assertEqual(len(self.parts), 1)
        self.assertIn('Новых сообщений нет.', parsed(self.parts[0])[1])
        marker.assert_not_called()

    async def test_failed_notice_after_document_stops_no_retry_and_keeps_rows_pending(self):
        self.archive(analysis(summary='x' * 12000))
        storage.save_message('unverified-connection', 303, 2, 303, 'Other', None, 'Not authorized', None, None)
        async def fail_notice(**kwargs):
            await self.send(**kwargs)
            raise TimeoutError('Synthetic uncertain send')
        self.bot.send_message.side_effect = fail_notice
        with self.assertRaises(TimeoutError):
            await main.send_summary(self.context)
        self.bot.send_document.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(len(storage.get_unsummarized_messages()), 2)
        # Deliberately no second operation: the later scheduled-repeat risk remains.

    async def test_important_failure_propagates_without_retry(self):
        self.bot.send_message.side_effect = TimeoutError('Synthetic uncertain send')
        with self.assertRaises(TimeoutError):
            await main.notify_important_message(self.message, analysis(summary='x' * 12000), self.context, expected_owner=101, owner_guard=lambda: True)
        self.bot.send_message.assert_awaited_once()

    async def test_manual_summary_real_owner_check_denies_outsider_and_group(self):
        self.archive(analysis())
        for sender_id, chat_id, chat_type in [(303, 303, 'private'), (101, -1, 'group')]:
            message = Message(9, datetime.now(timezone.utc), Chat(chat_id, chat_type),
                              from_user=User(sender_id, 'Synthetic user', is_bot=False), text='/summary')
            message.set_bot(self.bot)
            with patch.object(self.bot, 'send_message', new=AsyncMock()) as reply:
                await main.manual_summary(Update(9, message=message), self.context)
            reply.assert_not_awaited()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        owner = Message(10, datetime.now(timezone.utc), Chat(101, 'private'),
                        from_user=User(101, 'Owner', is_bot=False), text='/summary')
        await main.manual_summary(Update(10, message=owner), self.context)
        await self.context.application.bot_data['summary_runtime'].task
        self.assertEqual(storage.get_unsummarized_messages(), [])

    def test_astral_boundary_and_entities_never_split_markup_or_trim_whitespace(self):
        for size in (1, 1900, 2000, 4096, 9000):
            body = ' \n' + '🙂<&>"\'' * size + '\t '
            parts = important_parts(self.sender, analysis(summary=body))
            self.assertEqual(field_text(parts, ['Суть'])['Суть'], body)

    def test_invalid_late_unicode_rejected_before_any_part(self):
        value = analysis(summary='x' * 10000, action_required=True, action='bad\ud800')
        with self.assertRaises(ValueError):
            important_parts(self.sender, value)
        self.assertEqual(self.parts, [])

    def test_only_enabled_optional_fields_appear(self):
        value = analysis(summary='', action='must not appear', event_date='must not appear')
        parts = important_parts(self.sender, value)
        self.assertEqual(len(parts), 1)
        self.assertNotIn('must not appear', parsed(parts[0])[1])
        self.assertEqual(field_text(parts, ['Суть'])['Суть'], '')


if __name__ == '__main__':
    unittest.main()
