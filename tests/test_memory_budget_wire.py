"""Real SDK serialization and cancellation; synthetic HTTP, no credentials/network."""
import asyncio
import contextlib
import io
import json
import traceback
import unittest
from unittest.mock import patch

import httpx2
from openai import AsyncOpenAI

import test_ai_deadline as fixture
from test_model_context_contract import response_body
from dialog_request import DialogRequest, ContextBudgetUnavailable


class MemoryBudgetWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.AIDeadlineTests.asyncSetUp

    def install_transport(self, handler):
        client = AsyncOpenAI(api_key='offline-synthetic-placeholder',
            base_url='https://example.invalid/v1', max_retries=4,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
        self.ai._business_client = client
        self.addAsyncCleanup(client.close)

    def generation(self, body):
        return httpx2.Response(200, json=response_body(body['model'], json.dumps(
            {**self.data, 'dialog_summary': 'Only the new synthetic observation.'})))

    async def test_parallel_exact_counts_authorize_boundary_and_actual_generation_bytes(self):
        calls, started = [], asyncio.Event()
        async def handle(request):
            body = json.loads(request.content)
            calls.append((request, body))
            if request.url.path == '/v1/responses/input_tokens':
                if len(calls) == 2:
                    started.set()
                await started.wait()  # Serial counts cannot finish this synthetic exchange.
                remembered = bool(json.loads(body['input'])['previous_dialogue_summary'])
                return httpx2.Response(200, json={'object': 'response.input_tokens',
                                                  'input_tokens': 500 if remembered else 100})
            self.assertEqual(request.url.path, '/v1/responses')
            return self.generation(body)
        self.install_transport(handle)
        result = await self.ai.analyze_dialog_async(DialogRequest('Current question.',
            summary='Old reference.', history=(('owner', 'Recent voice text.', True),)))
        self.assertEqual(result.dialog_summary, 'Only the new synthetic observation.')
        self.assertEqual(len(calls), 3)
        generation = calls[-1][1]
        self.assertTrue(started.is_set())
        self.assertEqual(generation['model'], 'gpt-5.6-luna')
        self.assertEqual(generation['max_output_tokens'], 1024)
        self.assertIs(generation['store'], False)
        self.assertNotIn('conversation', generation)
        self.assertNotIn('previous_response_id', generation)
        for request, count in calls[:2]:
            self.assertEqual(request.method, 'POST')
            self.assertEqual(set(count), {'input', 'model', 'instructions', 'reasoning', 'text'})
            for field in ('model', 'instructions', 'reasoning', 'text'):
                self.assertEqual(count[field], generation[field])
            self.assertTrue(count['text']['format']['strict'])
            self.assertEqual(request.extensions['timeout']['read'], 4)
            self.assertEqual(request.headers.get('x-stainless-retry-count'), '0')
        remembered = next(body for _, body in calls[:2]
                          if json.loads(body['input'])['previous_dialogue_summary'])
        self.assertEqual(remembered['input'], generation['input'])
        data = json.loads(generation['input'])
        self.assertEqual(data['previous_dialogue_summary'], 'Old reference.')
        self.assertEqual(data['available_history'],
                         [{'speaker': 'owner', 'text': 'Recent voice text.', 'was_voice': True}])

    async def test_actual_generation_receives_seventy_recent_turns_and_separate_archive(self):
        history = tuple((('human', 'owner', 'assistant')[i % 3], f'Turn {i}. ' + 'a' * 235,
                         i % 4 < 2) for i in range(70))
        sent = []
        async def handle(request):
            body = json.loads(request.content)
            if request.url.path.endswith('/input_tokens'):
                return httpx2.Response(200, json={'object':'response.input_tokens', 'input_tokens':100})
            sent.append(body)
            return self.generation(body)
        self.install_transport(handle)
        await self.ai.analyze_dialog_async(DialogRequest('Latest incoming question',
            summary='Previous index', history=history, scoped_recent_history=True,
            earlier_archive='Related earlier conversation'))
        self.assertEqual(len(sent), 1)
        data = json.loads(sent[0]['input'])
        self.assertEqual(data['available_history'], [
            {'speaker':speaker, 'text':text, 'was_voice':voice} for speaker, text, voice in history])
        self.assertEqual(data['earlier_dialogue_archive'], 'Related earlier conversation')
        self.assertEqual(data['previous_dialogue_summary'], 'Previous index')
        self.assertEqual(data['incoming_message_or_burst'], 'Latest incoming question')
        self.assertIn('speaker=owner', sent[0]['instructions'])
        self.assertIn('partial_source', sent[0]['instructions'])

    async def test_one_over_budget_never_generates_without_existing_summary(self):
        calls = []
        async def handle(request):
            body = json.loads(request.content)
            calls.append((request.url.path, body))
            self.assertTrue(request.url.path.endswith('/input_tokens'))
            remembered = bool(json.loads(body['input'])['previous_dialogue_summary'])
            return httpx2.Response(200, json={'object': 'response.input_tokens',
                                              'input_tokens': 501 if remembered else 100})
        self.install_transport(handle)
        previous = 'Fact. ' * 410
        incoming = 'Keep  this\n\tformat.'
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await self.ai.analyze_dialog_async(DialogRequest(incoming, summary=previous))
        self.assertEqual(error.exception.reason, 'budget_exceeded')
        self.assertEqual(len(calls), 2)
        contextual = next(json.loads(body['input']) for _,body in calls
                          if json.loads(body['input'])['previous_dialogue_summary'])
        self.assertEqual(contextual['previous_dialogue_summary'], previous)
        self.assertEqual(contextual['incoming_message_or_burst'], incoming)

    async def test_content_cap_never_silently_hides_summary_tail(self):
        calls = []
        def handle(request):
            calls.append(request.url.path)
            return self.generation(json.loads(request.content))
        self.install_transport(handle)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await self.ai.analyze_dialog_async(DialogRequest('x' * 11500, summary='Legacy fact. ' * 80))
        self.assertEqual(error.exception.reason, 'content_limit')
        self.assertEqual(calls, [])

    async def test_full_history_serialization_cannot_block_a_safe_compact_request(self):
        calls = []
        def handle(request):
            body = json.loads(request.content)
            calls.append(body)
            if request.url.path.endswith('/input_tokens'):
                return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': 100})
            return self.generation(body)
        self.install_transport(handle)
        # Full-tail JSON escaping exceeds the wire limit. The two newest complete
        # records fit in the half-tail candidate without clipping.
        history = tuple(('human', '\n' * 3000, False) for _ in range(4))
        result = await self.ai.analyze_dialog_async(DialogRequest('Short new question.', history=history))
        self.assertIsInstance(result, self.ai.DialogAnalysis)
        self.assertEqual(json.loads(calls[-1]['input'])['available_history'],[
            {'speaker':'human','text':'\n'*3000,'was_voice':False}] * 2)

    async def test_compact_json_expansion_refuses_before_any_count(self):
        calls = []
        def handle(request):
            calls.append(request.url.path)
            return self.generation(json.loads(request.content))
        self.install_transport(handle)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await self.ai.analyze_dialog_async(DialogRequest('\x01' * 2500, summary='Old fact. ' * 120))
        self.assertEqual(error.exception.reason,'content_limit')
        self.assertEqual(calls, [])

    async def test_recent_tail_does_not_jump_over_a_newer_omitted_correction(self):
        calls = []
        def handle(request):
            body = json.loads(request.content)
            calls.append(body)
            if request.url.path.endswith('/input_tokens'):
                return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': 100})
            return self.generation(body)
        self.install_transport(handle)
        history = (('human', 'Obsolete plan: Monday.', False),
                   ('owner', 'Correction to that plan: ' + 'detail ' * 2000, False),
                   ('human', 'Latest acknowledgement.', True))
        await self.ai.analyze_dialog_async(DialogRequest('What next?', history=history))
        self.assertEqual(json.loads(calls[-1]['input'])['available_history'],
                         [{'speaker': 'human', 'text': 'Latest acknowledgement.', 'was_voice': True}])

    async def test_sdk_malformed_counts_fail_closed_without_generation_retry(self):
        for bad in (True, 100.0, '100', None, 0, -1, 1000000):
            with self.subTest(bad=bad):
                calls, both_started = [], asyncio.Event()
                async def handle(request):
                    body = json.loads(request.content)
                    calls.append((request.url.path, body))
                    self.assertTrue(request.url.path.endswith('/input_tokens'))
                    # A failed baseline correctly cancels a count that has not
                    # reached HTTP yet. Exercise both malformed wire responses
                    # deterministically before allowing that early exit.
                    if len(calls) == 2:
                        both_started.set()
                    await both_started.wait()
                    return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': bad})
                self.install_transport(handle)
                with self.assertRaises(ContextBudgetUnavailable) as error:
                    await self.ai.analyze_dialog_async(DialogRequest('Current.', summary='Preserve.'))
                self.assertEqual(error.exception.reason,'count_unavailable')
                self.assertEqual(len(calls),2)
                self.assertTrue(both_started.is_set())

    async def test_count_429_cancels_other_count_no_retry_no_private_error_output(self):
        calls, cancelled, both = [], asyncio.Event(), asyncio.Event()
        async def handle(request):
            body = json.loads(request.content)
            calls.append((request.url.path, body))
            if request.url.path.endswith('/input_tokens'):
                if len(calls) == 2:
                    both.set()
                await both.wait()
                if json.loads(body['input'])['previous_dialogue_summary']:
                    return httpx2.Response(429, json={'error': {'message': 'PRIVATE-count-body',
                                                               'type': 'rate_limit_error'}})
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return self.generation(body)
        self.install_transport(handle)
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            with self.assertRaises(ContextBudgetUnavailable) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Current.', summary='Preserve.'))
        self.assertTrue(cancelled.is_set())
        self.assertEqual(error.exception.reason,'count_unavailable')
        self.assertNotIn('PRIVATE-count-body', output.getvalue())
        self.assertEqual([path for path, _ in calls].count('/v1/responses/input_tokens'), 2)
        self.assertEqual([path for path, _ in calls].count('/v1/responses'), 0)

    async def test_total_deadline_cancels_counts_and_cannot_start_generation(self):
        started, cancelled, calls = asyncio.Event(), [], []
        async def handle(request):
            calls.append(request.url.path)
            if len(calls) == 2:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(request.url.path)
        self.install_transport(handle)
        # Allow real SDK serialization to reach both mock transports on slower
        # container runners. The requests still never resolve before timeout.
        limits = self.ai.AnalysisLimits(total_timeout_seconds=2)
        with patch.object(self.ai.AnalysisLimits, 'from_environment', return_value=limits):
            with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Current.', summary='Preserve.'))
        self.assertTrue(started.is_set())
        self.assertEqual(calls, ['/v1/responses/input_tokens'] * 2)
        self.assertEqual(cancelled, calls)
        self.assertIn('timed out', str(error.exception))
        self.assertNotIn('Preserve.', ''.join(traceback.format_exception(error.exception)))

    async def test_external_cancel_propagates_and_cancels_both_counts(self):
        started, cancelled, calls = asyncio.Event(), [], []
        async def handle(request):
            calls.append(request.url.path)
            if len(calls) == 2:
                started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(request.url.path)
        self.install_transport(handle)
        task = asyncio.create_task(self.ai.analyze_dialog_async(DialogRequest('Current.', summary='Preserve.')))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(calls, ['/v1/responses/input_tokens'] * 2)
        self.assertEqual(cancelled, calls)

    async def test_no_memory_has_one_generation_and_no_count_call(self):
        calls = []
        def handle(request):
            calls.append(request.url.path)
            self.assertEqual(request.url.path, '/v1/responses')
            return self.generation(json.loads(request.content))
        self.install_transport(handle)
        await self.ai.analyze_dialog_async(DialogRequest('Current.'))
        self.assertEqual(calls, ['/v1/responses'])


if __name__ == '__main__':
    unittest.main()
