"""Async Business request checks: synthetic config, blocked sockets and fake transport."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import traceback
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx2
from openai import AsyncOpenAI, APIConnectionError, APITimeoutError

ROOT = Path(__file__).resolve().parents[1]


class AIDeadlineTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(name, side_effect=AssertionError('Network disabled in offline tests'))
            guard.start(); self.addCleanup(guard.stop)
        config = ModuleType('config'); config.OPENAI_API_KEY = 'offline-synthetic-placeholder'
        spec = importlib.util.spec_from_file_location('ai_deadline_under_test', ROOT/'ai.py')
        self.ai = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'config':config, spec.name:self.ai}), patch('openai.OpenAI'):
            spec.loader.exec_module(self.ai)
        self.data = dict(importance=7, category='request', summary='Synthetic summary',
                         action_required=True, action='Decision needed', requires_owner_decision=True,
                         event_detected=True, event_date=None, event_time=None, location=None,
                         suggested_reply='Решение примет Виктор.')
        self.parsed = self.ai.MessageAnalysis(**self.data)
        self.parse = AsyncMock(return_value=SimpleNamespace(status='completed', output_parsed=self.parsed))
        self.client = SimpleNamespace(with_options=Mock(), close=AsyncMock())
        self.client.with_options.return_value = SimpleNamespace(responses=SimpleNamespace(parse=self.parse))
        factory_patch = patch.object(self.ai, 'AsyncOpenAI', return_value=self.client)
        self.factory = factory_patch.start()
        self.addCleanup(factory_patch.stop)
        self.settings = patch.object(self.ai.os, 'getenv', side_effect=lambda name, default=None: default)
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.addAsyncCleanup(self.ai.close_business_client)

    async def test_lazy_async_client_preserves_model_schema_prompt_and_response(self):
        self.factory.assert_not_called()
        result = await self.ai.analyze_message_async('Synthetic meeting')
        self.assertIs(result, self.parsed)
        self.factory.assert_called_once_with(api_key='offline-synthetic-placeholder', timeout=45.0, max_retries=0)
        options = self.client.with_options.call_args.kwargs
        self.assertEqual(options['max_retries'], 0)
        self.assertGreater(options['timeout'], 0); self.assertLessEqual(options['timeout'], 30)
        arguments = self.parse.call_args.kwargs
        self.assertEqual(arguments['model'], 'gpt-5.6-luna')
        self.assertEqual(arguments['max_output_tokens'], 1024); self.assertIs(arguments['store'], False)
        self.assertIs(arguments['text_format'], self.ai.MessageAnalysis)
        self.assertIn('Ты НИКОГДА не принимаешь решения за Виктора', arguments['input'])
        self.assertIn('requires_owner_decision=true', arguments['input'])
        self.assertEqual(arguments['instructions'], self.ai.SECRETARY_SCOPE_INSTRUCTIONS)
        self.assertNotIn('tools', arguments); self.assertNotIn('previous_response_id', arguments)
        await self.ai.analyze_message_async('Another synthetic question')
        self.factory.assert_called_once()

    async def test_business_generation_uses_saved_premium_reasoning(self):
        env = {'SECRETARY_TEXT_PROVIDER': 'claude', 'SECRETARY_CLAUDE_DEFAULT_MODEL': 'claude-opus-5-5'}
        with patch.dict('os.environ', env), patch('storage.get_setting', return_value='max'):
            await self.ai.analyze_message_async('Synthetic question')
        self.assertEqual(self.parse.await_args.kwargs['reasoning'], {'effort': 'max'})
        self.assertEqual(self.parse.await_args.kwargs['max_output_tokens'], 8192)

    async def test_invalid_total_deadlines_are_fixed_errors_before_async_client(self):
        for value in ('', '0', '4.9', '30.1', 'nan', 'inf', 'private-value'):
            with self.subTest(value=value), patch.object(self.ai.os, 'getenv',
                side_effect=lambda name, default=None: value if name == 'SECRETARY_AI_TOTAL_TIMEOUT_SECONDS' else default):
                with self.assertRaises(self.ai.AnalysisConfigurationError) as error:
                    await self.ai.analyze_message_async('Synthetic')
                self.assertNotIn('private-value', str(error.exception))
        self.factory.assert_not_called(); self.parse.assert_not_awaited()

    async def test_total_deadline_cancels_cooperative_transport_once_and_waits_for_ack(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def blocked(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        self.parse.side_effect = blocked
        limits = self.ai.AnalysisLimits(total_timeout_seconds=2)
        with patch.object(self.ai.AnalysisLimits, 'from_environment', return_value=limits):
            task = asyncio.create_task(self.ai.analyze_message_async('Synthetic'))
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
                await asyncio.wait_for(task, 5)
        self.assertTrue(cancelled.is_set()); self.parse.assert_awaited_once()
        self.assertIn('timed out', str(error.exception))

    async def test_late_result_after_provider_suppresses_cancellation_is_rejected(self):
        entered = asyncio.Event()
        async def late(**kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return SimpleNamespace(status='completed', output_parsed=self.parsed)
        self.parse.side_effect = late
        with patch.object(self.ai.AnalysisLimits, 'from_environment',
                          return_value=self.ai.AnalysisLimits(total_timeout_seconds=2)):
            task = asyncio.create_task(self.ai.analyze_message_async('Synthetic'))
            await asyncio.wait_for(entered.wait(), 5)
            with self.assertRaises(self.ai.AnalysisUnavailableError):
                await asyncio.wait_for(task, 5)
        self.parse.assert_awaited_once()

    async def test_incomplete_refused_parse_and_sdk_errors_stay_fixed_and_single(self):
        request = httpx2.Request('POST','https://example.invalid/v1/responses')
        failures = [APITimeoutError(request=request), APIConnectionError(request=request, message='PRIVATE'),
                    ValueError('PRIVATE malformed JSON'), RuntimeError('PRIVATE failure')]
        for failure in failures:
            self.parse.reset_mock(); self.parse.side_effect = failure
            with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
                await self.ai.analyze_message_async('Synthetic')
            self.assertNotIn('PRIVATE', ''.join(traceback.format_exception(error.exception)))
            self.parse.assert_awaited_once()
        self.parse.side_effect = None
        for status, parsed in [('incomplete', self.parsed), ('completed', None), ('completed', {})]:
            self.parse.return_value = SimpleNamespace(status=status, output_parsed=parsed)
            with self.assertRaises(self.ai.AnalysisUnavailableError):
                await self.ai.analyze_message_async('Synthetic')

    async def test_real_async_sdk_mock_transport_serializes_and_parses_without_retry(self):
        requests=[]
        async def handle(request):
            requests.append(request)
            body=dict(id='resp_mock',object='response',created_at=1,model='gpt-5.6-luna',
                      status='completed',error=None,incomplete_details=None,
                      output=[dict(id='msg_mock',type='message',role='assistant',status='completed',
                                   content=[dict(type='output_text',text=json.dumps(self.data),annotations=[])])])
            return httpx2.Response(200,json=body)
        sdk=AsyncOpenAI(api_key='offline-synthetic-placeholder',base_url='https://example.invalid/v1',
                        max_retries=3,http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))
        self.ai._business_client=sdk
        result=await self.ai.analyze_message_async('Synthetic')
        self.assertTrue(result.requires_owner_decision); self.assertEqual(len(requests),1)
        body=json.loads(requests[0].content)
        self.assertEqual(body['max_output_tokens'],1024); self.assertIs(body['store'],False)
        self.assertEqual(body['text']['format']['type'],'json_schema')
        self.assertLessEqual(requests[0].extensions['timeout']['read'],30)

    async def test_real_async_sdk_429_is_not_retried_or_leaked(self):
        requests=[]
        def handle(request):
            requests.append(request)
            return httpx2.Response(429,json={'error':{'message':'PRIVATE','type':'rate_limit'}})
        self.ai._business_client=AsyncOpenAI(api_key='offline-synthetic-placeholder',
            base_url='https://example.invalid/v1',max_retries=3,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handle)))
        with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
            await self.ai.analyze_message_async('Synthetic')
        self.assertEqual(len(requests),1)
        self.assertNotIn('PRIVATE',''.join(traceback.format_exception(error.exception)))


if __name__=='__main__':
    unittest.main()
