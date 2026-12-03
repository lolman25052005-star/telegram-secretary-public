"""Person memory remains complete and counted; no provider or real archive."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from pydantic import BaseModel
from dialog_request import DialogRequest, ContextBudgetUnavailable
from memory_budget import choose_payload


class Answer(BaseModel):
    summary: str


class PersonMemoryBudgetTests(unittest.IsolatedAsyncioTestCase):
    def client(self, oversized=False):
        async def count(**kwargs):
            data = json.loads(kwargs['input'])
            if 'person_memory' not in data:
                return SimpleNamespace(input_tokens=100)
            return SimpleNamespace(input_tokens=501 if oversized or len(data['available_history']) > 1 else 500)
        counter = AsyncMock(side_effect=count)
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=counter)))))
        return client, counter

    async def test_budget_reduces_tail_but_never_drops_person_sources(self):
        profile = {'kind': 'synthetic', 'statements': [{'quote': 'Я учусь на третьем курсе', 'id': 17}]}
        client, counter = self.client()
        request = DialogRequest('Как дела?', person_profile=json.dumps(profile, ensure_ascii=False),
            history=tuple(('human', f'Сообщение {i}', False) for i in range(50)))
        wire, included = await choose_payload(request, 'person rules', client, Answer)
        self.assertTrue(included)
        data = json.loads(wire)
        self.assertEqual(data['person_memory'], profile)
        self.assertEqual(len(data['available_history']), 1)
        counted = [json.loads(call.kwargs['input']) for call in counter.await_args_list]
        self.assertNotIn('person_memory', counted[0])
        self.assertTrue(all(item['person_memory'] == profile for item in counted[1:]))

    async def test_too_large_profile_has_no_contextless_fallback(self):
        client, _ = self.client(oversized=True)
        with self.assertRaises(ContextBudgetUnavailable):
            await choose_payload(DialogRequest('Вопрос', person_profile='{"fact":"synthetic"}'), '', client, Answer)

    def test_person_memory_is_bounded_structured_and_never_silently_clipped(self):
        for value in ('[]', '{broken', '{"a":"' + 'x' * 3000 + '"}', '\x00'):
            with self.subTest(value=value[:20]), self.assertRaises(ValueError):
                DialogRequest('Вопрос', person_profile=value)
        request = DialogRequest('x' * 11000, person_profile=json.dumps({'fact': 'y' * 2000}))
        with self.assertRaises(ContextBudgetUnavailable):
            request.payload()


if __name__ == '__main__':
    unittest.main()
