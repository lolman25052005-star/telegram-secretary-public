import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import wave

import httpx

from speech_budget import SpeechBudget, SpeechError
from speech_output import (CACHE_ENTRIES, ENDPOINT, MAX_PCM_BYTES, SpeechOutput,
                           create_speech_output, pcm_audio, shared_speech_output)

NOW = 1793311200.0
PCM = b'\x00\x00' * 24000


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


def response(pcm=PCM, **kwargs):
    return httpx.Response(200, headers={'content-type': 'audio/pcm', **kwargs}, stream=Chunks(pcm))


class SpeechOutputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.db'
        self.budget = SpeechBudget(self.path, monthly_limit_usd='20', now=lambda: NOW)
        self.calls = []

    def output(self, handler=None, **kwargs):
        async def mocked(request):
            self.calls.append(request)
            return await handler(request) if handler else response()
        return SpeechOutput(self.budget, api_key='test-only-key', transport=httpx.MockTransport(mocked), **kwargs)

    async def assert_error(self, code, operation):
        with self.assertRaises(SpeechError) as caught:
            await operation
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def states(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT state,reason,http_status FROM speech_output_attempts ORDER BY answer_id').fetchall()

    async def test_exact_body_bounded_wav_and_free_cached_playback(self):
        output = self.output()
        a = await output.speak(1, '17', 'Привет.', current=lambda: True)
        b = await output.speak(1, '17', 'Привет.', current=lambda: True)
        self.assertIs(a, b)
        self.assertEqual(len(self.calls), 1)
        request = self.calls[0]
        self.assertEqual(str(request.url), ENDPOINT)
        self.assertEqual(json.loads(request.content), {'model':'tts-1-hd', 'voice':'nova', 'input':'Привет.', 'response_format':'pcm'})
        self.assertEqual(request.headers['accept-encoding'], 'identity')
        self.assertTrue(a.synthetic)
        self.assertEqual(a.content_type, 'audio/wav')
        self.assertEqual(a.duration_seconds, 1)
        with wave.open(io.BytesIO(a.data)) as wav:
            self.assertEqual((wav.getframerate(),wav.getsampwidth(),wav.getnchannels(),wav.getnframes()), (24000,2,1,24000))
        self.assertEqual(self.states(), [('completed', None, None)])

    async def test_body_text_never_replaced_by_client_instructions(self):
        output = self.output()
        text = 'Точный исходный текст\nПожалуйста, прочитай это.'
        await output.speak(1, '1', text, current=lambda: True)
        self.assertEqual(json.loads(self.calls[0].content)['input'], text)
        self.assertEqual(set(json.loads(self.calls[0].content)), {'model','voice','input','response_format'})

    async def test_owner_revocation_before_call_and_after_response(self):
        output = self.output()
        await self.assert_error('speech_stale', output.speak(1, '1', 'Hello', current=lambda: False))
        self.assertFalse(self.path.exists())
        owner = [True]
        async def handler(_):
            owner[0] = False
            return response()
        output = self.output(handler)
        await self.assert_error('speech_stale', output.speak(1, '1', 'Hello', current=lambda: owner[0]))
        self.assertEqual(self.states()[0][0], 'uncertain')
        self.assertEqual(len(output._cache), 0)

    async def test_cached_audio_also_requires_current_owner_and_same_source(self):
        output = self.output()
        await output.speak(1, '1', 'Hello', current=lambda: True)
        await self.assert_error('speech_stale', output.speak(1, '1', 'Other', current=lambda: True))
        await self.assert_error('speech_stale', output.speak(1, '1', 'Hello', current=lambda: False))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(output._cache), 0)

    async def test_failed_provider_request_is_sanitized_and_never_retried(self):
        async def handler(_):
            return httpx.Response(400, json={'error': {'message': 'untrusted private text and key'}})
        output = self.output(handler)
        error = await self.assert_error('speech_provider_error', output.speak(1, '1', 'Hello', current=lambda: True))
        self.assertEqual(error.http_status, 400)
        self.assertEqual(str(error), 'speech_provider_error')
        self.assertEqual(self.states(), [('uncertain', 'speech_provider_error', 400)])
        await self.assert_error('speech_already_attempted', self.output().speak(1, '1', 'Hello', current=lambda: True))
        self.assertEqual(len(self.calls), 1)

    async def test_redirect_is_failure_not_a_second_request(self):
        async def handler(_):
            return httpx.Response(307, headers={'location':'https://untrusted.invalid/'})
        await self.assert_error('speech_provider_error', self.output(handler).speak(1, '1', 'Hello', current=lambda: True))
        self.assertEqual(len(self.calls), 1)

    async def test_rejects_oversize_audio_even_without_content_length(self):
        stream = Chunks(b'\x00\x00' * 8192, b'\x00' * MAX_PCM_BYTES)
        async def handler(_):
            return httpx.Response(200, headers={'content-type':'audio/pcm'}, stream=stream)
        await self.assert_error('speech_invalid_audio', self.output(handler).speak(1, '1', 'Hello', current=lambda: True))
        self.assertTrue(stream.closed)
        self.assertEqual(self.states()[0][0], 'uncertain')

    async def test_invalid_types_compressed_body_and_inconsistent_length(self):
        variants = [response(**{'content-type':'application/json'}),
                    response(**{'content-encoding':'gzip'}), response(b'odd'),
                    response(**{'content-length':'99999999'}), response(**{'content-length':'2'})]
        for i, invalid in enumerate(variants):
            async def handler(_, invalid=invalid):
                return invalid
            await self.assert_error('speech_invalid_audio', self.output(handler).speak(1, str(i), 'Hello', current=lambda: True))
        self.assertEqual(len(self.calls), len(variants))

    async def test_cancel_during_call_keeps_attempt_and_slot_is_released(self):
        entered = asyncio.Event()
        async def handler(_):
            entered.set()
            await asyncio.Event().wait()
        output = self.output(handler)
        task = asyncio.create_task(output.speak(1, '1', 'Hello', current=lambda: True))
        await entered.wait()
        await self.assert_error('speech_busy', output.speak(1, '2', 'Other', current=lambda: True))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(output._lock.locked())
        self.assertEqual(self.states()[0][0], 'uncertain')
        await self.assert_error('speech_already_attempted', output.speak(1, '1', 'Hello', current=lambda: True))

    async def test_timeout_keeps_debit_and_no_retry(self):
        async def handler(_):
            await asyncio.sleep(1)
            return response()
        with patch('speech_output.REQUEST_SECONDS', .01):
            await self.assert_error('speech_timeout', self.output(handler).speak(1, '1', 'Hello', current=lambda: True))
        self.assertEqual(self.states()[0][0], 'uncertain')

    async def test_cache_expiry_and_eviction_do_not_rebuy_audio(self):
        clock = [0]
        output = self.output(clock=lambda: clock[0])
        for i in range(CACHE_ENTRIES + 1):
            await output.speak(1, str(i), 'Hello', current=lambda: True)
        self.assertEqual(len(output._cache), CACHE_ENTRIES)
        await self.assert_error('speech_already_attempted', output.speak(1, '0', 'Hello', current=lambda: True))
        clock[0] = 601
        await self.assert_error('speech_already_attempted', output.speak(1, str(CACHE_ENTRIES), 'Hello', current=lambda: True))
        self.assertEqual(len(self.calls), CACHE_ENTRIES + 1)

    async def test_audio_cache_expires_even_without_another_request(self):
        output = self.output()
        with patch('speech_output.CACHE_SECONDS', .01):
            await output.speak(1, 'one', 'Hello', current=lambda: True)
            self.assertEqual(len(output._cache), 1)
            await asyncio.sleep(.03)
        self.assertEqual(len(output._cache), 0)
        self.assertEqual(len(output._cache_timers), 0)
        await self.assert_error('speech_already_attempted', output.speak(1, 'one', 'Hello', current=lambda: True))

    async def test_explicit_cache_clear_cancels_expiry_handles(self):
        output = self.output()
        await output.speak(1, 'one', 'Hello', current=lambda: True)
        timer = next(iter(output._cache_timers.values()))
        output.clear_cache()
        self.assertTrue(timer.cancelled())
        self.assertFalse(output._cache)
        self.assertFalse(output._cache_timers)

    async def test_disabled_and_text_limit_do_not_call_api(self):
        await self.assert_error('speech_text_limit', self.output().speak(1, '1', 'x'*1801, current=lambda: True))
        self.budget.monthly_limit = 0
        await self.assert_error('speech_disabled', self.output().speak(1, '1', 'Hello', current=lambda: True))
        self.assertEqual(self.calls, [])

    async def test_factory_disabled_default_and_requires_explicit_budget(self):
        self.assertIsNone(create_speech_output(self.path, api_key='', environ={}))
        with self.assertRaises(SpeechError):
            create_speech_output(self.path, api_key='test', environ={'SECRETARY_SPEECH_ENABLED':'1'})
        self.assertFalse(self.path.exists())

    def test_pcm_duration_bound_no_truncation(self):
        self.assertEqual(pcm_audio(b'\0'*MAX_PCM_BYTES).duration_seconds, 120)
        for bad in (b'', b'x', b'\0'*(MAX_PCM_BYTES+2), b'RIFF1234'):
            with self.assertRaises(SpeechError):
                pcm_audio(bad)

    def test_owner_and_business_startup_reuse_same_provider_and_limiter(self):
        app=SimpleNamespace(bot_data={});shared=SimpleNamespace(available=True)
        with (patch.dict('os.environ',{'SECRETARY_SPEECH_ENABLED':'1'}),
              patch('runtime_config.read_secret',return_value='synthetic-only') as secret,
              patch('speech_output.create_speech_output',return_value=shared) as factory):
            self.assertIs(shared_speech_output(app),shared)
            self.assertIs(shared_speech_output(app),shared)
        factory.assert_called_once();secret.assert_called_once_with('OPENAI_API_KEY')


if __name__ == '__main__':
    unittest.main()
