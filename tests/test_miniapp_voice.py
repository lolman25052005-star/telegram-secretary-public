"""Synthetic browser-audio validation and durable accounting, no ASR network."""
import asyncio
from contextlib import closing
from dataclasses import replace
import io
import json
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch
import wave

import storage
from miniapp_auth import MiniAppError, VerifiedMiniAppIdentity
import miniapp_voice as voice


def browser_form(audio=b'SYNTHETIC AUDIO', *, mime='audio/webm;codecs=opus', purpose='ask', key='a' * 32):
    boundary = '----SyntheticBrowserBoundary'
    parts = []
    for name, data in [('audio', audio), ('purpose', purpose.encode()), ('idempotency_key', key.encode())]:
        headers = f'Content-Disposition: form-data; name="{name}"'
        if name == 'audio':
            headers += '; filename="not-a-path.webm"\r\nContent-Type: ' + mime
        parts.append(b'--' + boundary.encode() + b'\r\n' + headers.encode() + b'\r\n\r\n' + data + b'\r\n')
    raw = b''.join(parts) + b'--' + boundary.encode() + b'--\r\n'
    return raw, 'multipart/form-data; boundary=' + boundary


def synthetic_wav(seconds=1):
    stream = io.BytesIO()
    with wave.open(stream, 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(b'\0\0' * int(seconds * 16000))
    return stream.getvalue()


class UploadTests(unittest.TestCase):
    def test_browser_form_retains_bytes_and_ignores_filename(self):
        data = b'\0\r\nPRIVATE SYNTHETIC\xff'
        raw, mime = browser_form(data)
        self.assertEqual(voice.parse_upload(raw, mime), (data, 'audio/webm', 'ask', 'a' * 32))

    def test_rejects_extra_missing_duplicate_encoded_parts_and_bad_purpose(self):
        raw, mime = browser_form()
        for changed in (raw.replace(b'name="purpose"', b'name="audio"'),
                        raw.replace(b'name="purpose"', b'name="unknown"'),
                        raw.replace(b'\r\n\r\nask', b'\r\nContent-Transfer-Encoding: base64\r\n\r\nask'),
                        raw[:-10], b'preamble' + raw):
            with self.assertRaises(MiniAppError):
                voice.parse_upload(changed, mime)
        for purpose in ('calendar.confirm', 'send', ''):
            with self.assertRaises(MiniAppError):
                voice.parse_upload(*browser_form(purpose=purpose))

    def test_audio_and_whole_request_have_separate_bounds(self):
        with self.assertRaisesRegex(MiniAppError, 'voice_size_limit'):
            voice.parse_upload(*browser_form(b'x' * (voice.MAX_AUDIO + 1)))
        with self.assertRaisesRegex(MiniAppError, 'voice_size_limit'):
            voice.parse_upload(b'x' * (voice.MAX_MULTIPART + 1), 'multipart/form-data')
        with self.assertRaisesRegex(MiniAppError, 'voice_invalid'):
            voice.parse_upload(*browser_form(mime='text/html'))


class VoiceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'voice.db'
        dbpath = patch.object(storage, 'DB_PATH', self.path)
        dbpath.start(); self.addCleanup(dbpath.stop)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.owner = 101
        self.identity = VerifiedMiniAppIdentity(101, 303, 'A' * 43, time.time() + 900)
        self.asr = AsyncMock(return_value='  Синтетическая расшифровка  ')
        self.decode = AsyncMock(return_value=(b'NORMALIZED WAV', voice.BrowserAudio(5.1, 5.1)))
        self.runtime = voice.MiniAppVoice(owner=lambda: self.owner, guard=self.guard,
            transcribe=self.asr, decode=self.decode)
        for active in (patch.dict('os.environ', {'SECRETARY_VOICE_ENABLED': '1'}),
                       patch('miniapp_voice.shutil.which', side_effect=lambda name: '/synthetic/' + name),
                       patch('socket.create_connection', side_effect=AssertionError('Offline synthetic test'))):
            active.start(); self.addCleanup(active.stop)

    def guard(self, identity):
        if not isinstance(identity, VerifiedMiniAppIdentity) or not identity.valid(self.owner):
            raise MiniAppError('unauthorized', 401)
        return True

    async def run_voice(self, key='a' * 32, *, data=b'SYNTHETIC AUDIO', identity=None):
        identity = identity or self.identity
        async with self.runtime.admit(identity):
            return await self.runtime.process(identity, data, 'audio/webm', 'ask', key)

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT status,charged_seconds FROM miniapp_voice_attempts').fetchall()

    async def test_success_reserves_rounded_duration_returns_text_only_and_replay_is_durable(self):
        result = await self.run_voice()
        self.assertEqual(result, 'Синтетическая расшифровка')
        self.assertEqual(self.rows(), [('finished', 6)])
        self.asr.assert_awaited_once_with(b'NORMALIZED WAV', voice.BrowserAudio(5.1, 5.1))
        self.runtime = voice.MiniAppVoice(owner=lambda: self.owner, guard=self.guard,
            transcribe=self.asr, decode=self.decode)
        with self.assertRaisesRegex(MiniAppError, 'already_attempted'):
            await self.run_voice()
        with self.assertRaisesRegex(MiniAppError, 'conflict'):
            await self.run_voice(data=b'DIFFERENT SYNTHETIC')
        self.assertEqual(self.asr.await_count, 1)

    async def test_failure_and_cancellation_never_refund_or_retry(self):
        self.asr.side_effect = TimeoutError('PRIVATE PROVIDER RESPONSE')
        with self.assertRaisesRegex(MiniAppError, '^voice_failed$'):
            await self.run_voice()
        self.assertEqual(self.rows(), [('started', 6)])
        self.asr.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.run_voice('b' * 32)
        self.assertIsNone(self.runtime.task)
        self.assertEqual(self.rows(), [('started', 6), ('started', 6)])

    async def test_daily_seconds_and_attempt_count_prevent_paid_calls(self):
        self.decode.return_value = (b'WAV', voice.BrowserAudio(60, 60))
        for number in range(3):
            await self.run_voice(str(number) * 32)
        with self.assertRaisesRegex(MiniAppError, 'voice_limit'):
            await self.run_voice('d' * 32)
        self.assertEqual(self.asr.await_count, 3)
        self.decode.side_effect = MiniAppError('voice_invalid', 422)
        for number in range(8):
            with self.assertRaisesRegex(MiniAppError, 'voice_invalid'):
                await self.run_voice(f'invalid-{number:024}')
        with self.assertRaisesRegex(MiniAppError, 'voice_limit'):
            await self.run_voice('e' * 32)

    async def test_foreign_expired_or_db_changed_owner_never_decodes_or_calls_provider(self):
        for identity in (replace(self.identity, user_id=202), replace(self.identity, expires_at=1)):
            with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                await self.run_voice(identity=identity)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.run_voice()
        self.decode.assert_not_awaited(); self.asr.assert_not_awaited()

    async def test_owner_change_during_decode_or_asr_drops_work(self):
        async def decoded(*args):
            self.owner = 202
            return b'WAV', voice.BrowserAudio(5, 5)
        self.decode.side_effect = decoded
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.run_voice()
        self.asr.assert_not_awaited()
        self.owner = 101
        self.decode.side_effect = None
        async def transcribed(*args):
            self.owner = 202
            return 'PRIVATE LATE TRANSCRIPT'
        self.asr.side_effect = transcribed
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.run_voice('b' * 32)
        self.assertEqual(self.rows(), [('claimed', 0), ('started', 6)])

    async def test_single_job_rejects_second_before_decoder_and_preserves_first(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set(); await finish.wait(); return 'Первый текст'
        self.asr.side_effect = transcribe
        first = asyncio.create_task(self.run_voice())
        await entered.wait()
        try:
            with self.assertRaisesRegex(MiniAppError, 'busy'):
                await self.run_voice('b' * 32)
        finally:
            finish.set()
        self.assertEqual(await first, 'Первый текст')
        self.assertEqual(self.decode.await_count, 1)

    async def test_oversize_transcript_is_not_silently_truncated_or_executed(self):
        self.asr.return_value = 'x' * 4097
        with self.assertRaisesRegex(MiniAppError, 'voice_transcript_limit'):
            await self.run_voice()
        self.assertEqual(self.rows(), [('started', 6)])

    async def test_provider_that_suppresses_cancellation_cannot_return_late_text(self):
        async def late(*args):
            try:
                await asyncio.sleep(1)
            except asyncio.CancelledError:
                return 'LATE PRIVATE TEXT'
        self.asr.side_effect = late
        with patch.object(voice, 'TRANSCRIBE_SECONDS', 0.01):
            with self.assertRaisesRegex(MiniAppError, '^voice_failed$'):
                await self.run_voice()
        self.assertEqual(self.rows(), [('started', 6)])


class DecodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancellation_terminates_and_reaps_actual_child_process(self):
        launch = asyncio.create_subprocess_exec
        created, children = asyncio.Event(), []
        async def capture(*args, **kwargs):
            child = await launch(*args, **kwargs)
            children.append(child)
            created.set()
            return child
        with patch.object(voice.asyncio, 'create_subprocess_exec', side_effect=capture):
            task = asyncio.create_task(voice._process(sys.executable,
                ['-c', 'import time; time.sleep(60)'], b'SYNTHETIC', maximum=16))
            await asyncio.wait_for(created.wait(), 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        self.assertIsNotNone(children[0].returncode)

    async def test_error_pipe_bound_kills_child_without_exposing_content(self):
        with self.assertRaisesRegex(MiniAppError, '^voice_invalid$'):
            await voice._process(sys.executable,
                ['-c', "import sys; sys.stderr.write('PRIVATE' * 1000); sys.stderr.flush()"], b'', maximum=16)

    async def test_actual_pcm_overrides_lying_header_and_restricts_process_commands(self):
        metadata = json.dumps({'streams': [{'codec_type': 'audio', 'codec_name': 'opus',
            'channels': 1, 'sample_rate': '48000'}], 'format': {'duration': '1'}}).encode()
        process = AsyncMock(side_effect=[metadata, b'\0' * voice.MAX_PCM])
        with patch('miniapp_voice.shutil.which', return_value='/synthetic/decoder'), patch('miniapp_voice._process', process):
            with self.assertRaisesRegex(MiniAppError, 'voice_invalid'):
                await voice.decode_audio(b'SYNTHETIC', 'audio/webm')
        for call in process.await_args_list:
            args = call.args[1]
            self.assertEqual(args[args.index('-protocol_whitelist') + 1], 'pipe')
            self.assertEqual(args[args.index('-f') + 1], 'matroska')
            self.assertEqual(args[args.index('-i') + 1], 'pipe:0')
        self.assertEqual(process.await_args_list[-1].kwargs['maximum'], voice.MAX_PCM)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg/ffprobe absent; Linux image verifies actual decoder')
    async def test_real_decoder_handles_browser_formats_and_rejects_overlong_audio(self):
        source = synthetic_wav()
        variants = [('audio/wav', source)]
        for mime, codec, container in [('audio/webm', 'libopus', 'webm'), ('audio/ogg', 'libopus', 'ogg'), ('audio/mp4', 'aac', 'mp4')]:
            args = ['-v', 'error', '-f', 'wav', '-i', 'pipe:0', '-c:a', codec]
            if container == 'mp4':
                args += ['-movflags', 'frag_keyframe+empty_moov']
            data = await voice._process(shutil.which('ffmpeg'), args + ['-f', container, 'pipe:1'], source, maximum=voice.MAX_AUDIO)
            variants.append((mime, data))
        for mime, data in variants:
            with self.subTest(mime=mime):
                normalized, info = await voice.decode_audio(data, mime)
                self.assertTrue(0.9 <= info.encoded_seconds <= 1.2)
                with wave.open(io.BytesIO(normalized)) as output:
                    self.assertEqual(output.getnchannels(), 1)
                    self.assertEqual(output.getframerate(), 16000)
        with self.assertRaisesRegex(MiniAppError, 'voice_invalid'):
            await voice.decode_audio(synthetic_wav(61), 'audio/wav')
        for mime in ('audio/webm', 'audio/ogg', 'audio/mp4', 'audio/wav'):
            for invalid in (b'Not an audio container',
                            b'#EXTM3U\nfile:///nonexistent/synthetic.wav\n',
                            b'#EXTM3U\nhttp://127.0.0.1:1/synthetic.wav\n'):
                with self.subTest(mime=mime, invalid=invalid[:8]):
                    with self.assertRaisesRegex(MiniAppError, 'voice_invalid'):
                        await voice.decode_audio(invalid, mime)
