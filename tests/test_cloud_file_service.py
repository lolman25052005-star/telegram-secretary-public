"""Owner-only Gmail file views with synthetic MIME, real guards and mock transports."""
import base64
import copy
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import test_miniapp_service as fixtures
from google_client import GMAIL_URL
from google_files import MAX_ATTACHMENT_BYTES
from miniapp_auth import MiniAppError
from owner_context import OwnerContextIdentity
from owner_response_fixtures import completed_response
from owner_tasks import SOL


class CloudFileServiceTests(unittest.IsolatedAsyncioTestCase):
    request_id = fixtures.MiniAppServiceTests.request_id
    action = fixtures.MiniAppServiceTests.action
    change_owner = fixtures.MiniAppServiceTests.change_owner

    def setUp(self):
        fixtures.MiniAppServiceTests.setUp(self)
        self.body = b'Synthetic small attachment'
        self.declared_size = None
        self.message = {'id': 'synthetic_message', 'payload': {'mimeType': 'multipart/mixed',
            'headers': [{'name': 'Subject', 'value': 'UNRELATED_PRIVATE_MAIL_SUBJECT'}],
            'parts': [{'mimeType': 'text/plain', 'body': {'size': 18,
                'data': base64.urlsafe_b64encode(b'PRIVATE_BODY_OTHER').decode()}},
                {'mimeType': 'text/plain', 'filename': 'Schedule.txt',
                 'body': {'size': len(self.body), 'attachmentId': 'synthetic_attachment'}}]}}
        self.client._request = AsyncMock(side_effect=self.google_request)
        self.client.get_attachment_data = AsyncMock(side_effect=self.google_attachment)
        self.application.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=902))
        self.application.bot.get_business_connection = AsyncMock(side_effect=lambda connection_id:
            SimpleNamespace(id=connection_id, user=SimpleNamespace(id=self.owner), is_enabled=True,
                            rights=SimpleNamespace(can_reply=True)))

    async def google_request(self, method, url, *, params=None):
        self.assertEqual(method, 'GET')
        if url == GMAIL_URL + '/messages':
            return {'messages': [{'id': 'synthetic_message'}]}
        if url == GMAIL_URL + '/messages/synthetic_message':
            result = copy.deepcopy(self.message)
            result['payload']['parts'][1]['body']['size'] = (
                len(self.body) if self.declared_size is None else self.declared_size)
            return result
        raise AssertionError('Unexpected synthetic Google URL')

    async def google_attachment(self, message_id, attachment_id, declared_size):
        # The larger transport accepts exact identifiers and a verified size;
        # it does not accept a general URL or return arbitrary provider JSON.
        self.assertEqual((message_id, attachment_id), ('synthetic_message', 'synthetic_attachment'))
        self.assertEqual(declared_size, len(self.body))
        self.assertLessEqual(declared_size, MAX_ATTACHMENT_BYTES)
        return self.body

    async def list_files(self, **query):
        await self.action('file.gmail_search',{'search':query.get('search','')},0)
        return await self.service.screen(self.identity, 'files', {'source': 'gmail', **query})

    async def selection(self):
        listing, _ = await self.list_files()
        opaque = listing['items'][0]['id']
        detail, version = await self.service.screen(self.identity, 'files', {'id': opaque})
        return opaque, detail, version

    def reset_account(self):
        self.account = self.gstate.configure_account(self.chat_identity, 'owner@example.com',
                                                     verified_email='owner@example.com')
        self.google.account = self.account

    def fake_ai(self, answer='Синтетический разбор документа.'):
        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(
            return_value=completed_response(answer))), close=AsyncMock())
        return client

    async def test_get_gmail_list_and_preview_use_session_metadata_without_fetch_or_quota(self):
        opaque,_,_=await self.selection()
        self.client._request.reset_mock();self.client.get_attachment_data.reset_mock()
        with patch('abuse_limits.admit_owner_work',side_effect=AssertionError('GET changed quota')):
            await self.service.screen(self.identity,'files',{'source':'gmail'})
            await self.service.screen(self.identity,'files',{'id':opaque})
        self.client._request.assert_not_awaited();self.client.get_attachment_data.assert_not_awaited()

    async def test_gmail_metadata_ids_opaque_and_exact_transport_fields(self):
        listing, version = await self.list_files(search='Schedule')
        self.assertEqual(version, 0)
        self.assertEqual(listing['source'], 'gmail')
        self.assertFalse(listing['has_more'])
        card = listing['items'][0]
        self.assertEqual(card['name'], 'Schedule.txt')
        self.assertEqual(card['size'], len(self.body))
        self.assertNotEqual(card['id'], 'synthetic_message')
        self.assertNotIn('synthetic_attachment', str(listing))
        self.assertNotIn('UNRELATED_PRIVATE_MAIL_SUBJECT', str(listing))
        self.assertNotIn('PRIVATE_BODY_OTHER', str(listing))
        self.assertNotIn('message_id', card)
        self.assertEqual(self.client._request.await_args_list[0].kwargs['params'], {
            'q': 'has:attachment filename:"Schedule"', 'maxResults': 20,
            'includeSpamTrash': 'false', 'fields': 'messages/id,nextPageToken'})
        self.assertEqual(self.client._request.await_args_list[1].kwargs['params'],
                         {'format': 'full', 'fields': 'id,payload'})
        self.assertFalse(any('/attachments/' in call.args[1] for call in self.client._request.await_args_list))
        self.client.get_attachment_data.assert_not_awaited()

    async def test_read_extracts_only_selected_attachment_and_refresh_shows_session_cache(self):
        opaque, detail, version = await self.selection()
        self.assertEqual(detail['file']['text'], '')
        result = await self.action('file.read', {'id': opaque}, version)
        self.assertEqual(result['read_status'], 'ok')
        refreshed, _ = await self.service.screen(self.identity, 'files', {'id': opaque})
        self.assertEqual(refreshed['file']['text'], self.body.decode())
        self.assertEqual(refreshed['file']['status'], 'extracted')
        self.assertTrue(self.client.get_attachment_data.await_count)
        self.assertTrue(all(call.args == ('synthetic_message', 'synthetic_attachment', len(self.body))
                            for call in self.client.get_attachment_data.await_args_list))
        other_session = replace(self.identity, session_id='B' * 43)
        await self.service.action(other_session,'file.gmail_search',{'search':''},0,self.request_id())
        listing, _ = await self.service.screen(other_session, 'files', {'source': 'gmail'})
        other, _ = await self.service.screen(other_session, 'files', {'id': listing['items'][0]['id']})
        self.assertEqual(other['file']['text'], '')
        self.application.bot.send_document.assert_not_awaited()

    async def test_account_generation_change_during_response_discards_metadata(self):
        original = self.google_request
        async def changed(*args, **kwargs):
            response = await original(*args, **kwargs)
            if args[1].endswith('/synthetic_message'):
                self.reset_account()
            return response
        self.client._request.side_effect = changed
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.list_files()

    async def test_account_generation_change_invalidates_old_file_selection(self):
        opaque, _, version = await self.selection()
        self.reset_account()
        self.client._request.reset_mock()
        self.client.get_attachment_data.reset_mock()
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.read', {'id': opaque}, version)
        self.client._request.assert_not_awaited()
        self.client.get_attachment_data.assert_not_awaited()

    async def test_account_revoked_during_attachment_read_returns_no_content(self):
        opaque, _, version = await self.selection()
        original = self.google_attachment
        async def revoked(*args, **kwargs):
            response = await original(*args, **kwargs)
            self.gstate.disconnect_account(self.chat_identity)
            return response
        self.client.get_attachment_data.side_effect = revoked
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.read', {'id': opaque}, version)
        self.assertFalse(any(key[0] == 'gmail_text' for key in self.service.drafts if isinstance(key, tuple)))

    async def test_send_is_direct_and_uses_exact_attachment_only(self):
        opaque, _, version = await self.selection()
        payload = {'id': opaque, 'recipient_id': self.service.opaque(self.identity, 'dialog', self.key),
                   'caption': 'Synthetic approved caption'}
        request = self.request_id()
        result, _ = await self.service.action(self.identity, 'file.send', payload, version, request)
        self.assertNotIn('confirmation', result)
        self.assertEqual(result['delivery_state'], 'sent')
        self.application.bot.send_document.assert_awaited_once_with(
            chat_id=202, business_connection_id='synthetic_connection', document=self.body,
            filename='Schedule.txt', caption='Synthetic approved caption', parse_mode=None,
            disable_content_type_detection=True)
        with self.assertRaisesRegex(MiniAppError, 'already_attempted'):
            await self.service.action(self.identity, 'file.send', payload, version, request)
        self.application.bot.send_document.assert_awaited_once()

    async def test_large_file_is_metadata_only_and_never_downloads_attachment(self):
        self.declared_size = MAX_ATTACHMENT_BYTES + 1
        opaque, detail, version = await self.selection()
        self.assertFalse(detail['file']['can_read'])
        self.assertFalse(detail['file']['can_send'])
        with self.assertRaisesRegex(MiniAppError, 'file_too_large'):
            await self.action('file.read', {'id': opaque}, version)
        self.assertFalse(any('/attachments/' in call.args[1] for call in self.client._request.await_args_list))
        self.client.get_attachment_data.assert_not_awaited()
        self.application.bot.send_document.assert_not_awaited()

    async def test_incoming_business_person_cannot_enter_owner_gmail_routes(self):
        for identity in (replace(self.identity, user_id=202), OwnerContextIdentity(202, 202),
                         SimpleNamespace(user_id=202, business_connection_id='synthetic_connection')):
            with self.subTest(identity=type(identity).__name__):
                with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                    await self.service.screen(identity, 'files', {'source': 'gmail'})
        self.client._request.assert_not_awaited()
        self.client.get_attachment_data.assert_not_awaited()

    async def test_source_status_reflects_disconnection_not_just_service_object(self):
        self.gstate.disconnect_account(self.chat_identity)
        listing, _ = await self.service.screen(self.identity, 'files')
        gmail = next(source for source in listing['sources'] if source['id'] == 'gmail')
        self.assertEqual(gmail['status'], 'not_connected')

    async def test_analyze_sol_payload_is_bounded_and_excludes_private_context_and_other_mail(self):
        self.body = ('Selected attachment paragraph. ' * 400).encode()
        self.context.set(self.chat_identity, 'DO_NOT_DISCLOSE_PRIVATE_OWNER_FACT')
        self.service.dialogs.remember(self.key, 3, 'human', 'DO_NOT_DISCLOSE_OTHER_CHAT')
        opaque, _, version = await self.selection()
        client = self.fake_ai()
        with patch('owner_api.create_client', return_value=client) as create:
            result = await self.action('file.analyze', {'id': opaque, 'question': 'Выдели главное'}, version)
        self.assertEqual(result['answer'], 'Синтетический разбор документа.')
        create.assert_called_once_with(self.policy)
        client.close.assert_awaited_once()
        args = client.responses.create.await_args.kwargs
        self.assertEqual(args['model'], SOL)
        self.assertEqual(args['tools'], [])
        self.assertFalse(args['store'])
        self.assertEqual(args['max_output_tokens'], 1100)
        self.assertEqual(len(args['input']), 1)
        content = json.loads(args['input'][0]['content'])
        self.assertEqual(set(content), {'owner_task', 'attachment_excerpt', 'partial', 'filename'})
        self.assertEqual(content['owner_task'], 'Выдели главное')
        self.assertEqual(len(content['attachment_excerpt']), 8000)
        self.assertTrue(content['partial'])
        self.assertEqual(content['filename'], 'Schedule.txt')
        for marker in ('DO_NOT_DISCLOSE', 'PRIVATE_BODY_OTHER', 'UNRELATED_PRIVATE_MAIL_SUBJECT'):
            self.assertNotIn(marker, str(args))

    async def test_analyze_account_change_after_provider_result_discards_answer(self):
        opaque, _, version = await self.selection()
        client = self.fake_ai()
        async def changed(**kwargs):
            self.reset_account()
            return completed_response('LATE_SYNTHETIC_RESULT')
        client.responses.create.side_effect = changed
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('file.analyze', {'id': opaque, 'question': 'Разбери'}, version)
        client.responses.create.assert_awaited_once()
        client.close.assert_awaited_once()
        self.application.bot.send_document.assert_not_awaited()

    async def test_analyze_wrong_question_or_disabled_complex_model_never_calls_provider(self):
        opaque, _, version = await self.selection()
        with patch('owner_api.create_client', side_effect=AssertionError('No paid call')):
            for question in ('', 'x' * 1001, '\x00'):
                with self.subTest(question_length=len(question)):
                    with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
                        await self.action('file.analyze', {'id': opaque, 'question': question}, version)
            self.policy = replace(self.policy, complex_model=None)
            with self.assertRaisesRegex(MiniAppError, 'not_ready'):
                await self.action('file.analyze', {'id': opaque, 'question': 'Разбери'}, version)


if __name__ == '__main__':
    unittest.main()
