"""Real SDK HTTP serialization: complete references, cost bound and provider scope."""
import json
import unittest

import httpx2
import test_ai_deadline as ai_fixture
import test_memory_budget_wire as budget_fixture
import test_xai_provider as xai_fixture
from dialog_request import DialogRequest, ContextBudgetUnavailable, REFERENCE_INSTRUCTIONS


GENERAL='GENERAL: отвечает кратко и сверяет даты.'
PERSON='PERSON: обсуждается только синтетический проект Север.'


class BusinessReferenceWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=ai_fixture.AIDeadlineTests.asyncSetUp
    install_transport=budget_fixture.MemoryBudgetWireTests.install_transport
    generation=budget_fixture.MemoryBudgetWireTests.generation

    def request(self,**changes):
        return DialogRequest('Новый синтетический вопрос?',general_context=GENERAL,
                             person_context=PERSON,**changes)

    def assert_references(self,payload):
        self.assertEqual(payload['owner_supplied_reference'],{
            'general_for_business_replies':GENERAL,'specific_to_this_person':PERSON})

    async def test_luna_sol_generation_and_counts_include_both_references_and_instruction_cost(self):
        for mode in ('luna','sol'):
            with self.subTest(mode=mode):
                calls=[]
                def handle(request):
                    body=json.loads(request.content);calls.append((request,body))
                    if request.url.path.endswith('/input_tokens'):
                        reference=bool(json.loads(body['input']).get('owner_supplied_reference'))
                        self.assertEqual(REFERENCE_INSTRUCTIONS in body['instructions'],reference)
                        return httpx2.Response(200,json={'object':'response.input_tokens',
                                                        'input_tokens':500 if reference else 100})
                    return self.generation(body)
                self.install_transport(handle)
                await self.ai.analyze_dialog_async(self.request(mode=mode))
                self.assertEqual(len(calls),3)
                generated=calls[-1][1]
                self.assertEqual(generated['model'],'gpt-5.6-'+mode)
                self.assert_references(json.loads(generated['input']))
                self.assertIn(REFERENCE_INSTRUCTIONS,generated['instructions'])
                self.assertNotIn(GENERAL,generated['instructions'])
                self.assertNotIn(PERSON,generated['instructions'])
                for request,body in calls[:2]:
                    self.assertEqual(request.url.path,'/v1/responses/input_tokens')
                    self.assertEqual(body['model'],generated['model'])
                    self.assertEqual(body['text'],generated['text'])
                    self.assertEqual(body['reasoning'],generated['reasoning'])
                    self.assertEqual(request.headers['x-stainless-retry-count'],'0')
                    payload=json.loads(body['input'])
                    if payload.get('owner_supplied_reference'):
                        self.assert_references(payload)
                        self.assertEqual(body['instructions'],generated['instructions'])
                    else:
                        self.assertNotIn(REFERENCE_INSTRUCTIONS,body['instructions'])
                        self.assertEqual(generated['instructions'],body['instructions']+'\n'+REFERENCE_INSTRUCTIONS)

    async def test_one_token_above_context_envelope_raises_context_error_without_generation(self):
        calls=[]
        def handle(request):
            self.assertTrue(request.url.path.endswith('/input_tokens'))
            body=json.loads(request.content);calls.append(body)
            reference=bool(json.loads(body['input']).get('owner_supplied_reference'))
            return httpx2.Response(200,json={'object':'response.input_tokens',
                                            'input_tokens':501 if reference else 100})
        self.install_transport(handle)
        with self.assertRaises(ContextBudgetUnavailable):
            await self.ai.analyze_dialog_async(self.request(summary='Existing synthetic memory.'))
        self.assertEqual(len(calls),2)
        self.assertEqual(sum(REFERENCE_INSTRUCTIONS in body['instructions'] for body in calls),1)

    async def test_half_history_candidate_keeps_both_references_and_full_prior_summary(self):
        calls=[]
        def handle(request):
            body=json.loads(request.content);calls.append((request.url.path,body))
            if request.url.path.endswith('/input_tokens'):
                payload=json.loads(body['input'])
                tokens=100
                if payload.get('owner_supplied_reference'):
                    tokens=501 if len(payload['available_history'])>5 else 500
                return httpx2.Response(200,json={'object':'response.input_tokens','input_tokens':tokens})
            return self.generation(body)
        self.install_transport(handle)
        result=await self.ai.analyze_dialog_async(self.request(summary='Retain previous complete summary.',
            history=tuple(('owner',f'Recent update {i}.',bool(i%2)) for i in range(9))))
        # Baseline, full and half-history counts are mandatory. The newest-only
        # candidate can be cancelled before HTTP once the half-history fits.
        self.assertIn(len(calls),(4,5))
        self.assertEqual([path for path,_ in calls if not path.endswith('/input_tokens')],
                         ['/v1/responses'])
        self.assertEqual(calls[-1][0],'/v1/responses')
        counted_by_size={}
        for path,body in calls[:-1]:
            self.assertEqual(path,'/v1/responses/input_tokens')
            payload=json.loads(body['input']);size=len(payload['available_history'])
            self.assertNotIn(size,counted_by_size)
            counted_by_size[size]=body
            if size:
                self.assert_references(payload)
                self.assertEqual(payload['previous_dialogue_summary'],'Retain previous complete summary.')
            else:
                self.assertNotIn('owner_supplied_reference',payload)
                self.assertEqual(payload['previous_dialogue_summary'],'')
        self.assertTrue({0,9,5}.issubset(counted_by_size))
        self.assertTrue(set(counted_by_size).issubset({0,9,5,1}))
        generated=json.loads(calls[-1][1]['input'])
        self.assert_references(generated)
        self.assertEqual(generated['previous_dialogue_summary'],'Retain previous complete summary.')
        self.assertEqual(generated['available_history'],[
            {'speaker':'owner','text':f'Recent update {i}.','was_voice':bool(i%2)} for i in range(4,9)])
        self.assertEqual(result.dialog_summary,'Only the new synthetic observation.')
        counted=counted_by_size[5]
        for field in ('model','input','instructions','reasoning','text'):
            self.assertEqual(counted[field],calls[-1][1][field])

    async def test_unknown_context_count_surfaces_fixed_context_error_without_retry_or_unreferenced_answer(self):
        calls=[]
        def handle(request):
            calls.append(request)
            self.assertTrue(request.url.path.endswith('/input_tokens'))
            return httpx2.Response(429,json={'error':{'message':'PRIVATE synthetic counter error'}})
        self.install_transport(handle)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await self.ai.analyze_dialog_async(self.request())
        self.assertLessEqual(len(calls),2)
        self.assertNotIn('PRIVATE',str(error.exception))
        self.assertTrue(all(r.headers['x-stainless-retry-count']=='0' for r in calls))


class XaiReferenceWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=xai_fixture.XaiProviderTests.asyncSetUp
    response=xai_fixture.XaiProviderTests.response

    async def test_all_three_xai_styles_receive_complete_references_without_openai_counts(self):
        for style in ('mock','aggressive','aggressive_mock'):
            await self.ai.analyze_dialog_async(DialogRequest('Синтетическая перепалка.',grok_mode=style,
                mode='sol',general_context=GENERAL,person_context=PERSON))
            sent=self.requests[-1]
            body=json.loads(sent.content)
            self.assertEqual(str(sent.url),'https://api.x.ai/v1/responses')
            self.assertEqual(body['model'],'grok-4.20-0309-non-reasoning')
            self.assertIn('Активный режим '+style.upper()+' ',body['instructions'])
            self.assertIn(REFERENCE_INSTRUCTIONS,body['instructions'])
            self.assertEqual(json.loads(body['input'])['owner_supplied_reference'],{
                'general_for_business_replies':GENERAL,'specific_to_this_person':PERSON})
            self.assertNotIn('reasoning',body)
            self.assertEqual(sent.headers['Authorization'],'Bearer '+xai_fixture.SYNTHETIC_KEY)
        self.assertEqual(len(self.requests),3)
        self.assertEqual(self.openai_requests,[])
        self.assertEqual(self.openai_factory_calls,[])

    async def test_xai_reference_failure_never_falls_back_to_openai_or_contextless_request(self):
        async def unavailable(request):
            return httpx2.Response(503,json={'error':{'message':'PRIVATE synthetic xAI error'}})
        self.handle_override=unavailable
        with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
            await self.ai.analyze_dialog_async(DialogRequest('Синтетическая перепалка.',
                grok_mode='aggressive',general_context=GENERAL,person_context=PERSON))
        self.assertEqual(len(self.requests),1)
        self.assertEqual(self.openai_requests,[])
        self.assertEqual(self.openai_factory_calls,[])
        self.assertNotIn('PRIVATE',str(error.exception))


if __name__=='__main__':
    unittest.main()
