"""Real summary/notice handlers with synthetic SQLite and no provider network."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import User
from telegram.error import BadRequest, Forbidden
from test_analysis_notifications import main, analysis, storage
owner_journal = main.owner_journal


class JournalDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storage, 'DB_PATH', Path(self.temp.name) / 'synthetic.db')
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.context = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()),
                                       application=SimpleNamespace(bot_data={}))

    def records(self, summaries=True):
        return owner_journal.read(101, guard=lambda: True, summaries=summaries)

    async def test_summary_persists_result_once_and_refresh_does_not_send(self):
        with patch.object(main, 'synthesize_topics', new=AsyncMock(return_value=[])):
            await main.send_summary(self.context, expected_owner=101)
        item, = self.records()
        self.assertEqual(item['status'], 'delivered')
        full, = owner_journal.read(101, guard=lambda: True, summaries=True, entry_id=item['entry_id'])
        self.assertTrue(full['text'])
        self.records()
        self.records()
        self.context.bot.send_message.assert_awaited_once()

    async def test_failed_telegram_delivery_retains_result_without_retry(self):
        self.context.bot.send_message.side_effect = TimeoutError
        with patch.object(main, 'synthesize_topics', new=AsyncMock(return_value=[])):
            with self.assertRaises(TimeoutError):
                await main.send_summary(self.context, expected_owner=101)
        item, = self.records()
        self.assertEqual(item['status'], 'uncertain')
        self.assertTrue(item['preview'])
        self.context.bot.send_message.assert_awaited_once()

    async def test_journal_failure_does_not_suppress_existing_chat_delivery(self):
        with patch.object(owner_journal, 'begin', side_effect=RuntimeError), \
                patch.object(main, 'synthesize_topics', new=AsyncMock(return_value=[])):
            await main.send_summary(self.context, expected_owner=101)
        self.context.bot.send_message.assert_awaited_once()

    async def test_important_notice_is_retained_for_exact_owner(self):
        message = SimpleNamespace(from_user=User(202, 'Synthetic person', False),
                                  message_id=1,chat=SimpleNamespace(id=202),business_connection_id='synthetic')
        await main.notify_important_message(message, analysis(), self.context,
                                            expected_owner=101, owner_guard=lambda: True)
        item, = self.records(summaries=False)
        self.assertEqual(item['kind'], 'important')
        self.assertEqual(item['status'], 'delivered')
        detail, = owner_journal.read(101,guard=lambda:True,summaries=False,entry_id=item['entry_id'])
        self.assertIn('Synthetic summary', detail['text'])

    async def test_unauthorized_notification_is_not_journaled(self):
        message = SimpleNamespace(from_user=User(202, 'Synthetic person', False))
        await main.notify_important_message(message, analysis(), self.context,
                                            expected_owner=101, owner_guard=lambda: False)
        self.assertEqual(self.records(summaries=False), [])
        self.context.bot.send_message.assert_not_awaited()

    async def test_important_explicit_error_status_and_duplicate_suppression(self):
        message=SimpleNamespace(from_user=User(202,'Пример',False),message_id=44,
            chat=SimpleNamespace(id=202),business_connection_id='example')
        self.context.bot.send_message.side_effect=BadRequest('PRIVATE_REQUEST_DETAIL')
        with self.assertRaises(BadRequest):
            await main.notify_important_message(message,analysis(),self.context,
                expected_owner=101,owner_guard=lambda:True)
        item,=self.records(summaries=False)
        self.assertEqual(item['status'],'error')
        self.assertEqual(await main.notify_important_message(message,analysis(),self.context,
            expected_owner=101,owner_guard=lambda:True),'already_attempted')
        self.context.bot.send_message.assert_awaited_once()

    async def test_important_network_uncertainty_is_terminal_and_no_silent_retry(self):
        message=SimpleNamespace(from_user=User(202,'Пример',False),message_id=45,
            chat=SimpleNamespace(id=202),business_connection_id='example')
        self.context.bot.send_message.side_effect=TimeoutError()
        with self.assertRaises(TimeoutError):
            await main.notify_important_message(message,analysis(),self.context,
                expected_owner=101,owner_guard=lambda:True)
        item,=self.records(summaries=False)
        self.assertEqual(item['status'],'uncertain')
        self.assertEqual(await main.notify_important_message(message,analysis(),self.context,
            expected_owner=101,owner_guard=lambda:True),'already_attempted')
        self.context.bot.send_message.assert_awaited_once()
