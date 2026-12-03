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
import shutil
import subprocess
import tempfile
from pathlib import Path


class OversizeFrameTests(unittest.IsolatedAsyncioTestCase):
    async def test_C13_oversized_frame_metadata_rejected_before_decode(self):
        process=AsyncMock(side_effect=[video_fixture.info(width=4000,height=4000),
            video_fixture.jpeg(),video_fixture.jpeg(),video_fixture.jpeg()])
        with patch('video_frames.shutil.which',side_effect=lambda name:name),patch('miniapp_voice._process',process):
            with self.assertRaises(VideoFramesRejected):
                await extract_video_frames(video_fixture.VIDEO)
        self.assertEqual(process.await_count,1)


class DecoderLimitsTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'Offline decoder smoke requires installed FFmpeg and ffprobe')
    async def test_real_synthetic_video_passes_bounded_frame_and_audio_decoders(self):
        from video_note_audio import decode_video_note
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / 'synthetic.mp4'
            # Fixed generated pixels/audio only; no external input or network.
            result = subprocess.run([shutil.which('ffmpeg'), '-nostdin', '-v', 'error',
                '-f', 'lavfi', '-i', 'color=c=green:s=160x120:r=4:d=1',
                '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono', '-t', '1',
                '-c:v', 'mpeg4', '-c:a', 'aac', '-threads', '1', '-movflags', '+faststart',
                str(target)], capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, 'Synthetic offline fixture generation failed')
            data = target.read_bytes()
        frames = await extract_video_frames(data, max_seconds=5, max_frames=1)
        self.assertEqual(len(frames.frames), 1)
        self.assertTrue(frames.has_audio)
        audio, info = await decode_video_note(data, max_bytes=8*1024*1024, max_seconds=5)
        self.assertTrue(audio.startswith(b'RIFF'))
        self.assertGreater(info.duration_seconds, 0)
        self.assertLessEqual(info.duration_seconds, 5)

    @unittest.skipIf(sys.platform == 'win32', 'RLIMIT is enforced on the Linux runtime; Windows has no resource module')
    async def test_linux_decoder_exec_retains_hard_address_and_cpu_limits(self):
        from miniapp_voice import _process
        from video_decoder_worker import MEMORY_BYTES, DATA_BYTES, CPU_SECONDS
        raw = await _process(sys.executable, ['-c',
            'import resource,json; print(json.dumps([resource.getrlimit(x) for x in '
            '(resource.RLIMIT_AS,resource.RLIMIT_DATA,resource.RLIMIT_CPU,resource.RLIMIT_CORE,resource.RLIMIT_NOFILE)]))'],
            b'',maximum=512,video_limits=True)
        self.assertEqual(json.loads(raw), [[MEMORY_BYTES]*2,[DATA_BYTES]*2,[CPU_SECONDS]*2,[0]*2,[32]*2])
        # 160 MiB fits the address-space cap, but must fail the smaller data cap.
        bounded = await _process(sys.executable, ['-c',
            'try: x=bytearray(160*1024**2)\nexcept MemoryError: print("bounded")'],
            b'',maximum=256,video_limits=True)
        self.assertEqual(bounded.strip(), b'bounded')
        # PROT_NONE reserves virtual space without allocating a writable data
        # segment, so this independently proves the address-space bound.
        address_bounded = await _process(sys.executable, ['-c',
            'import mmap,errno\ntry: x=mmap.mmap(-1,512*1024**2,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS,prot=0)'
            '\nexcept OSError as e:\n if e.errno != errno.ENOMEM: raise\n print("address-bounded")'],
            b'',maximum=256,video_limits=True)
        self.assertEqual(address_bounded.strip(), b'address-bounded')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),
                         'Offline decoder smoke requires installed FFmpeg and ffprobe')
    async def test_real_1080p_reference_frames_and_audio_fit_decoder_bounds(self):
        from video_note_audio import decode_video_note
        for encoder, options in (
            ('libx264', ['-preset', 'ultrafast', '-refs', '8']),
            ('libx265', ['-preset', 'ultrafast', '-x265-params',
                         'pools=1:frame-threads=1:ref=4:log-level=error']),
        ):
            with self.subTest(encoder=encoder), tempfile.TemporaryDirectory() as folder:
                target = Path(folder) / 'synthetic.mp4'
                result = subprocess.run([shutil.which('ffmpeg'), '-nostdin', '-v', 'error',
                    '-f', 'lavfi', '-i', 'testsrc2=s=1920x1080:r=8:d=2',
                    '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono', '-t', '2',
                    '-c:v', encoder, *options, '-c:a', 'aac', '-threads', '1',
                    '-movflags', '+faststart', str(target)], capture_output=True, timeout=40)
                self.assertEqual(result.returncode, 0, 'Synthetic offline 1080p fixture generation failed')
                data = target.read_bytes()
                frames = await extract_video_frames(data, max_seconds=5, max_frames=2)
                self.assertEqual(len(frames.frames), 2)
                self.assertTrue(frames.has_audio)
                audio, info = await decode_video_note(data, max_bytes=8*1024*1024, max_seconds=5)
                self.assertTrue(audio.startswith(b'RIFF'))
                self.assertGreater(info.duration_seconds, 1)
                self.assertLessEqual(info.duration_seconds, 5)

