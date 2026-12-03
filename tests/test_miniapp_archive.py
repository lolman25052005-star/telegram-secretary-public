"""Bounded owner JSON import upload: synthetic buffers and loopback only."""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web
from miniapp_auth import MiniAppError
import miniapp_archive as upload
import test_miniapp_http as fixture


def archive_form(data=b'{"synthetic":true}', *, recipients=None, request_id='a' * 32,
                 mime='application/json'):
    recipients = ['opaque-dialog'] if recipients is None else recipients
    boundary = '----SyntheticArchiveBoundary'
    result = []
    for name, value in (('file', data), ('recipients', json.dumps(recipients).encode()),
                        ('idempotency_key', request_id.encode())):
        header = f'Content-Disposition: form-data; name="{name}"'
        if name == 'file':
            header += '; filename="../../not-a-server-path.json"\r\nContent-Type: ' + mime
        result.append(b'--' + boundary.encode() + b'\r\n' + header.encode() + b'\r\n\r\n' + value + b'\r\n')
    return b''.join(result) + b'--' + boundary.encode() + b'--\r\n', 'multipart/form-data; boundary=' + boundary


class ArchiveUploadTests(unittest.TestCase):
    def test_payload_bytes_preserved_filename_never_used(self):
        raw, mime = archive_form(b'{"text":"<script> & utf8"}')
        self.assertEqual(upload.parse_upload(raw, mime),
                         (b'{"text":"<script> & utf8"}', ['opaque-dialog'], 'a' * 32))

    def test_missing_extra_duplicate_part_headers_encoded_files_rejected(self):
        raw, mime = archive_form()
        for bad in (raw.replace(b'name="recipients"', b'name="file"'),
                    raw.replace(b'name="recipients"', b'name="unknown"'),
                    raw.replace(b'name="file"', b'name="file"; name="recipients"'),
                    raw.replace(b'Content-Type: application/json', b'Content-Transfer-Encoding: base64\r\nContent-Type: application/json'),
                    b'preamble' + raw, raw[:-12]):
            with self.assertRaises(MiniAppError):
                upload.parse_upload(bad, mime)

    def test_recipient_ids_and_request_id_are_not_arbitrary_objects_or_paths(self):
        for recipients in ([], ['../path'], ['a', 'a'], [True], {'id': 'a'}, ['a'] * 201):
            with self.assertRaises(MiniAppError):
                upload.parse_upload(*archive_form(recipients=recipients))
        for key in ('', 'short', '../' + 'a' * 30, 'A' * 81):
            with self.assertRaises(MiniAppError):
                upload.parse_upload(*archive_form(request_id=key))

    def test_size_and_type_failure_are_fixed_and_leave_no_disk_files(self):
        with patch.object(upload, 'MAX_IMPORT_BYTES', 100):
            with self.assertRaisesRegex(MiniAppError, 'archive_size_limit'):
                upload.parse_upload(*archive_form(b'x' * 101))
        with self.assertRaises(MiniAppError):
            upload.parse_upload(*archive_form(mime='text/html'))


class ArchiveHttpTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.MiniAppHttpTests.asyncSetUp
    guard = fixture.MiniAppHttpTests.guard
    request = fixture.MiniAppHttpTests.request
    login = fixture.MiniAppHttpTests.login
    authorized = fixture.MiniAppHttpTests.authorized
    screen = fixture.MiniAppHttpTests.screen
    action = fixture.MiniAppHttpTests.action
    action_body = fixture.MiniAppHttpTests.action_body

    def importer(self, side_effect=None):
        self.service.import_archive = AsyncMock(return_value={'imported': 1}, side_effect=side_effect)
        return self.service.import_archive

    async def send_archive(self, data=b'{"synthetic":true}', *, headers=None):
        raw, mime = archive_form(data)
        return await self.request('/api/v1/archive/import', method='POST', raw=raw,
            headers={**self.authorized(), 'Content-Type': mime, **(headers or {})})

    async def test_large_authenticated_import_is_only_allowed_on_its_route(self):
        importer = self.importer()
        await self.login()
        data = b'{"synthetic":"' + b'x' * 50000 + b'"}'
        response = await self.send_archive(data)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['data'], {'imported': 1})
        importer.assert_awaited_once()
        self.assertEqual(importer.await_args.args[1:], (data, ['opaque-dialog'], 'a' * 32))
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        response = await self.request('/api/v1/actions', method='POST', body={
            **self.action_body(), 'payload': {'text': 'x' * 20000}}, headers=self.authorized())
        self.assertEqual(response.status, 413)

    async def test_auth_csrf_owner_and_origin_refused_before_reading_buffer(self):
        importer = self.importer()
        await self.login()
        with patch.object(web.Request, 'read', side_effect=AssertionError('Unauthenticated body read')):
            for headers, status in (({'Cookie': ''}, 401), ({'X-CSRF-Token': ''}, 403),
                                    ({'Origin': 'https://evil.example'}, 403), ({'Host': 'evil.example'}, 403)):
                response = await self.send_archive(headers=headers)
                self.assertEqual(response.status, status)
            self.owner = 202
            self.assertEqual((await self.send_archive()).status, 401)
        importer.assert_not_awaited()

    async def test_encoding_oversized_and_duplicate_parts_never_reach_importer(self):
        importer = self.importer()
        await self.login()
        self.assertEqual((await self.send_archive(headers={'Content-Encoding': 'gzip'})).status, 400)
        with patch.object(upload, 'MAX_MULTIPART', 100):
            self.assertEqual((await self.send_archive()).status, 413)
        raw, mime = archive_form()
        response = await self.request('/api/v1/archive/import', method='POST',
            raw=raw.replace(b'name="recipients"', b'name="file"'),
            headers={**self.authorized(), 'Content-Type': mime})
        self.assertEqual(response.status, 422)
        importer.assert_not_awaited()

    async def test_one_import_slot_keeps_actions_reachable_and_releases_on_error(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(*args):
            entered.set()
            await release.wait()
            raise MiniAppError('archive_invalid', 422)
        importer = self.importer(blocked)
        await self.login()
        first = asyncio.create_task(self.send_archive())
        await asyncio.wait_for(entered.wait(), 5)
        try:
            self.assertEqual((await self.send_archive()).status, 409)
            action = await self.request('/api/v1/actions', method='POST', body=self.action_body('during-import'),
                                        headers=self.authorized())
            self.assertEqual(action.status, 200)
        finally:
            release.set()
            self.assertEqual((await first).status, 422)
        importer.side_effect = None
        self.assertEqual((await self.send_archive()).status, 200)

    async def test_owner_change_during_import_withholds_result(self):
        async def changed(*args):
            self.owner = 202
            return {'private': 'must-not-leak'}
        self.importer(changed)
        await self.login()
        response = await self.send_archive()
        self.assertEqual(response.status, 401)
        self.assertNotIn('must-not-leak', await response.text())
