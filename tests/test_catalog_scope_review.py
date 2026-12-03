"""K-1 regressions: incoming text cannot authorize another chat or mailbox."""
import unittest
from unittest.mock import AsyncMock
import test_catalog_file_runtime as fixture
from test_catalog_file_runtime import asset


class CatalogScopeReviewTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.CatalogFileRuntimeTests.asyncSetUp
    pending = fixture.CatalogFileRuntimeTests.pending
    reply = fixture.CatalogFileRuntimeTests.reply
    no_send = fixture.CatalogFileRuntimeTests.no_send
    google_source = fixture.CatalogFileRuntimeTests.google_source

    async def test_foreign_chat_never_reaches_bytes_even_if_catalog_mis_scopes(self):
        self.runtime.item = asset(connection_id='connection-a', chat_id=303)
        self.runtime.store.find_exact.return_value = [self.runtime.item]
        self.assertTrue(await self.reply())
        self.archive.assert_not_awaited()
        self.no_send()
        self.runtime.store.find_exact.assert_called_once_with(101, 'report.pdf',
            connection_id='connection-a', chat_id=202)

    async def test_same_person_other_connection_is_not_current_dialog(self):
        self.runtime.item = asset(connection_id='other-connection', chat_id=202)
        self.runtime.store.find_exact.return_value = [self.runtime.item]
        self.assertTrue(await self.reply())
        self.archive.assert_not_awaited()
        self.no_send()

    async def test_explicit_gmail_never_searches_or_fetches_on_peer_authority(self):
        source = self.google_source()
        self.pending(text='Пришли мне файл report.pdf из Gmail')
        self.assertTrue(await self.reply())
        source.find_exact.assert_not_awaited()
        source.read.assert_not_awaited()
        self.archive.assert_not_awaited()
        self.no_send()

    async def test_missing_foreign_and_mailbox_produce_identical_public_response(self):
        replies = []
        for number, source in enumerate(('missing', 'foreign', 'gmail'), 1):
            self.pending(number, text='Пришли мне файл report.pdf' + (' из Gmail' if source == 'gmail' else ''))
            self.runtime.store.find_exact.return_value = [] if source == 'missing' else [asset(chat_id=303)]
            if source == 'gmail': self.google_source()
            self.bot.send_message.reset_mock()
            await self.reply()
            self.bot.send_message.assert_awaited_once()
            replies.append(self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual(len(set(replies)), 1)
        self.no_send()


if __name__ == '__main__':
    unittest.main()
