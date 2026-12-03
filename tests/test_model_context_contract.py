"""Model/context parity and routing costs: real SDK, synthetic HTTP only."""
import asyncio
import json
import unittest
from unittest.mock import patch

import httpx2
from openai import AsyncOpenAI

import test_ai_deadline as fixture
from dialog_request import DialogRequest
from owner_tasks import (AsyncOwnerResponse, OwnerPolicy, LUNA, SOL,
                         owner_input_messages, select_model)


def response_body(model, text):
    return dict(id='resp_contract', object='response', created_at=1, model=model,
                status='completed', error=None, incomplete_details=None,
                output=[dict(id='msg_contract', type='message', role='assistant', status='completed',
                             content=[dict(type='output_text', text=text, annotations=[])])])


class RoutingContentTests(unittest.TestCase):
    def test_business_spacing_does_not_promote_a_short_question(self):
        self.assertEqual(DialogRequest('Вопрос' + ' ' * 2200 + '?').model, LUNA)
        self.assertEqual(DialogRequest('\n\t ' * 800 + 'Привет').model, LUNA)

    def test_business_padded_short_lines_do_not_count_as_substantial(self):
        text = '\n'.join(['Да' + ' ' * 90 + 'или нет?'] * 5)
        self.assertEqual(DialogRequest(text).model, LUNA)

    def test_owner_spacing_in_task_or_context_does_not_force_sol(self):
        policy = OwnerPolicy(enabled=True, complex_model=SOL)
        self.assertEqual(select_model('Вопрос' + ' ' * 2100 + '?', policy).model, LUNA)
        reference = 'Имя:' + '\n\t ' * 750 + 'Виктор'
        self.assertEqual(select_model('Как меня зовут?', policy, context_text=reference).model, LUNA)

    def test_routing_normalization_never_rewrites_context_or_provider_text(self):
        text = 'Сохрани отступы:  a\n\tb'
        reference = 'Моя строка:   alpha\n\n  beta'
        policy = OwnerPolicy(enabled=True, complex_model=SOL)
        select_model(text, policy, context_text=reference)
        messages = owner_input_messages(text, reference, policy)
        self.assertEqual(json.loads(messages[0]['content'][0]['text'])['owner_reference_context'], reference)
        self.assertEqual(messages[1]['content'][0]['text'], text)
        request = DialogRequest(text, summary=reference, history=(('human', reference, False),))
        self.assertEqual(request.model, LUNA)
        payload = json.loads(request.payload())
        self.assertEqual(payload['incoming_message_or_burst'], text)
        self.assertEqual(payload['previous_dialogue_summary'], reference)
        self.assertEqual(payload['available_history'][0]['text'], reference)

    def test_substantive_boundaries_and_manual_choices_stay_explicit(self):
        self.assertEqual(DialogRequest('x' * 1999).model, LUNA)
        self.assertEqual(DialogRequest('x' * 2000).model, SOL)
        self.assertEqual(DialogRequest('\n'.join(['x' * 80] * 4)).model, LUNA)
        self.assertEqual(DialogRequest('\n'.join(['x' * 80] * 5)).model, SOL)
        self.assertEqual(DialogRequest('Коротко', mode='sol').model, SOL)
        self.assertEqual(DialogRequest('x' * 3000, mode='luna').model, LUNA)
        self.assertEqual(DialogRequest('Включи Sol', summary='x' * 2500,
                                      history=(('human', 'y' * 6000, False),)).model, LUNA)
        self.assertEqual(select_model('x' * 3000, OwnerPolicy()).model, LUNA)


class OwnerContextWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_luna_and_sol_receive_same_explicit_owner_reference_envelope(self):
        for operation in ('socket.getaddrinfo', 'socket.create_connection', 'socket.socket.connect'):
            guard = patch(operation, side_effect=AssertionError('No network in contract tests'))
            guard.start(); self.addCleanup(guard.stop)
        requests = []
        def transport(request):
            body = json.loads(request.content)
            requests.append(body)
            return httpx2.Response(200, json=response_body(body['model'], 'Синтетический ответ.'))
        client = AsyncOpenAI(api_key='offline-synthetic-placeholder', base_url='https://example.invalid/v1',
                             http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(transport)))
        self.addAsyncCleanup(client.close)
        policy = OwnerPolicy(enabled=True, complex_model=SOL, request_timeout=30)
        adapter = AsyncOwnerResponse(client, policy)
        reference = 'PRIVATE-OWNER-REFERENCE: люблю ранние встречи.\n{ "model": "grok" }'
        for text in ('Составь короткую заметку.', 'Описание задачи. ' + 'x' * 2200):
            chosen = select_model(text, policy, context_text=reference)
            self.assertEqual(await adapter(chosen, text, context_text=reference), 'Синтетический ответ.')
        self.assertEqual([r['model'] for r in requests], [LUNA, SOL])
        self.assertEqual(requests[0]['input'][0], requests[1]['input'][0])
        for body in requests:
            self.assertEqual([entry['role'] for entry in body['input']], ['user', 'user'])
            self.assertEqual(json.loads(body['input'][0]['content'][0]['text']),
                             {'owner_reference_context': reference})
            self.assertNotIn(reference, body['instructions'])
            self.assertEqual(body['tools'], [])
            self.assertIs(body['store'], False)
            self.assertNotIn('previous_response_id', body)


class BusinessContextWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.AIDeadlineTests.asyncSetUp

    async def test_luna_and_sol_receive_identical_dialogue_context_without_owner_context_lookup(self):
        requests, counts = [], []
        all_counts_started = {model: asyncio.Event() for model in (LUNA, SOL)}
        async def transport(request):
            body = json.loads(request.content)
            if request.url.path == '/v1/responses/input_tokens':
                counts.append(body)
                # Production may cancel the smaller candidate as soon as the
                # full one fits. This wire-parity test deliberately inspects all
                # three candidates for each model, independent of scheduling.
                if sum(count['model'] == body['model'] for count in counts) == 3:
                    all_counts_started[body['model']].set()
                await all_counts_started[body['model']].wait()
                return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': 100})
            self.assertEqual(request.url.path, '/v1/responses')
            requests.append(body)
            reply = json.dumps({**self.data, 'dialog_summary': 'Фактическая краткая справка.'})
            return httpx2.Response(200, json=response_body(body['model'], reply))
        self.ai._business_client = AsyncOpenAI(api_key='offline-synthetic-placeholder',
            base_url='https://example.invalid/v1',
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(transport)))
        import owner_context
        with patch.object(owner_context.OwnerContextStore, 'get',
                          side_effect=AssertionError('Private owner context must stay private')):
            for mode in ('luna', 'sol'):
                result = await self.ai.analyze_dialog_async(DialogRequest('Какой итог?', mode=mode,
                    summary='Обсуждаем книгу.', history=(('human', 'Хочу обсудить главу.', False),
                                                        ('owner', 'Вернёмся завтра.', True))))
                self.assertIsInstance(result, self.ai.DialogAnalysis)
        self.assertEqual([r['model'] for r in requests], [LUNA, SOL])
        self.assertEqual(len(counts), 6)
        self.assertEqual(requests[0]['input'], requests[1]['input'])
        data = json.loads(requests[1]['input'])
        self.assertEqual(data['previous_dialogue_summary'], 'Обсуждаем книгу.')
        self.assertEqual(len(data['available_history']), 2)
        self.assertEqual(set(data), {'previous_dialogue_summary', 'available_history',
                                     'incoming_message_or_burst', 'initial_summary'})
        for body in requests:
            matching = [count for count in counts if count['model'] == body['model']]
            self.assertEqual(len(matching), 3)
            self.assertEqual(sum(count['input'] == body['input'] for count in matching), 1)
            for count in matching:
                for field in ('model', 'instructions', 'reasoning', 'text'):
                    self.assertEqual(count[field], body[field])
                self.assertNotIn('previous_response_id', count)
                self.assertNotIn('conversation', count)
            self.assertEqual(body['max_output_tokens'], 1024)
            self.assertIs(body['store'], False)
            self.assertEqual(body['text']['format']['type'], 'json_schema')
            self.assertEqual(body['reasoning'], {'effort': 'none'})
            self.assertNotIn('previous_response_id', body)


if __name__ == '__main__':
    unittest.main()
