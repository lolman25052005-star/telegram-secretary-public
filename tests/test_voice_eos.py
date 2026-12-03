"""Synthetic Telegram-shaped Ogg regression; no network, real files or secrets."""
from dataclasses import replace
import struct
import unittest
from unittest.mock import AsyncMock, Mock

from audio_validation import VoiceRejected, inspect_ogg_opus, normalize_telegram_ogg_opus, ogg_crc
from voice_pipeline import VoiceDescriptor, VoicePolicy, VoiceService


MAX_BYTES = 8 * 1024 * 1024


def page(packets, sequence, *, flags=0, granule=0, serial=5, unfinished=False):
    laces = bytearray()
    for packet in packets:
        laces.extend([255] * (len(packet) // 255))
        if not unfinished:
            laces.append(len(packet) % 255)
    assert len(laces) <= 255
    data = bytearray(b'OggS\0' + bytes([flags]) + struct.pack('<QIII',granule,serial,sequence,0)
                     + bytes([len(laces)]) + laces + b''.join(packets))
    data[22:26] = struct.pack('<I',ogg_crc(data))
    return bytes(data)


def telegram_pages(*, eos=False, final_granule=250560, pre_skip=312):
    head = b'OpusHead' + bytes([1,1]) + struct.pack('<HIhB',pre_skip,48000,0,0)
    tags = b'OpusTags' + struct.pack('<II',0,0)
    pages = [page([head],0,flags=2),page([tags],1)]
    samples = 0
    for index, count in enumerate((50,50,50,50,50,11),2):
        samples += count * 960
        pages.append(page([b'\xf8\xff\xfe'] * count,index,
            flags=4 if eos and index==7 else 0,granule=final_granule if index==7 else samples))
    return pages


def normalize(data, *, max_seconds=180, max_bytes=MAX_BYTES):
    return normalize_telegram_ogg_opus(data,max_bytes=max_bytes,max_seconds=max_seconds)


class TelegramEosTests(unittest.TestCase):
    def test_exact_eight_page_261_packet_shape_repaired_in_memory(self):
        pages = telegram_pages()
        original = b''.join(pages)
        untouched = original[:]
        with self.assertRaisesRegex(VoiceRejected,'incomplete_ogg_stream'):
            inspect_ogg_opus(original,max_bytes=MAX_BYTES,max_seconds=180)
        fixed, info = normalize(original)
        self.assertEqual(original,untouched)
        self.assertEqual(len(fixed),len(original))
        final_offset = sum(map(len,pages[:-1]))
        self.assertEqual(fixed[:final_offset],original[:final_offset])
        changed = {i for i,(a,b) in enumerate(zip(original,fixed)) if a!=b}
        self.assertTrue(changed <= {final_offset+5,*range(final_offset+22,final_offset+26)})
        self.assertIn(final_offset+5,changed)
        self.assertEqual(fixed[final_offset+5],4)
        self.assertEqual(info.encoded_seconds,261*960/48000)
        self.assertEqual(info.duration_seconds,(250560-312)/48000)
        self.assertEqual(info,inspect_ogg_opus(fixed,max_bytes=MAX_BYTES,max_seconds=180))

    def test_existing_eos_and_second_normalization_are_byte_identical(self):
        original = b''.join(telegram_pages(eos=True))
        fixed, info = normalize(original)
        self.assertIs(fixed,original)
        twice, again = normalize(fixed)
        self.assertIs(twice,fixed)
        self.assertEqual(again,info)

    def test_known_final_granule_valid_boundaries_and_preskip(self):
        for granule in (240001,250560):
            with self.subTest(granule=granule):
                fixed, info = normalize(b''.join(telegram_pages(final_granule=granule)))
                self.assertEqual(info.duration_seconds,(granule-312)/48000)
        for granule in (0,312,240000-1,250561,0xffffffffffffffff):
            with self.subTest(granule=granule), self.assertRaises(VoiceRejected):
                normalize(b''.join(telegram_pages(final_granule=granule)))

    def test_crc_partial_page_partial_packet_and_chained_stream_fail(self):
        pages = telegram_pages()
        valid = b''.join(pages)
        corrupted = bytearray(valid)
        corrupted[-1] ^= 1
        partial_packet = b''.join(pages[:-1])+page([b'x'*255],7,granule=0xffffffffffffffff,unfinished=True)
        cases = (bytes(corrupted),valid[:-1],valid+b'OggS',partial_packet,
                 valid+b''.join(telegram_pages()),b''.join(telegram_pages(eos=True))+pages[0])
        for i,data in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(VoiceRejected):
                normalize(data)

    def test_headers_tags_sequence_flags_and_continuation_still_fail(self):
        pages = telegram_pages()
        head = b'OpusHead' + bytes([1,1]) + struct.pack('<HIhB',312,48000,0,0)
        cases = [page([head[:8]+b'\2'+head[9:]],0,flags=2)+b''.join(pages[1:]),
                 pages[0]+page([b'OpusTags'+struct.pack('<II',0xffffffff,0)],1)+b''.join(pages[2:]),
                 b''.join(pages[:-1])+page([b'\xf8\xff\xfe']*11,10,granule=250560),
                 b''.join(pages[:-1])+page([b'\xf8\xff\xfe']*11,7,flags=8,granule=250560),
                 b''.join(pages[:-1])+page([b'\xf8\xff\xfe']*11,7,flags=1,granule=250560),
                 b''.join(pages[:2])]
        for i,data in enumerate(cases):
            with self.subTest(case=i), self.assertRaises(VoiceRejected):
                normalize(data)

    def test_size_and_encoded_duration_caps_unchanged(self):
        data = b''.join(telegram_pages())
        with self.assertRaisesRegex(VoiceRejected,'voice_size_limit'):
            normalize(data,max_bytes=len(data)-1)
        with self.assertRaisesRegex(VoiceRejected,'voice_duration_limit'):
            normalize(data,max_seconds=5)
        with self.assertRaisesRegex(VoiceRejected,'voice_size_limit'):
            normalize(bytearray(data))
        with self.assertRaisesRegex(VoiceRejected,'voice_size_limit'):
            normalize(b'')


class TelegramEosPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = b''.join(telegram_pages())
        self.voice = VoiceDescriptor('synthetic-connection',202,1,'synthetic-file',
                                     'synthetic-unique',len(self.data),6,'audio/ogg')
        self.download = AsyncMock(return_value=self.data)
        self.transcribe = AsyncMock(return_value='Synthetic spoken text')
        self.reserve = Mock(return_value=True)
        self.service = VoiceService(download=self.download,transcribe=self.transcribe,
            reserve_usage=self.reserve,policy=VoicePolicy(enabled=True))

    async def test_normalized_copy_reaches_single_asr_and_same_cost_reservation(self):
        result = await self.service.process(self.voice,guard=lambda phase:True)
        self.assertEqual(result.text,'Synthetic spoken text')
        self.download.assert_awaited_once_with(self.voice,MAX_BYTES)
        self.reserve.assert_called_once_with(self.voice,250560/48000)
        self.transcribe.assert_awaited_once()
        received, info = self.transcribe.await_args.args
        self.assertNotEqual(received,self.data)
        self.assertEqual(received,normalize(self.data)[0])
        self.assertEqual(inspect_ogg_opus(received,max_bytes=MAX_BYTES,max_seconds=180),info)
        self.assertEqual(self.download.return_value,self.data)

    async def test_corrupted_input_never_reserves_or_calls_asr(self):
        self.download.return_value = self.data[:-1]+bytes([self.data[-1]^1])
        with self.assertRaisesRegex(VoiceRejected,'invalid_ogg_checksum'):
            await self.service.process(self.voice,guard=lambda phase:True)
        self.reserve.assert_not_called()
        self.transcribe.assert_not_awaited()

    async def test_normalization_does_not_bypass_owner_guard_or_authorization(self):
        for guard, authorize in ((lambda phase:phase!='before_transcription',None),
                                 (lambda phase:True,AsyncMock(return_value=False))):
            with self.subTest(authorize=authorize is not None), self.assertRaisesRegex(VoiceRejected,'voice_stale_or_forbidden'):
                await self.service.process(self.voice,guard=guard,authorize=authorize)
        self.reserve.assert_not_called()
        self.transcribe.assert_not_awaited()

    async def test_asr_failure_keeps_single_reservation_and_does_not_retry(self):
        self.transcribe.side_effect = RuntimeError('synthetic-private-provider-error')
        with self.assertRaisesRegex(VoiceRejected,'^transcription_failed$'):
            await self.service.process(self.voice,guard=lambda phase:True)
        self.reserve.assert_called_once_with(self.voice,250560/48000)
        self.transcribe.assert_awaited_once()


if __name__=='__main__':
    unittest.main()
