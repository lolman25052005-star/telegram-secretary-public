"""Actual SDK over a local mock transport, never credentials or network."""
import importlib.util
from pathlib import Path
import sys
from types import ModuleType
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx2
from openai import AsyncOpenAI

from audio_validation import VoiceRejected, inspect_ogg_opus
from test_voice_pipeline import voice_bytes
from voice_pipeline import OpenAITranscription, TRANSCRIBE_MODEL


class VoiceSDKTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_sends_fixed_audio_model_json_and_no_retry_after_429(self):
        calls = []
        async def respond(request):
            calls.append(request)
            return httpx2.Response(429, json={'error': {'message': 'synthetic-private-value',
                                                      'type': 'rate_limit_error'}})
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
            sdk = AsyncOpenAI(api_key='offline-synthetic-placeholder', http_client=http)
            adapter = OpenAITranscription(sdk)
            data = voice_bytes()
            info = inspect_ogg_opus(data, max_bytes=1024 * 1024, max_seconds=180)
            with self.assertRaisesRegex(VoiceRejected, '^transcription_failed$'):
                await adapter(data, info)
        self.assertEqual(len(calls), 1)
        request = calls[0]
        self.assertEqual(request.url.path, '/v1/audio/transcriptions')
        body = await request.aread()
        self.assertIn(TRANSCRIBE_MODEL.encode(), body)
        self.assertIn(b'filename="voice.ogg"', body)
        self.assertIn(b'name="response_format"\r\n\r\njson', body)
        self.assertIn(b'logprobs', body)
        self.assertEqual(request.extensions['timeout']['read'], 30)

    async def test_unclear_words_and_unknown_confidence_use_one_request_without_language_override(self):
        def scored(*scores):
            return [dict(token=word, logprob=score) for word,score in zip(('наш','первый','семинар'),scores)]
        responses = [
            ({'text':'', 'logprobs':[]}, False),
            ({'text':' ... ?'}, False),
            ({'text':'наш первый семинар', 'logprobs':scored(-3,-4,-5)}, False),
            ({'text':'наш первый семинар', 'logprobs':scored(-3,-0.1,-5)}, True),
            ({'text':'名前'}, True),
            ({'text':'yes', 'logprobs':scored(-4)}, True),
        ]
        data = voice_bytes()
        info = inspect_ogg_opus(data, max_bytes=1024*1024, max_seconds=180)
        for response, reliable in responses:
            calls=[]
            async def respond(request):
                calls.append(await request.aread())
                return httpx2.Response(200, json=response)
            with self.subTest(response=response):
                async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:
                    adapter=OpenAITranscription(AsyncOpenAI(api_key='synthetic-key', http_client=http))
                    if reliable:
                        self.assertEqual(await adapter(data,info),response['text'])
                    else:
                        with self.assertRaisesRegex(VoiceRejected,'^speech_unintelligible$'):
                            await adapter(data,info)
                self.assertEqual(len(calls),1)
                self.assertNotIn(b'name="language"',calls[0])

    async def test_asr_client_is_lazy_and_closed_only_when_created(self):
        fake_config = ModuleType('config')
        fake_config.OPENAI_API_KEY = 'offline-synthetic-placeholder'
        spec = importlib.util.spec_from_file_location('voice_ai_under_test', Path(__file__).resolve().parents[1] / 'ai.py')
        ai = importlib.util.module_from_spec(spec)
        sdk = Mock()
        sdk.close = AsyncMock()
        adapter = AsyncMock(return_value='Synthetic transcript')
        with patch.dict(sys.modules, {'config': fake_config, spec.name: ai}), \
             patch('openai.OpenAI'), patch('openai.AsyncOpenAI', return_value=sdk) as create:
            spec.loader.exec_module(ai)
            create.assert_not_called()
            await ai.close_voice_client()
            sdk.close.assert_not_awaited()
            with patch('voice_pipeline.OpenAITranscription', return_value=adapter):
                await ai.transcribe_voice(b'synthetic', object())
                await ai.transcribe_voice(b'synthetic', object())
            create.assert_called_once_with(api_key='offline-synthetic-placeholder', timeout=30, max_retries=0)
            await ai.close_voice_client()
            await ai.close_voice_client()
            sdk.close.assert_awaited_once()
