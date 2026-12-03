import json
import unittest

import httpx2
import test_personalization_budget_wire as fixtures
from test_model_context_contract import response_body


class ImageWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.PersonalizationBudgetWireTests.asyncSetUp
    install_transport = fixtures.PersonalizationBudgetWireTests.install_transport

    async def test_valid_maximum_description_survives_downstream_validation(self):
        calls = []
        def handle(request):
            body = json.loads(request.content)
            calls.append(body)
            result = {'description': 'a' * 1000, 'text': 'b' * 2000}
            return httpx2.Response(200, json=response_body(body['model'], json.dumps(result)))
        self.install_transport(handle)
        result = await self.ai.describe_image(b'\xff\xd8\xff\xd9')
        self.assertEqual(len(result.description) + len(result.text), 3000)
        self.assertEqual(len(calls), 1)
        body = calls[0]
        self.assertEqual(body['model'], 'gpt-5.6-luna')
        self.assertFalse(body['store'])
        self.assertEqual(body['input'][0]['content'][0]['type'], 'input_image')
        self.assertNotIn('owner_supplied_reference', json.dumps(body))

    async def test_image_provider_failure_is_not_retried(self):
        calls = []
        def handle(request):
            calls.append(request)
            return httpx2.Response(503, json={'error': {'message': 'synthetic', 'type': 'server_error'}})
        self.install_transport(handle)
        with self.assertRaises(Exception):
            await self.ai.describe_image(b'\xff\xd8\xff\xd9')
        self.assertEqual(len(calls), 1)
