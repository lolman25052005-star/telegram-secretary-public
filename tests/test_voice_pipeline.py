"""Synthetic offline checks: no SDK/client initialization or real voice recordings."""
import asyncio
from dataclasses import replace
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from audio_validation import VoiceRejected, inspect_ogg_opus, ogg_crc, packet_samples
from voice_pipeline import (OpenAITranscription, TRANSCRIBE_MODEL, VoiceDescriptor, VoicePolicy,
                            VoiceService)


def page(packet, *, sequence, flags=0, granule=0, serial=5):
    laces = bytes([255] * (len(packet) // 255) + [len(packet) % 255])
    header = b"OggS\0" + bytes([flags]) + struct.pack("<QIII", granule, serial, sequence, 0) + bytes([len(laces)])
    value = bytearray(header + laces + packet)
    value[22:26] = struct.pack("<I", ogg_crc(value))
    return bytes(value)


def voice_bytes(packets=10, *, pre_skip=0, final_granule=None, tags=None):
    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", pre_skip, 48000, 0, 0)
    tags = b"OpusTags" + struct.pack("<II", 0, 0) if tags is None else tags
    result = page(head, sequence=0, flags=2) + page(tags, sequence=1)
    for index in range(packets):
        last = index == packets - 1
        granule = (index + 1) * 960
        if last and final_granule is not None:
            granule = final_granule
        result += page(b"\xf8\xff\xfe", sequence=index + 2, flags=4 if last else 0, granule=granule)
    return result


class OggValidationTests(unittest.TestCase):
    def inspect(self, data, seconds=180):
        return inspect_ogg_opus(data, max_bytes=8 * 1024 * 1024, max_seconds=seconds)

    def test_valid_synthetic_silence_and_preskip(self):
        info = self.inspect(voice_bytes(pre_skip=312))
        self.assertAlmostEqual(info.duration_seconds, (9600 - 312) / 48000)
        self.assertEqual((info.filename, info.content_type), ("voice.ogg", "audio/ogg"))

    def test_fake_declared_granule_does_not_hide_long_audio(self):
        with self.assertRaisesRegex(VoiceRejected, "voice_duration_limit"):
            self.inspect(voice_bytes(80, final_granule=100), seconds=1)

    def test_wrong_container_checksum_and_truncation(self):
        raw = voice_bytes()
        for bad in (b"ID3notogg", raw[:-1], raw[:40] + b"x" + raw[41:]):
            with self.subTest(kind=len(bad)), self.assertRaises(VoiceRejected):
                self.inspect(bad)

    def test_multiple_streams_rejected(self):
        with self.assertRaises(VoiceRejected):
            self.inspect(voice_bytes() + voice_bytes())

    def test_missing_page_rejected(self):
        raw = voice_bytes()
        # Sequence mismatch with correct CRC, rather than incidental byte corruption.
        split = len(page(b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", 0, 48000, 0, 0), sequence=0, flags=2))
        bad_tags = page(b"OpusTags" + struct.pack("<II", 0, 0), sequence=7)
        with self.assertRaisesRegex(VoiceRejected, "missing_ogg_page"):
            self.inspect(raw[:split] + bad_tags)

    def test_packet_duration_modes_and_limit(self):
        self.assertEqual(packet_samples(bytes([16 << 3])), 120)
        self.assertEqual(packet_samples(bytes([12 << 3])), 480)
        self.assertEqual(packet_samples(bytes([3 << 3])), 2880)
        self.assertEqual(packet_samples(bytes([(16 << 3) | 3, 48])), 5760)
        for bad in (b"", bytes([(16 << 3) | 3, 0]), bytes([(19 << 3) | 3, 48])):
            with self.assertRaises(VoiceRejected):
                packet_samples(bad)


    def test_opus_tags_lengths_and_count_are_bounded_by_packet(self):
        invalid = [b"OpusTags" + struct.pack("<II", 0xFFFFFFFF, 0),
                   b"OpusTags" + struct.pack("<II", 0, 0xFFFFFFFF),
                   b"OpusTags" + struct.pack("<III", 0, 1, 0xFFFFFFFF)]
        for tags in invalid:
            with self.subTest(tags=tags), self.assertRaisesRegex(VoiceRejected, "invalid_opus_tags"):
                self.inspect(voice_bytes(tags=tags))

    def test_opus_tags_vendor_comments_and_padding_are_accepted(self):
        tags = (b"OpusTags" + struct.pack("<I", 4) + b"test" + struct.pack("<II", 1, 3)
                + b"a=b" + b"\0" * 4)
        self.assertAlmostEqual(self.inspect(voice_bytes(tags=tags)).duration_seconds, .2)


class VoicePipelineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.data = voice_bytes()
        self.voice = VoiceDescriptor("trusted-connection", 202, 1, "synthetic-file-id",
                                     "synthetic-unique-id", len(self.data), 1, "audio/ogg")
        self.download = AsyncMock(return_value=self.data)
        self.transcribe = AsyncMock(return_value=" Синтетический текст. ")
        self.reserve = Mock(return_value=True)
        self.policy = VoicePolicy(enabled=True)
        self.service = VoiceService(download=self.download, transcribe=self.transcribe,
                                    reserve_usage=self.reserve, policy=self.policy)

    async def test_valid_voice_returns_original_identity_and_text(self):
        result = await self.service.process(self.voice, guard=lambda phase: True)
        self.assertEqual(result.text, "Синтетический текст.")
        self.assertEqual((result.chat_id, result.message_id), (202, 1))
        self.reserve.assert_called_once()
        self.transcribe.assert_awaited_once()

    async def test_disabled_and_metadata_limits_prevent_download(self):
        for item in (replace(self.voice, declared_bytes=0), replace(self.voice, declared_seconds=181),
                     replace(self.voice, mime_type="audio/mpeg"), replace(self.voice, declared_seconds=float("nan"))):
            with self.assertRaises(VoiceRejected):
                await self.service.process(item, guard=lambda phase: True)
        disabled = VoiceService(download=self.download, transcribe=self.transcribe, reserve_usage=self.reserve)
        with self.assertRaisesRegex(VoiceRejected, "voice_disabled"):
            await disabled.process(self.voice, guard=lambda phase: True)
        self.download.assert_not_awaited()

    async def test_owner_activity_after_download_prevents_billable_call(self):
        with self.assertRaisesRegex(VoiceRejected, "stale_or_forbidden"):
            await self.service.process(self.voice, guard=lambda phase: phase != "before_transcription")
        self.transcribe.assert_not_awaited()
        self.reserve.assert_not_called()

    async def test_owner_activity_during_transcription_discards_result(self):
        started, release = asyncio.Event(), asyncio.Event()
        allowed = True
        async def delayed(*args):
            started.set()
            await release.wait()
            return "result must not enter reply pipeline"
        self.transcribe.side_effect = delayed
        task = asyncio.create_task(self.service.process(self.voice, guard=lambda phase: allowed))
        await started.wait()
        allowed = False
        release.set()
        with self.assertRaisesRegex(VoiceRejected, "stale_or_forbidden"):
            await task
        self.transcribe.assert_awaited_once()

    async def test_usage_denial_prevents_transcription(self):
        self.reserve.return_value = False
        with self.assertRaisesRegex(VoiceRejected, "voice_usage_denied"):
            await self.service.process(self.voice, guard=lambda phase: True)
        self.transcribe.assert_not_awaited()

    async def test_invalid_audio_rejected_before_transcription(self):
        self.download.return_value = b"x" * len(self.data)
        with self.assertRaises(VoiceRejected):
            await self.service.process(self.voice, guard=lambda phase: True)
        self.transcribe.assert_not_awaited()

    async def test_transcription_failure_not_retried_and_error_redacted(self):
        self.transcribe.side_effect = RuntimeError("synthetic-private-value")
        with self.assertRaises(VoiceRejected) as result:
            await self.service.process(self.voice, guard=lambda phase: True)
        self.assertNotIn("private", str(result.exception))
        self.transcribe.assert_awaited_once()

    async def test_empty_and_oversized_transcript_rejected(self):
        for value in (" ", "x" * 12001, None):
            self.transcribe.return_value = value
            with self.assertRaisesRegex(VoiceRejected, "invalid_or_oversized"):
                await self.service.process(self.voice, guard=lambda phase: True)

    async def test_semaphore_keeps_second_download_queued_and_rechecks_guard(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            started.set()
            await release.wait()
            return "Synthetic transcript"
        self.transcribe.side_effect = delayed
        first = asyncio.create_task(self.service.process(self.voice, guard=lambda phase: True))
        await started.wait()
        second = asyncio.create_task(self.service.process(replace(self.voice, message_id=2),
                                   guard=lambda phase: phase != "before_download"))
        await asyncio.sleep(0)
        self.assertEqual(self.download.await_count, 1)
        release.set()
        await first
        with self.assertRaises(VoiceRejected):
            await second
        self.assertEqual(self.download.await_count, 1)


    async def test_openai_adapter_uses_named_ogg_json_and_no_retry(self):
        endpoint = AsyncMock(return_value=SimpleNamespace(text="Synthetic"))
        configured = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=endpoint)))
        client = SimpleNamespace(with_options=Mock(return_value=configured))
        adapter = OpenAITranscription(client)
        info = inspect_ogg_opus(self.data, max_bytes=self.policy.max_bytes, max_seconds=180)
        self.assertEqual(await adapter(self.data, info), "Synthetic")
        client.with_options.assert_called_once_with(timeout=30, max_retries=0)
        kwargs = endpoint.await_args.kwargs
        self.assertEqual(kwargs["model"], TRANSCRIBE_MODEL)
        self.assertEqual(kwargs["file"], ("voice.ogg", self.data, "audio/ogg"))
        self.assertEqual(kwargs["response_format"], "json")



    async def test_transcription_timeout_is_single_attempt_with_reservation_kept(self):
        async def stuck(*args):
            await asyncio.Event().wait()
        self.transcribe.side_effect = stuck
        service = VoiceService(download=self.download, transcribe=self.transcribe,
                               reserve_usage=self.reserve,
                               policy=replace(self.policy, transcribe_timeout_seconds=0.01))
        with self.assertRaisesRegex(VoiceRejected, "transcription_failed"):
            await service.process(self.voice, guard=lambda phase: True)
        self.reserve.assert_called_once()
        self.transcribe.assert_awaited_once()


    async def test_invalid_opus_tags_rejected_before_reservation_or_transcription(self):
        data = voice_bytes(tags=b"OpusTags" + struct.pack("<II", 0xFFFFFFFF, 0))
        self.download.return_value = data
        voice = replace(self.voice, declared_bytes=len(data))
        with self.assertRaisesRegex(VoiceRejected, "invalid_opus_tags"):
            await self.service.process(voice, guard=lambda phase: True)
        self.reserve.assert_not_called()
        self.transcribe.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
