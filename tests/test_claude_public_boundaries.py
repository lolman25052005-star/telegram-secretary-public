"""Prepared before remaining production patches; all fixtures are synthetic."""
from contextlib import closing
from dataclasses import replace
import time
import sys
import json
from contextlib import closing
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import abuse_limits as limits
import test_abuse_limits as abuse_fixture
import test_public_file_source as public_fixture
from public_file_source import PublicFileSource, PublicFileError, _public_ip
from public_file_runtime import requested_public_url
import test_video_frames as video_fixture
import test_public_file_runtime as runtime_fixture
from video_frames import extract_video_frames, VideoFramesRejected


class ParentPublicTests(unittest.IsolatedAsyncioTestCase):
    install = public_fixture.PublicFileTests.install

    async def test_C8_html_bytes_cannot_claim_pdf_authority(self):
        self.install([public_fixture.Response(headers={'Content-Type':'application/pdf'},
            chunks=(b'<!DOCTYPE html><html><body>Not a PDF</body></html>',))])
        with self.assertRaises(PublicFileError):
            await PublicFileSource().fetch('https://example.com/policy.pdf')

    async def test_C8_mime_and_extension_must_agree_with_signature(self):
        for mime, name, data in [('text/html','report.pdf',b'%PDF-1.7'),
                ('image/png','report.pdf',b'%PDF-1.7'),
                ('application/pdf','report.pdf',b'not a document'),
                ('application/pdf','photo.png',b'%PDF-1.7')]:
            with self.subTest(mime=mime,name=name):
                self.install([public_fixture.Response(headers={'Content-Type':mime},chunks=(data,))])
                with self.assertRaises(PublicFileError):
                    await PublicFileSource().fetch('https://example.com/'+name)

    def test_H9_site_local_IPV6_never_reaches_network(self):
        for address in ('fec0::1','feff::1234'):
            with self.subTest(address=address), self.assertRaises(PublicFileError):
                _public_ip(address)

    def test_N7_malformed_padded_request_has_linear_bounded_cost(self):
        text='Пришли мне https://example.com/a.pdf'+(' '*11000)+'x'
        start=time.perf_counter()
        self.assertIsNone(requested_public_url(text))
        self.assertLess(time.perf_counter()-start,.005)


class PublicFailureTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=runtime_fixture.PublicFileRuntimeTests.asyncSetUp
    pending=runtime_fixture.PublicFileRuntimeTests.pending
    reply=runtime_fixture.PublicFileRuntimeTests.reply
    statuses=runtime_fixture.PublicFileRuntimeTests.statuses

    async def test_N16_oversize_finishes_claim_and_gives_one_clear_peer_notice(self):
        self.bot.send_message=AsyncMock()
        self.runtime._public_file_source.fetch.side_effect=PublicFileError('public_file_too_large')
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(),['failed'])
        self.bot.send_document.assert_not_awaited()
        self.bot.send_message.assert_awaited_once()
        self.assertIn('8 МБ',self.bot.send_message.await_args.kwargs['text'])
        self.pending(); await self.reply()
        self.bot.send_message.assert_awaited_once()
        self.runtime._public_file_source.fetch.assert_awaited_once()

    async def test_C8_N8_caption_has_name_source_currentness_and_one_optional_signature(self):
        await self.reply()
        caption=self.bot.send_document.await_args.kwargs['caption']
        for value in ('report.pdf','Источник:','https://example.com/report.pdf','Актуальность:'):
            self.assertIn(value,caption)
        self.assertEqual(caption.count('AI помощник'),1)
        self.runtime.personal.signature_enabled=False
        self.pending(2); await self.reply()
        self.assertNotIn('AI помощник',self.bot.send_document.await_args.kwargs['caption'])

