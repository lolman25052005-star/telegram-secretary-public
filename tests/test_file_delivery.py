"""Synthetic exact-byte file/photo routing; no Telegram or provider traffic."""
import asyncio
import shutil
import struct
import subprocess
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch
import zlib

from file_delivery import MAX_BYTES, _jpeg, _png, delivery_kind, send_file


def chunk(kind, data=b''):
    value = kind + data
    return struct.pack('>I', len(data)) + value + struct.pack('>I', zlib.crc32(value))


def png(width=2, height=2, *, extra=b''):
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    # A real 2x2 RGB image by default; dimension-bound cases need no allocation.
    pixels = zlib.compress(b'\0\0\x80\0\0\x80\0' * 2)
    return b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + extra + chunk(b'IDAT', pixels) + chunk(b'IEND')


def jpeg(width=2, height=2):
    # Structural fixture only: actual codec acceptance is tested using real PNG.
    frame = bytes([8]) + struct.pack('>HH', height, width) + b'\x01\x01\x11\x00'
    scan = b'\x01\x01\x00\x00\x3f\x00'
    return (b'\xff\xd8\xff\xc0' + struct.pack('>H', len(frame)+2) + frame
            + b'\xff\xda' + struct.pack('>H', len(scan)+2) + scan
            + b'\x01\xff\x00\x02\xff\xd0\x03\xff\xd9')


class FileDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_static_png_and_jpeg_use_bounded_forced_decoder(self):
        for data, demuxer in ((png(), 'png_pipe'), (jpeg(), 'mjpeg')):
            process = AsyncMock(return_value=b'')
            with self.subTest(demuxer=demuxer), patch('file_delivery.shutil.which', return_value='decoder'), \
                    patch('miniapp_voice._process', process):
                self.assertEqual(await delivery_kind(data), 'photo')
            process.assert_awaited_once()
            executable, args, raw = process.await_args.args
            self.assertEqual(executable, 'decoder'); self.assertEqual(raw, data)
            self.assertEqual(args[args.index('-protocol_whitelist')+1], 'pipe')
            self.assertEqual(args[args.index('-f')+1], demuxer)
            self.assertEqual(args[args.index('-frames:v')+1], '1')
            self.assertIn('-xerror', args)
            self.assertEqual(args[-3:], ['-f', 'null', 'pipe:1'])
            self.assertEqual(process.await_args.kwargs, {'maximum': 1024})

    async def test_extension_mime_and_filename_cannot_turn_document_bytes_into_photo(self):
        with patch('miniapp_voice._process', AsyncMock()) as process:
            for data in (b'%PDF-synthetic', b'<svg>synthetic</svg>', b'GIF89a', b'RIFFWEBP', b'not a photo'):
                self.assertEqual(await delivery_kind(data), 'document')
        process.assert_not_awaited()

    async def test_dimensions_ratio_and_pixel_bombs_are_rejected_before_decoding(self):
        cases = ((0,2), (2,0), (6000,6000), (5000,5000), (100,2100), (9999,1))
        with patch('miniapp_voice._process', AsyncMock()) as process:
            for width, height in cases:
                for build in (png, jpeg):
                    with self.subTest(build=build.__name__, width=width, height=height):
                        self.assertEqual(await delivery_kind(build(width,height)), 'document')
        process.assert_not_awaited()

    def test_valid_dimension_edges_and_complete_structure(self):
        for width, height in ((4000,5000), (100,2000), (2,2)):
            self.assertTrue(_jpeg(jpeg(width,height)))
            self.assertTrue(_png(png(width,height)))
        for data in (jpeg()[:-2], jpeg()+jpeg(), jpeg()+b'payload', b'\xff\xd8\xff\xd9',
                     b'\xff\xd8\xff\xe0\xff\xff\xff\xd9'):
            self.assertFalse(_jpeg(data))
        for data in (png()[:-1], png()+b'payload', png()+png(), png()[:30]+b'x'+png()[31:]):
            self.assertFalse(_png(data))

    async def test_animated_png_and_unknown_critical_chunks_remain_documents(self):
        with patch('miniapp_voice._process', AsyncMock()) as process:
            for extra in (chunk(b'acTL', b'\0'*8), chunk(b'fcTL'), chunk(b'fdAT'), chunk(b'EVIL')):
                self.assertEqual(await delivery_kind(png(extra=extra)), 'document')
        process.assert_not_awaited()

    async def test_missing_or_failing_decoder_preserves_document(self):
        with patch('file_delivery.shutil.which', return_value=None):
            self.assertEqual(await delivery_kind(png()), 'document')
        for error in (ValueError('synthetic malformed pixels'), TimeoutError()):
            with patch('file_delivery.shutil.which', return_value='decoder'), \
                    patch('miniapp_voice._process', AsyncMock(side_effect=error)):
                self.assertEqual(await delivery_kind(png()), 'document')

    async def test_decode_cancellation_is_not_converted_into_document_send(self):
        with patch('file_delivery.shutil.which', return_value='decoder'), \
                patch('miniapp_voice._process', AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await delivery_kind(png())

    async def test_concurrent_validation_uses_one_decoder(self):
        active, peak = 0, 0
        async def process(*args, **kwargs):
            nonlocal active, peak
            active += 1; peak = max(active, peak)
            await asyncio.sleep(0)
            active -= 1
            return b''
        with patch('file_delivery.shutil.which', return_value='decoder'), \
                patch('miniapp_voice._process', side_effect=process):
            self.assertEqual(await asyncio.gather(*(delivery_kind(png()) for _ in range(4))), ['photo']*4)
        self.assertEqual(peak, 1)

    async def test_byte_limit_rejects_before_decoder_or_send(self):
        bot = NS(send_photo=AsyncMock(), send_document=AsyncMock())
        for data in (None, '', bytearray(png()), b'', b'x'*(MAX_BYTES+1)):
            with self.subTest(kind=type(data).__name__), self.assertRaisesRegex(ValueError, 'file_delivery_invalid_bytes'):
                await delivery_kind(data)
            with self.assertRaisesRegex(ValueError, 'file_delivery_invalid_bytes'):
                await send_file(bot,data=data,filename='synthetic',chat_id=202,business_connection_id='test')
        bot.send_photo.assert_not_awaited(); bot.send_document.assert_not_awaited()

    async def test_photo_and_document_send_exact_bytes_caption_and_recipient_once(self):
        bot = NS(send_photo=AsyncMock(return_value='photo result'), send_document=AsyncMock(return_value='file result'))
        data = png()
        self.assertEqual(await send_file(bot, data=data, filename='original.png', chat_id=202,
            business_connection_id='connection', caption='Synthetic caption', kind='photo'), 'photo result')
        bot.send_photo.assert_awaited_once_with(chat_id=202,business_connection_id='connection',photo=data,
            filename='original.png',caption='Synthetic caption',parse_mode=None)
        bot.send_document.assert_not_awaited()
        await send_file(bot,data=b'%PDF-synthetic',filename='official.pdf',chat_id=202,
            business_connection_id='connection',caption=None)
        bot.send_document.assert_awaited_once_with(chat_id=202,business_connection_id='connection',
            document=b'%PDF-synthetic',filename='official.pdf',caption=None,parse_mode=None,
            disable_content_type_detection=True)

    async def test_uncertain_photo_send_never_retries_as_document(self):
        bot = NS(send_photo=AsyncMock(side_effect=TimeoutError()), send_document=AsyncMock())
        with self.assertRaises(TimeoutError):
            await send_file(bot,data=png(),filename='photo.png',chat_id=202,
                business_connection_id='connection',kind='photo')
        bot.send_photo.assert_awaited_once(); bot.send_document.assert_not_awaited()

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg unavailable locally')
    async def test_real_static_png_decodes_without_modifying_original(self):
        data = png()
        original = bytes(data)
        self.assertEqual(await delivery_kind(data), 'photo')
        self.assertEqual(data, original)
        # Valid structure/CRC but corrupt deflate bytes must not become a photo.
        broken = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR',struct.pack('>IIBBBBB',2,2,8,2,0,0,0))
        broken += chunk(b'IDAT',b'invalid compressed pixels') + chunk(b'IEND')
        self.assertEqual(await delivery_kind(broken), 'document')

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg unavailable locally')
    async def test_real_synthetic_jpeg_is_a_photo_without_transformation(self):
        data = subprocess.run([shutil.which('ffmpeg'), '-v', 'error', '-f', 'lavfi',
            '-i', 'color=c=green:s=32x32:d=0.04', '-frames:v', '1', '-threads', '1',
            '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1'], capture_output=True,
            check=True, timeout=10).stdout
        self.assertTrue(_jpeg(data))
        self.assertEqual(await delivery_kind(data), 'photo')


if __name__ == '__main__':
    unittest.main()
