import asyncio
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock,patch

from video_frames import (extract_video_frames,prepare_mp4,VideoFramesRejected,
                          MAX_FRAME_BYTES,_jpeg_dimensions)


def box(kind,data=b''):
    return struct.pack('>I4s',8+len(data),kind)+data


FTYP=box(b'ftyp',b'isom\0\0\0\0isom')
VIDEO=FTYP+box(b'moov')+box(b'mdat',b'fake video')


def jpeg(width=128,height=72):
    return (b'\xff\xd8\xff\xc0\x00\x11\x08'+struct.pack('>HH',height,width)+
            b'\x03\x01\x11\x00\x02\x11\x00\x03\x11\x00\xff\xda\x00\x08fake\xff\xd9')


def info(*,audio=False,duration='3',width=128,height=72,codec='h264'):
    streams=[dict(codec_type='video',codec_name=codec,width=width,height=height)]
    if audio:streams.append(dict(codec_type='audio',codec_name='aac'))
    return json.dumps(dict(streams=streams,format=dict(duration=duration))).encode()


def late_moov(*,wide=False,chunk_offset=None):
    mdat=box(b'mdat',b'video payload')
    offset=len(FTYP)+8 if chunk_offset is None else chunk_offset
    chunk=box(b'co64' if wide else b'stco',b'\0\0\0\0'+struct.pack('>I',1)+struct.pack('>Q' if wide else '>I',offset))
    moov=box(b'moov',box(b'trak',box(b'mdia',box(b'minf',box(b'stbl',chunk)))))
    return FTYP+mdat+moov,len(moov)


class Mp4PreparationTests(unittest.TestCase):
    def test_stco_and_co64_late_moov_relocated_with_validated_offsets(self):
        for wide in (False,True):
            raw,size=late_moov(wide=wide)
            prepared=prepare_mp4(raw)
            self.assertEqual(len(prepared),len(raw));self.assertEqual(prepared[len(FTYP)+4:len(FTYP)+8],b'moov')
            at=prepared.index(b'co64' if wide else b'stco')+12
            self.assertEqual(struct.unpack_from('>Q' if wide else '>I',prepared,at)[0],len(FTYP)+8+size)
            self.assertEqual(prepare_mp4(prepared),prepared)

    def test_existing_faststart_or_fragmented_input_unchanged(self):
        self.assertIs(prepare_mp4(VIDEO),VIDEO)
        fragmented=FTYP+box(b'moov')+box(b'moof')+box(b'mdat',b'a')
        self.assertEqual(prepare_mp4(fragmented),fragmented)

    def test_bad_atoms_offsets_and_fragmented_late_moov_rejected(self):
        for raw in (b'',b'http://example',struct.pack('>I4s',999,b'ftyp'),
                    late_moov(chunk_offset=0)[0],late_moov()[0]+box(b'moof'),
                    FTYP+box(b'mdat',b'a')+box(b'moov'),FTYP+box(b'moov')+box(b'moov')+box(b'mdat',b'a')):
            with self.subTest(raw=raw[:20]):
                with self.assertRaises(VideoFramesRejected):prepare_mp4(raw)

    def test_jpeg_boundary_dimensions_and_metadata_checks(self):
        self.assertEqual(_jpeg_dimensions(jpeg()),(128,72))
        for raw in (jpeg(513,10),jpeg(10,0),b'bad',jpeg()+b'extra',b'\xff\xd8\xff\xda\x00\x02\xff\xd9',jpeg()+b'a'*MAX_FRAME_BYTES):
            with self.assertRaises(VideoFramesRejected):_jpeg_dimensions(raw)


class VideoSamplingTests(unittest.IsolatedAsyncioTestCase):
    async def run_mock(self,responses,**kwargs):
        process=AsyncMock(side_effect=responses)
        with patch('video_frames.shutil.which',side_effect=lambda name:name),patch('miniapp_voice._process',process):
            result=await extract_video_frames(VIDEO,**kwargs)
        return result,process

    async def test_three_frames_silent_video_are_immutable_bounded_and_timecoded(self):
        result,process=await self.run_mock([info(),jpeg(),jpeg(),jpeg()])
        self.assertFalse(result.has_audio);self.assertEqual(result.duration_seconds,3)
        self.assertEqual(tuple(item.second for item in result.frames),(0,1,2))
        self.assertIn('video_sampled_frames_only',result.warnings)
        self.assertIsInstance(result.frames,tuple)
        with self.assertRaises(FrozenInstanceError):result.frames[0].second=999
        self.assertNotIn('jpeg=',repr(result))
        self.assertEqual(process.await_count,4)

    async def test_audio_optional_and_short_video_one_frame(self):
        result,process=await self.run_mock([info(audio=True,duration='0.5'),jpeg()])
        self.assertTrue(result.has_audio);self.assertEqual(len(result.frames),1);self.assertEqual(process.await_count,2)

    async def test_subprocesses_pipe_only_forced_demuxer_no_audio_threads_or_metadata(self):
        _,process=await self.run_mock([info(),jpeg(),jpeg(),jpeg()],max_frames=2)
        for call in process.await_args_list:
            executable,args,data=call.args
            self.assertIn(executable,('ffprobe','ffmpeg'));self.assertEqual(data,VIDEO)
            self.assertEqual(args[args.index('-protocol_whitelist')+1],'pipe')
            self.assertEqual(args[args.index('-f')+1],'mov');self.assertEqual(args[args.index('-i')+1],'pipe:0')
            if executable=='ffmpeg':
                self.assertIn('-nostdin',args);self.assertIn('-an',args);self.assertIn('-sn',args);self.assertIn('-dn',args)
                self.assertEqual(args[args.index('-threads')+1],'1')
                self.assertEqual(args[args.index('-map_metadata')+1],'-1')
                self.assertEqual(args[-1],'pipe:1');self.assertEqual(call.kwargs['maximum'],MAX_FRAME_BYTES)
                self.assertIn('512',args[args.index('-vf')+1])

    async def test_input_and_config_limits_before_any_tool(self):
        with patch('miniapp_voice._process',AsyncMock()) as process:
            for kwargs in ({'max_bytes':True},{'max_seconds':181},{'max_seconds':float('nan')},{'max_frames':4},{'max_frames':True}):
                with self.assertRaises(VideoFramesRejected):await extract_video_frames(VIDEO,**kwargs)
            with self.assertRaisesRegex(VideoFramesRejected,'video_size_limit'):
                await extract_video_frames(VIDEO,max_bytes=1)
            process.assert_not_awaited()

    async def test_bad_duration_dimensions_codecs_and_streams_never_decode_frames(self):
        inputs=[info(duration='181'),info(duration='NaN'),info(duration='0'),info(width=5000),
                info(codec='unknown'),b'{}',b'{"streams":[]}',b'{"streams":[{"codec_type":"audio"}]}']
        for raw in inputs:
            process=AsyncMock(return_value=raw)
            with patch('video_frames.shutil.which',return_value='tool'),patch('miniapp_voice._process',process):
                with self.assertRaises(VideoFramesRejected):await extract_video_frames(VIDEO)
            self.assertEqual(process.await_count,1)

    async def test_sparse_frame_omission_allowed_but_invalid_jpeg_not_returned(self):
        result,_=await self.run_mock([info(),jpeg(),b'',b''])
        self.assertEqual(len(result.frames),1)
        with self.assertRaises(VideoFramesRejected):await self.run_mock([info(),jpeg(),b'garbage'])
        with self.assertRaises(VideoFramesRejected):await self.run_mock([info(),b''])

    async def test_cancellation_propagates_and_raw_decoder_exception_does_not_leak(self):
        with self.assertRaises(asyncio.CancelledError):await self.run_mock([asyncio.CancelledError()])
        with self.assertRaisesRegex(VideoFramesRejected,'^video_decode_failed$'):
            await self.run_mock([RuntimeError('private file contents')])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'FFmpeg unavailable')
class VideoSamplingIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_silent_and_audio_late_moov_mp4_decode_without_runtime_files(self):
        # Only synthetic fixture creation writes a temporary test file. Runtime
        # frame extraction itself is in-memory and pipe-only, including faststart.
        for audio in (False,True):
            with tempfile.TemporaryDirectory() as directory:
                target=Path(directory)/'synthetic.mp4'
                args=[shutil.which('ffmpeg'),'-nostdin','-v','error','-f','lavfi','-i','color=c=green:s=128x72:r=8:d=2']
                if audio:args+=['-f','lavfi','-i','anullsrc=r=16000:cl=mono','-shortest','-c:a','aac']
                args+=['-t','2','-c:v','mpeg4','-threads','1','-y',str(target)]
                subprocess.run(args,check=True,capture_output=True,timeout=15)
                raw=target.read_bytes()
                self.assertGreater(raw.index(b'moov'),raw.index(b'mdat'))
                result=await extract_video_frames(raw)
                self.assertEqual(result.has_audio,audio);self.assertEqual(len(result.frames),3)
                for frame in result.frames:
                    self.assertLessEqual(len(frame.jpeg),MAX_FRAME_BYTES)
                    self.assertEqual(_jpeg_dimensions(frame.jpeg),(128,72))


if __name__=='__main__':unittest.main()
