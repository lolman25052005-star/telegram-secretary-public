"""Real SDK wire regression; deterministic count replies, never a paid API call.

Mock token counts test the admission boundary, not real text tokenization/cost.
"""
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx2
from pydantic import BaseModel
import test_ai_deadline as ai_fixture
import test_memory_budget_wire as budget_fixture
from test_model_context_contract import response_body
from dialog_request import DialogRequest, ContextBudgetUnavailable, MODELS, REFERENCE_INSTRUCTIONS
from dialog_memory import DialogKey
from personalization import (AUTHORITY_DEFAULTS, PARAMETER_DEFAULTS, Policy,
                             OWNER_ACTIONS, policy_prompt_data)
from personalization_runtime import PersonalizedRuntimeMixin
from private_reply_policy import PRIVATE_REPLY_INSTRUCTIONS


def policy_data(marker='ALPHA', style='friendly'):
    policy=Policy(DialogKey(1,'fixture-connection',2),0,0,True,style,
        dict(PARAMETER_DEFAULTS),dict(AUTHORITY_DEFAULTS),'off',None,{})
    return policy_prompt_data(policy,[{'style':style,'text':marker+'_EXAMPLE',
        'approved':1,'category':'desired','scope':'dialogue','source':'owner'}])


class PersonalizationBudgetWireTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ai_fixture.AIDeadlineTests.asyncSetUp
    install_transport = budget_fixture.MemoryBudgetWireTests.install_transport

    def request(self, marker='ALPHA', **changes):
        # Budget boundary tests fix a model; semantic AUTO escalation has its
        # separate two-model wire tests and must not obscure this boundary.
        changes.setdefault('mode', 'luna')
        return DialogRequest('Current synthetic question.',
            general_context=marker+'_GENERAL', person_context=marker+'_PERSON',
            privacy_facts=((marker+'_LABEL', marker+'_PERMITTED_FACT'),),
            stealth=True, custom_style=marker+'_CUSTOM_STYLE',
            personalization=json.dumps(policy_data(marker), ensure_ascii=False), **changes)

    def generation(self, body):
        result={**self.data, 'dialog_summary':'New synthetic summary.'}
        if 'semantic_decision' in body['text']['format']['schema']['properties']:
            result['semantic_decision']=dict(task='scheduling',action='confirm_time',
                suggested_style='organizer',business_topic=True,serious_topic=False,
                stop_requested=False,verification_required=False,verification='not_needed',
                requires_owner_decision=True)
        return httpx2.Response(200,json=response_body(body['model'],json.dumps(result)))

    def transport(self, counter):
        calls=[]
        def handle(request):
            body=json.loads(request.content);calls.append((request,body))
            if request.url.path.endswith('/input_tokens'):
                return httpx2.Response(200,json={'object':'response.input_tokens',
                    'input_tokens':counter(body,json.loads(body['input']))})
            return self.generation(body)
        self.install_transport(handle)
        self.last_calls=calls
        return calls

    def assert_full_context(self, body, marker='ALPHA'):
        data=json.loads(body['input'])
        self.assertEqual(data['owner_supplied_reference'],{
            'general_for_business_replies':marker+'_GENERAL',
            'specific_to_this_person':marker+'_PERSON'})
        self.assertEqual(data['permitted_owner_facts'],[
            {'label':marker+'_LABEL','text':marker+'_PERMITTED_FACT'}])
        self.assertEqual(data['owner_reply_style'],marker+'_CUSTOM_STYLE')
        self.assertEqual(data['personalization'],policy_data(marker))
        self.assertIn(REFERENCE_INSTRUCTIONS,body['instructions'])
        self.assertIn(PRIVATE_REPLY_INSTRUCTIONS,body['instructions'])
        self.assertEqual(data['personalization']['authority'],{'ordinary_reply':True,'propose_walk':True})
        for action in OWNER_ACTIONS:self.assertNotIn(action,data['personalization']['authority'])
        self.assertNotIn(marker,body['instructions'])

    async def test_same_model_boundary_counts_whole_policy_private_footer_and_exact_generated_wire(self):
        for mode in ('luna','sol'):
            with self.subTest(mode=mode):
                calls=self.transport(lambda _body,data:500 if 'personalization' in data else 100)
                await self.ai.analyze_dialog_async(self.request(mode=mode))
                self.assertEqual(len(calls),3)
                generated=calls[-1][1];self.assert_full_context(generated)
                self.assertEqual(generated['model'],MODELS[mode]);self.assertIs(generated['store'],False)
                candidate=next(body for req,body in calls[:-1] if 'personalization' in json.loads(body['input']))
                for field in ('model','input','instructions','reasoning','text'):
                    self.assertEqual(candidate[field],generated[field],field)
                baseline=next(body for req,body in calls[:-1] if 'personalization' not in json.loads(body['input']))
                self.assertEqual(baseline['model'],generated['model'])
                self.assertNotIn(PRIVATE_REPLY_INSTRUCTIONS,baseline['instructions'])
                self.assertNotIn(REFERENCE_INSTRUCTIONS,baseline['instructions'])
                self.assertNotIn('ALPHA',baseline['input'])
                self.assertTrue(all(req.headers['x-stainless-retry-count']=='0' for req,_ in calls))
                self.assertNotIn('previous_response_id',generated)

    async def test_baseline_schema_is_the_real_plain_request_not_inflated_personalized_schema(self):
        calls=self.transport(lambda _body,_data:100)
        stamp=self.ai.datetime.now(self.ai.MOSCOW)
        with patch.object(self.ai,'datetime',wraps=self.ai.datetime) as clock:
            clock.now.return_value=stamp
            await self.ai.analyze_dialog_async(DialogRequest('Current synthetic question.',mode='luna'))
            plain=calls[-1][1]
            calls.clear()
            await self.ai.analyze_dialog_async(self.request(mode='luna'))
        baseline=next(body for req,body in calls if req.url.path.endswith('/input_tokens')
                      and 'personalization' not in json.loads(body['input']))
        for field in ('model','input','instructions','reasoning','text'):
            self.assertEqual(baseline[field],plain[field],field)
        self.assertNotIn('semantic_decision',baseline['text']['format']['schema']['properties'])

    async def test_one_over_budget_never_generates_with_partially_discarded_explicit_context(self):
        calls=self.transport(lambda _body,data:501 if 'personalization' in data else 100)
        with self.assertRaises(ContextBudgetUnavailable):
            await self.ai.analyze_dialog_async(self.request(summary='Old summary.',
                history=(('owner','Last owner message.',True),)))
        self.assertEqual(len(calls),2)
        for req,body in calls:
            self.assertTrue(req.url.path.endswith('/input_tokens'))
            if 'personalization' in json.loads(body['input']):self.assert_full_context(body)

    async def test_shorter_recent_tail_preserves_summary_policy_and_all_explicit_context(self):
        def count(_body,data):
            if 'personalization' not in data:return 100
            return 501 if len(data['available_history'])>1 else 500
        calls=self.transport(count)
        old='Keep previous complete reference.'
        result=await self.ai.analyze_dialog_async(self.request(summary=old,
            history=tuple(('owner',f'Recent voice transcript {i}.',True) for i in range(10))))
        generated=calls[-1][1];self.assert_full_context(generated)
        self.assertEqual(json.loads(generated['input'])['available_history'],[
            {'speaker':'owner','text':'Recent voice transcript 9.','was_voice':True}])
        self.assertEqual(json.loads(generated['input'])['previous_dialogue_summary'],old)
        self.assertEqual(result.dialog_summary,'New synthetic summary.')
        self.assertEqual(len(calls),5)

    async def test_unknown_or_invalid_counts_do_not_authorize_contextless_answer_or_retry(self):
        for bad in (True,0,-1,None,'100',100.0,1000000):
            with self.subTest(bad=bad):
                calls=self.transport(lambda _body,data:bad if 'personalization' in data else 100)
                with self.assertRaises(ContextBudgetUnavailable):
                    await self.ai.analyze_dialog_async(self.request())
                self.assertEqual(len(calls),2)
                self.assertTrue(all(req.url.path.endswith('/input_tokens') for req,_ in calls))

    async def test_wire_context_is_isolated_across_sequential_people_without_provider_state(self):
        calls=self.transport(lambda _body,_data:100)
        for marker in ('ALPHA','BRAVO'):
            await self.ai.analyze_dialog_async(self.request(marker))
        generated=[body for req,body in calls if req.url.path=='/v1/responses']
        self.assertEqual(len(generated),2)
        for body,marker,other in ((generated[0],'ALPHA','BRAVO'),(generated[1],'BRAVO','ALPHA')):
            self.assert_full_context(body,marker)
            self.assertNotIn(other,json.dumps(body))
            self.assertNotIn('conversation',body);self.assertNotIn('previous_response_id',body)

    async def test_content_cap_refuses_whole_request_before_any_provider_call(self):
        calls=self.transport(lambda _body,_data:100)
        request=replace(self.request(),text='x'*11999)
        with self.assertRaises(ContextBudgetUnavailable):
            await self.ai.analyze_dialog_async(request)
        self.assertEqual(calls,[])

    async def test_personalization_alone_still_uses_budget_counter(self):
        calls=self.transport(lambda _body,data:501 if 'personalization' in data else 100)
        request=DialogRequest('Hi',personalization=json.dumps(policy_data()))
        with self.assertRaises(ContextBudgetUnavailable):
            await self.ai.analyze_dialog_async(request)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(req.url.path.endswith('/input_tokens') for req,_ in calls))

    async def test_personalized_scope_does_not_inherit_legacy_fixed_tone(self):
        calls=self.transport(lambda _body,_data:100)
        with patch('dialog_request.dialogue_instructions',return_value='LEGACY_FIXED_TONE_SENTINEL'):
            await self.ai.analyze_dialog_async(self.request())
        baseline=next(body for req,body in calls if req.url.path.endswith('/input_tokens')
                      and 'personalization' not in json.loads(body['input']))
        self.assertIn('LEGACY_FIXED_TONE_SENTINEL',baseline['instructions'])
        generated=calls[-1][1]
        self.assertNotIn('LEGACY_FIXED_TONE_SENTINEL',generated['instructions'])
        self.assertIn(self.ai.PERSONALIZED_SCOPE_INSTRUCTIONS,generated['instructions'])
        schema=generated['text']['format']['schema']
        self.assertIn('semantic_decision',schema['required'])
        semantic=schema['$defs']['ReplySemantics']
        for field in ('action','requires_owner_decision','verification_required','verification',
                      'serious_topic','business_topic','stop_requested'):
            self.assertIn(field,semantic['required'])
        self.assertEqual(json.loads(generated['input'])['personalization']['authority'],
                         {'ordinary_reply':True,'propose_walk':True})

    async def test_signature_only_uses_compact_honesty_without_empty_fact_boilerplate(self):
        calls=self.transport(lambda _body,_data:100)
        await self.ai.analyze_dialog_async(DialogRequest('Current question.',stealth=True,
            personalization=json.dumps(policy_data())))
        generated=calls[-1][1]
        self.assertIn(self.ai.STEALTH_ONLY_INSTRUCTIONS,generated['instructions'])
        self.assertNotIn(PRIVATE_REPLY_INSTRUCTIONS,generated['instructions'])
        self.assertNotIn('permitted_owner_facts',json.loads(generated['input']))

    async def test_custom_style_without_facts_keeps_full_privacy_instructions(self):
        calls=self.transport(lambda _body,_data:100)
        await self.ai.analyze_dialog_async(DialogRequest('Current question.',stealth=True,
            custom_style='SYNTHETIC_OWNER_STYLE',personalization=json.dumps(policy_data())))
        self.assertIn(PRIVATE_REPLY_INSTRUCTIONS,calls[-1][1]['instructions'])

    async def test_compact_schema_removes_only_display_titles_and_keeps_validation(self):
        original=BaseModel.model_json_schema.__func__(self.ai.PersonalizedAnalysis)
        compact=self.ai.PersonalizedAnalysis.model_json_schema()
        def without_titles(value):
            if isinstance(value,dict):return {key:without_titles(item) for key,item in value.items()
                if not(key=='title' and isinstance(item,str))}
            if isinstance(value,list):return [without_titles(item) for item in value]
            return value
        self.assertEqual(compact,without_titles(original))
        self.assertLess(len(json.dumps(compact)),len(json.dumps(original)))
        self.assertEqual(compact['properties']['importance']['minimum'],0)
        self.assertEqual(compact['properties']['importance']['maximum'],10)
        self.assertEqual(compact['properties']['dialog_summary']['maxLength'],1200)
        self.assertEqual(self.ai.DialogAnalysis.model_json_schema()['title'],'DialogAnalysis')


class PersonalizationRoutingBoundaryTests(unittest.TestCase):
    def test_sparse_policy_parameters_round_trip_and_never_compress_mutable_authority(self):
        params=dict(PARAMETER_DEFAULTS,warmth=3,profanity=2,address='vy')
        authority=dict(AUTHORITY_DEFAULTS,ordinary_reply=False,propose_walk=False)
        policy=Policy(DialogKey(1,'fixture-connection',2),0,0,True,'friendly',
            params,authority,'off',None,{})
        compact=policy_prompt_data(policy)
        self.assertEqual({**PARAMETER_DEFAULTS,**compact['parameters']},params)
        self.assertEqual(compact['parameters'],{'warmth':3,'profanity':2,'address':'vy'})
        self.assertEqual(compact['authority'],{'ordinary_reply':False,'propose_walk':False})
        for action in OWNER_ACTIONS:self.assertEqual(policy.authority[action],'owner_confirmation')

    def test_actual_stealth_chooses_sol_but_footer_hiding_does_not(self):
        runtime=PersonalizedRuntimeMixin()
        request=DialogRequest('Synthetic short message.')
        actual=runtime._personal_request(request,None,None,SimpleNamespace(stealth=True))
        self.assertEqual(actual.model,MODELS['sol'])
        policy=SimpleNamespace(enabled=False,global_stealth=False,signature_enabled=False)
        footer_only=runtime._personal_request(request,None,policy,None)
        self.assertEqual(footer_only.model,MODELS['luna']);self.assertTrue(footer_only.stealth)
        disabled=runtime._personal_request(request,None,SimpleNamespace(enabled=False,
            global_stealth=True,signature_enabled=True),None)
        self.assertEqual(disabled.model,MODELS['luna'])
        policy=Policy(DialogKey(1,'fixture-connection',2),0,0,True,'auto',
            dict(PARAMETER_DEFAULTS),dict(AUTHORITY_DEFAULTS),'off',None,{},global_stealth=True,
            stealth_model='sol')
        runtime.personalization=SimpleNamespace(examples=lambda key,style: (),policy_current=lambda value:value==policy)
        explicit=runtime._personal_request(request,SimpleNamespace(style='normal',key=policy.key),policy,None)
        self.assertEqual(explicit.model,MODELS['sol'])


if __name__=='__main__':
    unittest.main()
