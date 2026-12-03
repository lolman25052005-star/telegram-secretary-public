"""Explicit references cannot be dropped or escape the same-model cost envelope."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from pydantic import BaseModel
from dialog_request import DialogRequest, ContextBudgetUnavailable
from memory_budget import choose_payload


class Answer(BaseModel):
    summary: str


class ReferenceBudgetTests(unittest.IsolatedAsyncioTestCase):
    def client(self, *, bare=100, reference=130, memory=500):
        async def count(**kwargs):
            data = json.loads(kwargs['input'])
            value = bare
            if data.get('owner_supplied_reference'):
                value = reference
            if data['previous_dialogue_summary'] or data['available_history']:
                value = memory
            return SimpleNamespace(input_tokens=value)
        counter = AsyncMock(side_effect=count)
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=counter)))))
        return client, counter

    def request(self, **changes):
        return replace(DialogRequest('Вопрос?', general_context='Предпочитает короткие ответы.',
            person_context='Обсуждаем проект «Север».', summary='Вчера обсуждали сроки.'), **changes)

    async def test_full_references_and_memory_inside_exact_boundary(self):
        client, counter = self.client()
        request = self.request()
        wire, included = await choose_payload(request, 'with-reference', client, Answer,
                                             baseline_instructions='ordinary')
        data = json.loads(wire)
        self.assertEqual(data['owner_supplied_reference'], {
            'general_for_business_replies': request.general_context,
            'specific_to_this_person': request.person_context})
        self.assertTrue(included)
        self.assertEqual(counter.await_count, 2)
        for call in counter.await_args_list:
            value = json.loads(call.kwargs['input'])
            expected = 'with-reference' if value.get('owner_supplied_reference') else 'ordinary'
            self.assertEqual(call.kwargs['instructions'], expected)
            self.assertEqual(call.kwargs['model'], 'gpt-5.6-luna')

    async def test_cannot_discard_general_dialogue_summary_to_fit_references(self):
        client, _ = self.client(memory=501)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(self.request(), '', client, Answer)
        self.assertEqual(error.exception.reason, 'budget_exceeded')

    async def test_references_over_budget_never_return_plain_input(self):
        client, _ = self.client(reference=501, memory=570)
        with self.assertRaises(ContextBudgetUnavailable):
            await choose_payload(self.request(), '', client, Answer)

    async def test_unknown_counts_refuse_explicit_reference_with_fixed_error(self):
        client, counter = self.client()
        counter.side_effect = ValueError('synthetic private transport text')
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(self.request(), '', client, Answer)
        self.assertNotIn('private transport', str(error.exception))

    async def test_context_only_uses_two_counts_no_duplicate_third(self):
        client, counter = self.client()
        wire, included = await choose_payload(self.request(summary=''), '', client, Answer)
        self.assertTrue(included)
        self.assertIn('owner_supplied_reference', json.loads(wire))
        self.assertEqual(counter.await_count, 2)

    async def test_deadline_cancels_both_counts_and_never_retries(self):
        client, counter = self.client()
        cancelled = []
        async def hang(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.append(True)
        counter.side_effect = hang
        with self.assertRaises(ContextBudgetUnavailable):
            await choose_payload(self.request(), '', client, Answer, seconds=.03)
        self.assertEqual(len(cancelled), 2)
        self.assertEqual(counter.await_count, 2)

    def test_payload_reserves_full_references_before_history_and_does_not_promote(self):
        request = self.request(general_context='г'*800, person_context='л'*800,
            history=tuple(('human', 'и'*3000, False) for _ in range(100)))
        value = json.loads(request.payload())
        self.assertEqual(len(value['owner_supplied_reference']['general_for_business_replies']), 800)
        self.assertEqual(len(value['owner_supplied_reference']['specific_to_this_person']), 800)
        self.assertEqual(request.model, 'gpt-5.6-luna')
        content = len(request.text) + 1600 + len(value['previous_dialogue_summary'])
        content += sum(len(x['text']) for x in value['available_history'])
        self.assertLessEqual(content, 12000)

    def test_reference_and_incoming_cannot_be_silently_truncated(self):
        with self.assertRaises(ContextBudgetUnavailable):
            self.request(text='x'*12000).payload()
        for field in ('general_context', 'person_context'):
            for value in ('x'*801, '\ud800', 'a\x00b', 1):
                with self.assertRaises((ValueError, UnicodeError)):
                    self.request(**{field: value})


if __name__ == '__main__':
    unittest.main()
