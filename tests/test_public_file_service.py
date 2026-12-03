"""Synthetic public URL owner flows. Source transport is mocked; no network I/O."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_miniapp_service as fixtures
from miniapp_auth import MiniAppError
from owner_response_fixtures import completed_response
from public_file_source import PublicFileError, PublicFileSource


class PublicFileServiceTests(unittest.IsolatedAsyncioTestCase):
    request_id = fixtures.MiniAppServiceTests.request_id
    action = fixtures.MiniAppServiceTests.action
    change_owner = fixtures.MiniAppServiceTests.change_owner

    def setUp(self):
        fixtures.MiniAppServiceTests.setUp(self)
        self.data = b'Synthetic public file text'
        self.filename = 'schedule.txt'
        self.mime_type = 'text/plain'
        self.url = 'https://example.com/schedule.txt'
        active = patch('public_file_service.PublicFileSource.fetch', new=AsyncMock(side_effect=self.fetch))
        self.fetch_mock = active.start(); self.addCleanup(active.stop)
        self.application.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=901))
        self.application.bot.get_business_connection = AsyncMock(side_effect=lambda connection_id:
            SimpleNamespace(id=connection_id, user=SimpleNamespace(id=self.owner), is_enabled=True,
                            rights=SimpleNamespace(can_reply=True)))

    async def fetch(self, url):
        return {'source_url': url, 'origin_chain': (url,), 'data': self.data, 'filename': self.filename, 'mime_type': self.mime_type}

    async def opened(self):
        result = await self.action('file.open_url', {'url': self.url}, 0)
        detail, version = await self.service.screen(self.identity, 'files', {'id': result['id']})
        return result['id'], detail, version

    async def pending(self, opaque, version):
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key),
                   'caption': 'Approved synthetic caption'}
        # Legacy pending tokens remain single-use after the policy change.
        with patch('file_service.requires_confirmation', return_value=True):
            first = await self.action('file.send', payload, version)
        self.application.bot.send_document.assert_not_awaited()
        return {**payload, 'confirmation_token': first['confirmation']['token']}

    async def test_open_read_refresh_and_confirmed_send_use_same_exact_public_file(self):
        opaque, detail, version = await self.opened()
        self.assertNotIn(self.url, str(detail))
        self.assertNotIn(self.data.decode(), str(detail))
        self.assertEqual(detail['file']['source'], 'public')
        self.assertNotIn('content_sha256', detail['file'])
        read = await self.action('file.read', {'id': opaque}, version)
        self.assertEqual(read['read_status'], 'ok')
        detail, version = await self.service.screen(self.identity, 'files', {'id': opaque})
        self.assertEqual(detail['file']['text'], self.data.decode())
        self.assertEqual(detail['file']['status'], 'extracted')
        pending = await self.pending(opaque, version)
        response = await self.action('file.send', pending, version)
        self.assertEqual(response['delivery_state'], 'sent')
        self.application.bot.send_document.assert_awaited_once_with(chat_id=202,
            business_connection_id='synthetic_connection', document=self.data, filename='schedule.txt',
            caption='Approved synthetic caption', parse_mode=None, disable_content_type_detection=True)

    async def test_get_public_preview_neither_fetches_nor_consumes_work_quota(self):
        opaque,_,_=await self.opened()
        self.fetch_mock.reset_mock()
        with patch('abuse_limits.admit_owner_work',side_effect=AssertionError('GET changed quota')):
            await self.service.screen(self.identity,'files',{'id':opaque})
        self.fetch_mock.assert_not_awaited()

    async def test_public_non_drive_file_sends_directly(self):
        opaque, detail, version = await self.opened()
        self.assertFalse(detail['file']['requires_confirmation'])
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key)}
        result = await self.action('file.send', payload, version)
        self.assertEqual(result['delivery_state'], 'sent')
        self.assertNotIn('confirmation', result)
        self.application.bot.send_document.assert_awaited_once()

    async def test_drive_link_requires_confirmation_despite_forged_client_source(self):
        self.url = 'https://drive.google.com/file/123'
        opaque, detail, version = await self.opened()
        self.assertTrue(detail['file']['requires_confirmation'])
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key),
                   'source': 'telegram', 'requires_confirmation': False, 'origin_chain': ['https://example.com/a']}
        result = await self.action('file.send', payload, version)
        self.assertIn('confirmation', result)
        self.application.bot.send_document.assert_not_awaited()
        result = await self.action('file.send', {**payload,
            'confirmation_token': result['confirmation']['token']}, version)
        self.assertEqual(result['delivery_state'], 'sent')
        self.application.bot.send_document.assert_awaited_once()

    async def test_drive_redirect_then_public_final_stays_confirmation_bound(self):
        async def redirected(url):
            self.assertEqual(url, self.url)  # Refetch the original, not final URL.
            result = await self.fetch(url)
            return {**result, 'source_url': 'https://example.com/final.txt',
                'origin_chain': (url, 'https://drive.google.com/file/123', 'https://example.com/final.txt')}
        self.fetch_mock.side_effect = redirected
        opaque, detail, version = await self.opened()
        self.assertTrue(detail['file']['requires_confirmation'])
        value = self.service.resolve(self.identity, 'file', opaque)
        self.assertEqual(value['original_url'], self.url)
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key)}
        result = await self.action('file.send', payload, version)
        self.assertIn('confirmation', result)
        self.application.bot.send_document.assert_not_awaited()

    async def test_new_drive_redirect_with_identical_bytes_requires_reopening(self):
        opaque, _, version = await self.opened()
        async def changed(url):
            result = await self.fetch(url)
            return {**result, 'origin_chain': (url, 'https://drive.google.com/file/123', url)}
        self.fetch_mock.side_effect = changed
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key)}
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', payload, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_hash_substitution_after_preview_or_confirmation_never_sends(self):
        opaque, _, version = await self.opened()
        pending = await self.pending(opaque, version)
        self.data = b'Substituted public content'
        for action, payload in (('file.read', {'id': opaque}), ('file.send', pending)):
            with self.subTest(action=action):
                with self.assertRaisesRegex(MiniAppError, 'stale'):
                    await self.action(action, payload, version)
        # GET is now a stored preview. Source revalidation remains mandatory on POST.
        calls=self.fetch_mock.await_count
        preview,_=await self.service.screen(self.identity, 'files', {'id':opaque})
        self.assertEqual(preview['file']['name'],'schedule.txt')
        self.assertEqual(self.fetch_mock.await_count,calls)
        self.application.bot.send_document.assert_not_awaited()

    async def test_open_preview_read_reuse_one_source_concurrency_pool(self):
        with patch('public_file_service.PublicFileSource', wraps=PublicFileSource) as factory:
            opaque, _, version = await self.opened()
            source = self.service.public_source()
            await self.action('file.read', {'id': opaque}, version)
            await self.service.screen(self.identity, 'files', {'id': opaque})
            factory.assert_called_once_with()
            self.assertIs(self.service.public_source(), source)

    async def test_filename_or_mime_substitution_rejected_even_with_identical_bytes(self):
        opaque, _, version = await self.opened()
        self.filename = 'other-name.txt'
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.read', {'id': opaque}, version)
        self.filename = 'schedule.txt'; self.mime_type = 'application/octet-stream'
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.read', {'id': opaque}, version)

    async def test_unknown_or_foreign_session_file_never_fetches_url(self):
        opaque, _, version = await self.opened()
        self.fetch_mock.reset_mock()
        for identity in (replace(self.identity, user_id=202), replace(self.identity, session_id='Z' * 43)):
            with self.assertRaises(MiniAppError):
                await self.service.screen(identity, 'files', {'id': opaque})
        with self.assertRaises(MiniAppError):
            await self.action('file.read', {'id': 'not_an_opaque_id'}, version)
        self.fetch_mock.assert_not_awaited()

    async def test_owner_change_during_open_discards_fetched_content(self):
        async def changed(url):
            result = await self.fetch(url)
            self.change_owner()
            return result
        self.fetch_mock.side_effect = changed
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.action('file.open_url', {'url': self.url}, 0)
        self.assertEqual(self.service.ids, {})

    async def test_public_source_errors_are_safe_and_have_no_raw_url_or_response(self):
        self.fetch_mock.side_effect = PublicFileError('public_file_address_blocked')
        with self.assertRaisesRegex(MiniAppError, '^public_file_unavailable$') as error:
            await self.action('file.open_url', {'url': self.url}, 0)
        self.assertEqual(error.exception.status, 422)

    async def test_public_send_confirmation_single_use_and_uncertain_result_not_retried(self):
        opaque, _, version = await self.opened()
        pending = await self.pending(opaque, version)
        self.application.bot.send_document.side_effect = TimeoutError('Synthetic timeout')
        result = await self.action('file.send', pending, version)
        self.assertEqual(result['delivery_state'], 'unknown')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_cache_is_bounded_and_never_keeps_original_bytes(self):
        for number in range(12):
            self.data = ('Synthetic document ' + str(number)).encode()
            self.url = f'https://example.com/file{number}.txt'
            opaque, _, version = await self.opened()
            await self.action('file.read', {'id': opaque}, version)
        cached = [value for key, value in self.service.drafts.items()
                  if isinstance(key, tuple) and key[0] == 'public_text']
        self.assertEqual(len(cached), 10)
        self.assertTrue(all(isinstance(item['text'], str) and len(item['text']) <= 12000 for item in cached))
        self.assertTrue(all('data' not in item for item in cached))
        self.assertTrue(all('data' not in entry[3] for entry in self.service.ids.values()
                            if isinstance(entry[3], dict)))

    async def test_explicit_analysis_parses_result_and_checks_owner_after_provider(self):
        opaque, _, version = await self.opened()
        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(
            return_value=completed_response('Synthetic public analysis'))), close=AsyncMock())
        with patch('owner_api.create_client', return_value=client):
            result = await self.action('file.analyze', {'id': opaque, 'question': 'О чём файл?'}, version)
        self.assertEqual(result['answer'], 'Synthetic public analysis')
        client.close.assert_awaited_once()
        async def changed(**kwargs):
            self.change_owner()
            return completed_response('LATE_SYNTHETIC_PRIVATE_RESULT')
        client.responses.create.side_effect = changed
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                await self.action('file.analyze', {'id': opaque, 'question': 'Ещё раз'}, version)
        self.assertEqual(client.close.await_count, 2)


if __name__ == '__main__':
    unittest.main()
