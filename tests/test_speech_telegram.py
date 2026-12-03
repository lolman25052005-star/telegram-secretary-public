import asyncio
from dataclasses import replace
import shutil
import sys
import unittest
from unittest.mock import AsyncMock,patch

from speech_budget import SpeechError
from speech_output import pcm_audio
from speech_telegram import ARGS,encode_voice,validate_audio,MAX_OUTPUT
import speech_telegram
from audio_validation import inspect_ogg_opus


class SpeechTelegramTests(unittest.IsolatedAsyncioTestCase):
    def test_canonical_wav_only_no_extra_chunks_or_false_duration(self):
        audio=pcm_audio(b'\0\0'*24000)
        for bad in (replace(audio,data=audio.data+b'private'),replace(audio,duration_seconds=3),
                    replace(audio,synthetic=False),replace(audio,content_type='audio/ogg')):
            with self.assertRaises(SpeechError):validate_audio(bad)
        self.assertEqual(validate_audio(audio),audio)

    def test_encoder_fixed_protocol_codec_limits_and_no_truncation(self):
        self.assertNotIn('-t',ARGS);self.assertIn('libopus',ARGS)
        self.assertEqual(ARGS[ARGS.index('-protocol_whitelist')+1],'pipe')
        self.assertEqual(ARGS[ARGS.index('-i')+1],'pipe:0');self.assertEqual(ARGS[-1],'pipe:1')
        self.assertEqual(ARGS[ARGS.index('-threads')+1],'1')

    async def test_invalid_completed_stream_is_not_repaired_or_sent(self):
        with patch('speech_telegram.shutil.which',return_value='synthetic-encoder'),patch('speech_telegram._encode',AsyncMock(return_value=b'invalid')):
            with self.assertRaises(SpeechError):await encode_voice(pcm_audio(b'\0\0'*24000))

    async def test_cancel_terminates_and_reaps_actual_encoder_child(self):
        launch=asyncio.create_subprocess_exec;created=[];ready=asyncio.Event()
        async def capture(*args,**kwargs):
            child=await launch(*args,**kwargs);created.append(child);ready.set();return child
        with (patch.object(speech_telegram,'ARGS',('-c','import time; time.sleep(60)')),
              patch.object(speech_telegram.asyncio,'create_subprocess_exec',side_effect=capture)):
            task=asyncio.create_task(speech_telegram._encode(sys.executable,b''))
            await asyncio.wait_for(ready.wait(),3);task.cancel()
            with self.assertRaises(asyncio.CancelledError):await task
        self.assertIsNotNone(created[0].returncode)

    async def test_real_child_output_bounds_and_timeout_do_not_expose_stderr(self):
        with patch.object(speech_telegram,'ARGS',('-c','import sys; sys.stdout.buffer.write(b"x"*1048577)')):
            with self.assertRaises(SpeechError):await speech_telegram._encode(sys.executable,b'')
        with (patch.object(speech_telegram,'ARGS',('-c','import time; time.sleep(60)')),
              patch.object(speech_telegram,'ENCODE_SECONDS',.05)):
            with self.assertRaises(SpeechError):await speech_telegram._encode(sys.executable,b'')

    async def test_delayed_spawn_has_bounded_caller_wait_and_eventual_child_reap(self):
        launch=asyncio.create_subprocess_exec;release=asyncio.Event();created=[]
        async def delayed(*args,**kwargs):
            await release.wait()
            child=await launch(*args,**kwargs);created.append(child);return child
        with (patch.object(speech_telegram,'ARGS',('-c','import time; time.sleep(60)')),
              patch.object(speech_telegram,'ENCODE_SECONDS',.02),
              patch.object(speech_telegram,'STARTUP_CLEANUP_SECONDS',.02),
              patch.object(speech_telegram.asyncio,'create_subprocess_exec',side_effect=delayed)):
            with self.assertRaises(SpeechError):
                await asyncio.wait_for(speech_telegram._encode(sys.executable,b''),1)
            release.set()
            async def reaped():
                while not created or created[0].returncode is None:await asyncio.sleep(.005)
            await asyncio.wait_for(reaped(),3)
            pending=[task for task in asyncio.all_tasks() if task.get_name()=='secretary-voice-encoder-cleanup']
            if pending:await asyncio.wait_for(asyncio.gather(*pending),3)

    @unittest.skipUnless(shutil.which('ffmpeg'),'ffmpeg absent; exact Linux image exercises encoder')
    async def test_real_ffmpeg_complete_opus_matches_full_pcm_duration(self):
        audio=pcm_audio(b'\0\0'*36000)
        encoded=await encode_voice(audio)
        info=inspect_ogg_opus(encoded.data,max_bytes=MAX_OUTPUT,max_seconds=120)
        self.assertEqual(encoded.duration_seconds,1.5);self.assertEqual(info.duration_seconds,1.5)
        self.assertEqual(encoded.filename,'assistant.ogg')


if __name__=='__main__':unittest.main()
