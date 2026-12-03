"""Presentation data is counted only in the real candidate, not its plain base."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from pydantic import BaseModel
from dialog_request import ContextBudgetUnavailable, DialogRequest, MAX_CONTENT_CHARS
from memory_budget import choose_payload


class Answer(BaseModel):
    summary: str


class RecipientBudgetTests(unittest.IsolatedAsyncioTestCase):
    def request(self):
        return DialogRequest('Вы можете пояснить?', recipient_name='Анна',
            summary='Полная разрешённая сводка', history=(('human','Давай на ты',False),),
            general_context='Общая справка', person_context='Справка этого человека',
            academic_context='Датированная выдержка из разрешённого источника', academic_status='evidence',
            personalization=json.dumps({'parameters':{'address':'vy'}}))

    def client(self, candidate_tokens):
        async def count(**wire):
            data = json.loads(wire['input'])
            if wire['instructions'] == 'plain same-model instructions':
                self.assertEqual(data, {'previous_dialogue_summary':'', 'available_history':[],
                    'incoming_message_or_burst':'Вы можете пояснить?', 'initial_summary':False})
                return SimpleNamespace(input_tokens=100)
            self.assertEqual(wire['instructions'], 'full candidate instructions')
            self.assertEqual(data, json.loads(self.request().payload()))
            return SimpleNamespace(input_tokens=candidate_tokens)
        counter = AsyncMock(side_effect=count)
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=counter)))))
        return client, counter

    async def test_exact_fivefold_counter_wire_excludes_presentation_only_from_plain_base(self):
        request = self.request(); client, counter = self.client(500)
        selected, included = await choose_payload(request, 'full candidate instructions', client, Answer,
            baseline_instructions='plain same-model instructions')
        self.assertTrue(included); self.assertEqual(selected, request.payload())
        self.assertEqual(counter.await_count, 2)
        data = json.loads(selected)
        self.assertEqual(data['approved_recipient_name'], 'Анна')
        self.assertEqual(data['recipient_address'], {'form':'vy','form_basis':'owner_setting'})
        self.assertEqual(data['academic_archive'], request.academic_context)
        self.assertEqual(data['academic_source_status'], {'access_granted':True,'search':'evidence'})
        self.assertEqual(data['owner_supplied_reference'],
                         {'general_for_business_replies':request.general_context,
                          'specific_to_this_person':request.person_context})
        calls = [call.kwargs for call in counter.await_args_list]
        self.assertEqual({call['model'] for call in calls}, {'gpt-5.6-luna'})
        self.assertTrue(all(call['reasoning'] == {'effort':'none'} for call in calls))
        self.assertEqual(calls[0]['text'], calls[1]['text'])
        self.assertTrue(calls[0]['text']['format']['strict'])

    async def test_one_token_above_plain_fivefold_refuses_with_no_contextless_fallback(self):
        client, counter = self.client(501)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(self.request(), 'full candidate instructions', client, Answer,
                baseline_instructions='plain same-model instructions')
        self.assertEqual(error.exception.reason, 'budget_exceeded')
        self.assertEqual(counter.await_count, 2)

    async def test_plain_message_remains_unchanged_without_count_calls(self):
        counter = AsyncMock()
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=counter)))))
        request = DialogRequest('Спасибо')
        payload, included = await choose_payload(request, 'plain same-model instructions', client, Answer)
        self.assertEqual(payload, request.payload()); self.assertTrue(included)
        counter.assert_not_awaited()

    def test_omitted_address_reserves_no_phantom_content_but_default_keeps_it(self):
        tail = '\nВы можете пояснить?'
        request = DialogRequest('x' * (MAX_CONTENT_CHARS-len(tail)) + tail)
        self.assertEqual(request.recipient_address['form'], 'vy')
        with self.assertRaises(ContextBudgetUnavailable): request.payload()
        data = json.loads(request.payload(include_recipient_address=False))
        self.assertNotIn('recipient_address', data)
        self.assertEqual(data['incoming_message_or_burst'], request.text)
        ordinary = DialogRequest('Вы можете пояснить?', recipient_name='Анна')
        self.assertIn('recipient_address', json.loads(ordinary.payload()))
        self.assertIn('approved_recipient_name', json.loads(ordinary.payload()))


if __name__ == '__main__': unittest.main()
