import asyncio
import struct
import sys
import time
import unittest
from unittest.mock import AsyncMock, patch

import mp4_preparation
from video_frames import MAX_CHUNK_OFFSETS, VideoFramesRejected, prepare_mp4, extract_video_frames
from video_note_audio import decode_video_note
from audio_validation import VoiceRejected
from test_video_frames import FTYP, VIDEO, box, late_moov


def many_chunks(counts, *, media_count=1, wide=False, offset_delta=0):
    # Small valid mdat atoms force the last offset to need the last range.
    media = box(b'mdat', b'x') * media_count
    offset = len(FTYP) + len(media) - 1 + offset_delta
    width = '>Q' if wide else '>I'
    kind = b'co64' if wide else b'stco'
    tables = b''.join(box(kind, b'\0' * 4 + struct.pack('>I', count)
                         + struct.pack(width, offset) * count) for count in counts)
    moov = box(b'moov', box(b'trak', box(b'mdia', box(b'minf', box(b'stbl', tables)))))
    return FTYP + media + moov


class ChunkBoundsTests(unittest.TestCase):
    def test_chunk_limit_is_aggregate_across_tables_for_both_widths(self):
        for wide in (False, True):
            for counts in ([MAX_CHUNK_OFFSETS + 1], [60_000, 40_001], [50_000, 50_000, 1]):
                with self.subTest(wide=wide, counts=counts), self.assertRaises(VideoFramesRejected):
                    prepare_mp4(many_chunks(counts, wide=wide))
            raw = many_chunks([50_000, 50_000], wide=wide)
            self.assertEqual(len(prepare_mp4(raw)), len(raw))

    def test_offsets_must_be_inside_payload_not_atom_header_or_end(self):
        for delta in (1, -1, -8):
            with self.subTest(delta=delta), self.assertRaises(VideoFramesRejected):
                prepare_mp4(many_chunks([1], media_count=4, offset_delta=delta))
        self.assertEqual(len(prepare_mp4(many_chunks([1], media_count=4))),
                         len(many_chunks([1], media_count=4)))


class PreparationWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_worker_faststart_relocation_and_fixed_command(self):
        original = asyncio.create_subprocess_exec
        calls = []

        async def create(*args, **kwargs):
            calls.append((args, kwargs))
            return await original(*args, **kwargs)

        with patch('mp4_preparation.asyncio.create_subprocess_exec', create):
            for raw in (VIDEO, late_moov()[0], late_moov(wide=True)[0]):
                self.assertEqual(await mp4_preparation.prepare_mp4_async(raw), prepare_mp4(raw))
        for args, kwargs in calls:
            self.assertEqual(args[0], sys.executable)
            self.assertEqual(args[1], '-I')
            self.assertEqual(args[-1], '--worker')
            self.assertTrue(args[2].endswith('mp4_preparation.py'))
            self.assertEqual(kwargs['limit'], 8192)

    async def test_pathological_many_ranges_completes_while_event_loop_runs(self):
        raw = many_chunks([MAX_CHUNK_OFFSETS], media_count=4_000)
        ticks = []
        finished = asyncio.Event()

        async def heartbeat():
            while not finished.is_set():
                ticks.append(time.monotonic())
                await asyncio.sleep(0.005)

        task = asyncio.create_task(heartbeat())
        try:
            started = time.monotonic()
            result = await mp4_preparation.prepare_mp4_async(raw)
            self.assertLess(time.monotonic() - started, mp4_preparation.PREPARATION_SECONDS)
            self.assertEqual(len(result), len(raw))
            self.assertEqual(result[len(FTYP) + 4:len(FTYP) + 8], b'moov')
            self.assertGreater(len(ticks), 2)
        finally:
            finished.set()
            await task

    async def test_malformed_and_aggregate_excess_never_reach_ffprobe_in_either_path(self):
        for raw in (b'invalid mp4', many_chunks([60_000, 40_001])):
            with patch('miniapp_voice._process', AsyncMock()) as decoder, \
                    patch('shutil.which', return_value='tool'):
                with self.assertRaises(VideoFramesRejected):
                    await extract_video_frames(raw)
                with self.assertRaises(VoiceRejected):
                    await decode_video_note(raw, max_bytes=mp4_preparation.MAX_BYTES, max_seconds=180)
                decoder.assert_not_awaited()

    async def test_input_overflow_rejected_before_spawning(self):
        with patch('mp4_preparation.asyncio.create_subprocess_exec', AsyncMock()) as create:
            for raw in (b'', bytearray(VIDEO), b'x' * (mp4_preparation.MAX_BYTES + 1)):
                with self.assertRaises(VideoFramesRejected):
                    await mp4_preparation.prepare_mp4_async(raw)
            create.assert_not_awaited()

    async def fake_worker(self, script, *, cancel=False, delay_creation=False):
        original = asyncio.create_subprocess_exec
        children = []
        started = asyncio.Event()

        async def create(*args, **kwargs):
            child = await original(sys.executable, '-I', '-c', script, **kwargs)
            children.append(child)
            started.set()
            if delay_creation:
                await asyncio.sleep(0.1)
            return child

        with patch('mp4_preparation.asyncio.create_subprocess_exec', create), \
                patch('mp4_preparation.PREPARATION_SECONDS', 0.25):
            work = asyncio.create_task(mp4_preparation.prepare_mp4_async(VIDEO))
            await asyncio.wait_for(started.wait(), 5)
            if cancel:
                work.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await work
            else:
                with self.assertRaisesRegex(VideoFramesRejected, '^video_preparation_failed$'):
                    await work
        self.assertEqual(len(children), 1)
        self.assertIsNotNone(children[0].returncode, 'worker must be killed and reaped')

    async def test_timeout_kills_and_reaps_stalled_worker(self):
        await self.fake_worker('import sys,time; sys.stdin.buffer.read(); time.sleep(60)')

    async def test_cancellation_kills_and_reaps_worker_even_during_creation(self):
        for delay in (False, True):
            await self.fake_worker('import sys,time; sys.stdin.buffer.read(); time.sleep(60)',
                                   cancel=True, delay_creation=delay)

    async def test_oversized_or_wrong_length_worker_output_rejected_and_reaped(self):
        for script in (
                'import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b"x" * (8*1024*1024+1))',
                'import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b"x")',
                'import sys; sys.stdin.buffer.read(); sys.stderr.write("private contents" * 1000)'):
            await self.fake_worker(script)


if __name__ == '__main__':
    unittest.main()
