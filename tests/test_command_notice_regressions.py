"""Offline regressions for command admission and bounded owner notifications."""
from types import SimpleNamespace
from unittest.mock import patch
import unittest
from telegram import Update, User
import test_owner_access as access
import test_journal_delivery as journal

class CommandIngressRegression(unittest.IsolatedAsyncioTestCase):
    setUp = access.OwnerAccessTests.setUp
    update = access.OwnerAccessTests.update
    handlers = access.OwnerAccessTests.handlers

    async def test_edited_commands_never_execute(self):
        for handler in self.handlers():
            with self.subTest(handler=handler.__name__):
                self.context.bot.send_message.reset_mock()
                original = self.update()
                edited = Update(5, edited_message=original.message)
                with patch.object(access.main, 'submit_summary') as summary:
                    await handler(edited, self.context)
                    summary.assert_not_called()
                self.context.bot.send_message.assert_not_awaited()

    async def test_untrusted_commands_are_silent(self):
        for handler in self.handlers():
            for update in (self.update(202), self.update(chat_type='supergroup',chat_id=-500)):
                with self.subTest(handler=handler.__name__,chat=update.effective_chat.id):
                    self.context.bot.send_message.reset_mock()
                    await handler(update,self.context)
                    self.context.bot.send_message.assert_not_awaited()

class NoticeQuotaRegression(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = journal.JournalDeliveryTests.asyncSetUp
    records = journal.JournalDeliveryTests.records

    async def notice(self, number, peer=202):
        message=SimpleNamespace(from_user=User(peer,'Synthetic',False),message_id=number,
            chat=SimpleNamespace(id=peer),business_connection_id='test-connection')
        return await journal.main.notify_important_message(message,journal.analysis(),self.context,
            expected_owner=101,owner_guard=lambda:True)

    async def test_peer_flood_is_bounded_and_requests_remain_in_journal(self):
        with patch.object(journal.owner_journal.time,'time',return_value=1000):
            outcomes=[await self.notice(n) for n in range(1,7)]
            self.assertEqual(outcomes.count('delivered'),3)
            self.assertEqual(outcomes.count('unavailable'),3)
            self.assertEqual(self.context.bot.send_message.await_count,3)
            records=self.records(summaries=False)
            self.assertEqual(len(records),6)
            self.assertTrue(all(item['preview'] for item in records))
            self.assertEqual(await self.notice(7,peer=303),'delivered')
            self.assertEqual(await self.notice(1),'already_attempted')
        with patch.object(journal.owner_journal.time,'time',return_value=1061):
            self.assertEqual(await self.notice(8),'delivered')

    async def test_hourly_cap_survives_minute_windows_and_expires(self):
        for n in range(1,11):
            with patch.object(journal.owner_journal.time,'time',return_value=1000+61*n):
                self.assertEqual(await self.notice(n),'delivered')
        with patch.object(journal.owner_journal.time,'time',return_value=1671):
            self.assertEqual(await self.notice(11),'unavailable')
            self.assertEqual(len(self.records(summaries=False)),11)
        self.assertEqual(self.context.bot.send_message.await_count,10)
        with patch.object(journal.owner_journal.time,'time',return_value=4662):
            self.assertEqual(await self.notice(12),'delivered')

if __name__=='__main__':unittest.main()
