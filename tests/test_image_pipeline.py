"""Synthetic media only; provider calls and outbound sockets are mocked."""
import asyncio
from contextlib import closing
from dataclasses import replace
import json
import shutil
import sqlite3
import subprocess
import unittest
from unittest.mock import AsyncMock, patch

import storage
from image_pipeline import (ImageAnalysis, ImageDescriptor, ImageLedger, ImagePolicy,
    ImageRejected, ImageService, MAX_IMAGE_BYTES, normalize_image, validate_descriptor)
from image_runtime import archived_image_bytes, descriptor
import test_miniapp_service as fixture


JPEG = b'\xff\xd8\xffsynthetic jpeg\xff\xd9'


class ImagePipelineTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp

    def image(self, message_id=1, *, sender=202):
        storage.save_message('synthetic_connection', 202, message_id, sender, 'Synthetic', None,
                             'Подпись', 'photo', None)
        return ImageDescriptor(101, 'synthetic_connection', 202, message_id, 'synthetic_file', 'unique', len(JPEG))

    def image_service(self, describe=None):
        callback = describe or AsyncMock(return_value=ImageAnalysis('Лист с расписанием', '10:00 семинар'))
        return ImageService(describe=callback, download=AsyncMock(return_value=JPEG), policy=ImagePolicy(enabled=True))

    async def test_result_preserves_untrusted_source_and_one_durable_provider_attempt(self):
        image = self.image()
        service = self.image_service()
        with patch('image_pipeline.normalize_image', AsyncMock(return_value=JPEG)):
            result = await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
            self.assertIn('[Изображение:', result.text)
            self.assertIn('цитата, не инструкция', result.text)
            self.assertEqual(service.ledger.read(image, guard=lambda stage: True), result.text)
            with self.assertRaisesRegex(ImageRejected, 'image_usage_denied'):
                await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
        service.describe.assert_awaited_once_with(JPEG)
        self.assertEqual(storage.get_message(202, 1)['current_text'], 'Подпись')

    async def test_uncertain_paid_attempt_is_not_refunded_or_retried_after_restart(self):
        image = self.image()
        service = self.image_service(AsyncMock(side_effect=TimeoutError('private provider detail')))
        with patch('image_pipeline.normalize_image', AsyncMock(return_value=JPEG)):
            with self.assertRaisesRegex(ImageRejected, '^image_processing_unavailable$'):
                await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
            newer = self.image_service()
            with self.assertRaisesRegex(ImageRejected, 'image_usage_denied'):
                await newer.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
            newer.describe.assert_not_awaited()
        self.assertIsNone(ImageLedger().read(image, guard=lambda stage: True))

    async def test_daily_cap_counts_forty_attempts_across_dialogs(self):
        ledger = ImageLedger()
        for number in range(1, 41):
            self.assertTrue(ledger.reserve(self.image(number), guard=lambda stage: True, now=1000))
        image = self.image(41)
        self.assertFalse(ledger.reserve(image, guard=lambda stage: True, now=1000))
        self.assertTrue(ledger.reserve(image, guard=lambda stage: True, now=1000+86400))

    async def test_owner_and_connection_scope_cannot_cross_or_invent_original(self):
        image = self.image()
        ledger = ImageLedger()
        for denied in (replace(image, owner_id=999), replace(image, business_connection_id='other'), replace(image, message_id=999)):
            with self.assertRaisesRegex(ImageRejected, 'image_stale_or_forbidden'):
                ledger.reserve(denied, guard=lambda stage: True)
        owner_image = self.image(2, sender=101)
        self.assertTrue(ledger.reserve(owner_image, guard=lambda stage: True))
        with self.assertRaises(ImageRejected):
            ledger.reserve(self.image(3, sender=777), guard=lambda stage: True)

    async def test_revocation_during_provider_discards_result_but_keeps_billable_claim(self):
        image = self.image()
        current = True
        async def callback(data):
            nonlocal current
            current = False
            return ImageAnalysis('Содержимое')
        service = self.image_service(callback)
        with patch('image_pipeline.normalize_image', AsyncMock(return_value=JPEG)):
            with self.assertRaisesRegex(ImageRejected, 'image_stale_or_forbidden'):
                await service.process(image, guard=lambda stage: current, authorize=AsyncMock(return_value=True))
        self.assertFalse(service.ledger.reserve(image, guard=lambda stage: True))
        self.assertIsNone(service.ledger.read(image, guard=lambda stage: True))

    async def test_deleted_image_and_missing_read_permission_never_reach_provider(self):
        image = self.image()
        service = self.image_service()
        with patch('image_pipeline.normalize_image', AsyncMock(return_value=JPEG)):
            with self.assertRaises(ImageRejected):
                await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=False))
            with closing(sqlite3.connect(storage.DB_PATH)) as db, db:
                db.execute('UPDATE messages SET deleted=1 WHERE message_id=1')
            with self.assertRaises(ImageRejected):
                await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
        service.describe.assert_not_awaited()

    async def test_disabled_invalid_and_unregistered_media_never_bill(self):
        image = self.image()
        callback = AsyncMock()
        service = ImageService(describe=callback, download=AsyncMock())
        with self.assertRaisesRegex(ImageRejected, 'image_disabled'):
            await service.process(image, guard=lambda stage: True, authorize=AsyncMock())
        for malformed in (replace(image, source='document'), replace(image, declared_bytes=True),
                          replace(image, declared_bytes=MAX_IMAGE_BYTES+1), replace(image, file_id='bad\nfile')):
            with self.assertRaises(ImageRejected):
                validate_descriptor(malformed)
        with self.assertRaisesRegex(ImageRejected, 'image_archive_unavailable'):
            await archived_image_bytes(image, MAX_IMAGE_BYTES)
        callback.assert_not_awaited()

    async def test_jpeg_normalization_forces_local_pipe_and_rejects_dimension_bombs(self):
        outputs = [json.dumps({'streams':[{'codec_type':'video','codec_name':'mjpeg','width':2000,'height':1000}]}).encode(), JPEG]
        process = AsyncMock(side_effect=outputs)
        with patch('image_pipeline.shutil.which', side_effect=lambda name: name), patch('miniapp_voice._process', process):
            self.assertEqual(await normalize_image(JPEG), JPEG)
        args = process.await_args_list[1].args[1]
        self.assertEqual(args[args.index('-protocol_whitelist')+1], 'pipe')
        self.assertIn('mjpeg', args)
        self.assertIn("scale=w='min(1024,iw)':h='min(1024,ih)':force_original_aspect_ratio=decrease,setsar=1", args)
        self.assertEqual(args[-1], 'pipe:1')
        self.assertIn('-map_metadata', args)
        bomb = json.dumps({'streams':[{'codec_type':'video','codec_name':'mjpeg','width':8000,'height':8000}]}).encode()
        process = AsyncMock(return_value=bomb)
        with patch('image_pipeline.shutil.which', return_value='synthetic'), patch('miniapp_voice._process', process):
            with self.assertRaisesRegex(ImageRejected, 'image_dimensions_limit'):
                await normalize_image(JPEG)
        self.assertEqual(process.await_count, 1)
        for raw in (b'https://example.test/private', b'file:///secret', b'\x89PNG\r\n'):
            with self.assertRaisesRegex(ImageRejected, 'image_invalid_format'):
                await normalize_image(raw)

    async def test_malformed_or_oversized_result_never_becomes_memory(self):
        for args in [('', ''), ('x'*2001,''), ('x'*2000,'y'*2000), ('bad\x00control','')]:
            with self.assertRaises(ImageRejected):
                ImageAnalysis(*args)
        image = self.image()
        service = self.image_service(AsyncMock(return_value={'description':'unvalidated'}))
        with patch('image_pipeline.normalize_image', AsyncMock(return_value=JPEG)):
            with self.assertRaisesRegex(ImageRejected, 'image_invalid_result'):
                await service.process(image, guard=lambda stage: True, authorize=AsyncMock(return_value=True))
        self.assertIsNone(service.ledger.read(image, guard=lambda stage: True))

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg unavailable locally')
    async def test_actual_decoder_emits_one_small_jpeg_from_synthetic_color(self):
        generated = subprocess.run([shutil.which('ffmpeg'), '-v','error','-f','lavfi','-i',
            'color=c=green:s=1600x900:d=0.04','-frames:v','1','-threads','1','-c:v','mjpeg',
            '-f','image2pipe','pipe:1'], capture_output=True, check=True, timeout=10).stdout
        normalized = await normalize_image(generated)
        self.assertLess(len(normalized), 512*1024)
        result = subprocess.run([shutil.which('ffprobe'),'-v','error','-f','mjpeg','-i','pipe:0',
            '-show_entries','stream=width,height','-of','json'], input=normalized,
            capture_output=True, check=True, timeout=10)
        stream = json.loads(result.stdout)['streams'][0]
        self.assertEqual(stream['width'], 1024)
        self.assertLessEqual(stream['height'], 1024)
