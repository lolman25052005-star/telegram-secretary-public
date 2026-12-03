"""Synthetic Anthropic transport and durable budget; no configuration or network."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock
import httpx
from pydantic import BaseModel, Field
from claude_budget import ClaudeBudget, ClaudeBudgetError, parse_usage
from claude_provider import ClaudeHTTP, ClaudeUnavailable, build_request
from provider_clients import uses_claude, AsyncOpenAI


class Answer(BaseModel):
    score: int = Field(ge=0, le=10)
    answer: str = Field(min_length=1, max_length=40)


def usage(**changes):
    return dict(input_tokens=100, output_tokens=20, cache_read_input_tokens=0,
                cache_creation_input_tokens=0, service_tier='standard', inference_geo='global', **changes)


def response(text='{"score":4,"answer":"Synthetic answer"}', **changes):
    body = dict(id='msg_offline', type='message', role='assistant', model='claude-sonnet-5-5',
                content=[{'type':'text','text':text}], stop_reason='end_turn', usage=usage())
    body.update(changes)
    return body


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'budget.sqlite'
        self.budget = ClaudeBudget(self.path, environ={})

    def test_unlimited_text_keeps_precision_and_ledger_without_ceiling(self):
        budget = ClaudeBudget(self.path, environ={'SECRETARY_UNLIMITED_TEXT_BUDGET':'1',
            'SECRETARY_CLAUDE_LIMIT_USD':'0.01'})
        model = 'claude-fable-5-1'
        key = budget.reserve(model, 8192)
        billed = parse_usage(model, {'input_tokens':1000, 'output_tokens':100,
            'cache_read_input_tokens':1000, 'cache_creation_input_tokens':1500,
            'cache_creation':{'ephemeral_5m_input_tokens':1000, 'ephemeral_1h_input_tokens':500}})
        self.assertEqual(billed.cost_nano, 37_750_000)
        budget.settle(key, billed)
        view = budget.snapshot()
        self.assertEqual(view['spent_usd'], .03775)
        self.assertFalse(view['hard_limit'])
        self.assertIsNone(view['limit_usd'])
        self.assertIsNone(view['remaining_usd'])

    def test_unlimited_context_preserves_relevant_tail_without_counting_or_losing_context(self):
        from dialog_request import DialogRequest
        from memory_budget import choose_payload
        request = DialogRequest('Синтетический вопрос', history=(('human','Синтетическая тема',False),))
        with patch.dict(os.environ, {'SECRETARY_UNLIMITED_TEXT_BUDGET':'1'}):
            payload, used = asyncio.run(choose_payload(request, 'Synthetic', None, Answer))
        self.assertTrue(used)
        self.assertIn('Синтетическая тема', payload)

    def test_prices_include_all_cache_classes_once(self):
        data = {'input_tokens':1000,'output_tokens':1000,'cache_read_input_tokens':4000,
                'cache_creation_input_tokens':1500,
                'cache_creation':{'ephemeral_5m_input_tokens':1000,'ephemeral_1h_input_tokens':500}}
        result = parse_usage('claude-sonnet-5-5', data)
        self.assertEqual(result.input_tokens, 6500)
        self.assertEqual(result.cost_nano, 16_900_000)

    def test_long_haiku_rate_depends_on_total_with_cache(self):
        data = {'input_tokens':1,'output_tokens':10,'cache_read_input_tokens':100000}
        self.assertEqual(parse_usage('claude-haiku-5-5',data).cost_nano,5_025_500)

    def test_unknown_prices_ttls_tools_and_nonstandard_tiers_fail_closed(self):
        for model, data in [('other',usage()),('claude-sonnet-5-5',{'input_tokens':10,'output_tokens':1,'cache_creation_input_tokens':5}),
                            ('claude-sonnet-5-5',{**usage(),'server_tool_use':{'web_search_requests':1}}),
                            ('claude-sonnet-5-5',{**usage(),'inference_geo':'us'}),
                            ('claude-sonnet-5-5',{**usage(),'service_tier':'priority'}),
                            ('claude-sonnet-5-5',{**usage(),'speed':'fast'}),
                            ('claude-sonnet-5-5',{**usage(),'input_tokens':True})]:
            with self.subTest(model=model,data=data), self.assertRaises(ClaudeBudgetError):
                parse_usage(model,data)

    def test_concurrent_admission_does_not_overspend(self):
        def reserve(_):
            b = ClaudeBudget(self.path,environ={'SECRETARY_CLAUDE_BASE_USD':'1','SECRETARY_CLAUDE_LIMIT_USD':'3'})
            try:
                return b.reserve('claude-sonnet-5-5',1024)
            except ClaudeBudgetError:
                return None
        with ThreadPoolExecutor(max_workers=8) as pool:
            keys = list(pool.map(reserve,range(8)))
        self.assertEqual(sum(key is not None for key in keys),1)
        self.assertGreater(self.budget.snapshot()['reserved_usd'],2.5)

    def test_settle_releases_unused_reserve_once(self):
        key = self.budget.reserve('claude-sonnet-5-5',1024)
        amount = parse_usage('claude-sonnet-5-5',usage())
        self.budget.settle(key,amount)
        self.budget.settle(key,amount)
        snap = self.budget.snapshot()
        self.assertEqual(snap['reserved_usd'],0)
        self.assertEqual(snap['spent_usd'],.0004)

    def test_uncertain_holds_survive_restart_and_month_boundary(self):
        before = ClaudeBudget(self.path,environ={},now=lambda:datetime(2026,10,31,tzinfo=timezone.utc))
        key = before.reserve('claude-sonnet-5-5',1024)
        before.uncertain(key)
        after = ClaudeBudget(self.path,environ={},now=lambda:datetime(2026,11,1,tzinfo=timezone.utc))
        self.assertEqual(before.snapshot()['reserved_usd'],after.snapshot()['reserved_usd'])
        self.assertEqual(after.snapshot()['unresolved_calls'],1)

    def test_bad_config_and_missing_ledger_fail_before_admission(self):
        for env in [{'SECRETARY_CLAUDE_BASE_USD':'150'}, {'SECRETARY_CLAUDE_LIMIT_USD':'NaN'},
                    {'SECRETARY_CLAUDE_BASE_USD':'-1'}]:
            with self.assertRaises(ClaudeBudgetError):
                ClaudeBudget(self.path,environ=env)
        with self.assertRaises(ClaudeBudgetError):
            ClaudeBudget(self.path/'missing',environ={}).reserve('claude-sonnet-5-5',1024)


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.budget = ClaudeBudget(Path(self.temp.name)/'budget.sqlite',environ={})
        self.storage = patch('storage.DB_PATH', self.budget.path)
        self.storage.start()
        self.addCleanup(self.storage.stop)
        self.secret = patch('claude_provider.read_secret',return_value='offline-synthetic-placeholder')
        self.secret.start()
        self.addCleanup(self.secret.stop)
        self.environment = patch.dict('os.environ', {'SECRETARY_TEXT_PROVIDER':'claude',
            'ANTHROPIC_WORKSPACE_ID':'',
            'SECRETARY_CLAUDE_DEFAULT_MODEL':'claude-sonnet-5-5',
            'SECRETARY_CLAUDE_COMPLEX_MODEL':'claude-opus-5-5', 'SECRETARY_CLAUDE_CACHE_TTL':'5m'})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.args = dict(model='gpt-5.6-luna',instructions='Synthetic system',input='Synthetic message',
                         text_format=Answer,max_output_tokens=1024,store=False,reasoning={'effort':'none'})

    async def test_unlimited_scoped_history_reaches_claude_in_one_request_even_with_long_emoji(self):
        from dialog_request import DialogRequest
        from memory_budget import choose_payload
        rows = tuple((('human','owner','assistant')[i % 3], f'row {i} ' + '🐈' * 1400, i % 2 == 0)
                     for i in range(70))
        calls = []
        async def handler(request):
            calls.append(json.loads(request.content))
            return httpx.Response(200, json=response())
        provider = ClaudeHTTP(async_transport=httpx.MockTransport(handler), budget=self.budget)
        dialogue = DialogRequest('Current question', history=rows, scoped_recent_history=True, stealth=True)
        with patch.dict(os.environ, {'SECRETARY_UNLIMITED_TEXT_BUDGET':'1'}):
            payload, used = await choose_payload(dialogue, 'Synthetic system', None, Answer)
            await provider.agenerate(**dict(self.args, input=payload))
        self.assertTrue(used)
        self.assertEqual(len(calls), 1)
        data = json.loads(calls[0]['messages'][0]['content'][0]['text'])
        self.assertEqual(data['reply_mode'], 'stealth')
        self.assertEqual(len(data['available_history']), 70)
        for i, row in enumerate(data['available_history']):
            self.assertEqual((row['speaker'],row['was_voice']), (rows[i][0], rows[i][2]))
            self.assertTrue(row['text'].startswith(f'row {i} '))
            if i == 67:
                self.assertEqual(row['text'], rows[i][1])
            else:
                self.assertTrue(row['partial_source'])
                self.assertTrue(row['text_end'].endswith('🐈'))

    def test_study_guide_schema_keeps_required_application_field_title(self):
        from claude_provider import build_request
        from study_guide import StudyGuide
        wire, _, _ = build_request(dict(self.args, text_format=StudyGuide))
        schema = wire['output_config']['format']['schema']
        self.assertIn('title', schema['properties'])
        self.assertEqual(set(schema['required']), set(schema['properties']))
        self.assertNotIn('maxLength', schema['properties']['title'])

    async def test_real_httpx_mock_sends_native_schema_and_validates_original_constraints(self):
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(200,json=response())
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        result=await provider.agenerate(**self.args)
        self.assertIsInstance(result.output_parsed,Answer)
        self.assertEqual(result.output_parsed.score,4)
        self.assertEqual(len(calls),1)
        wire=json.loads(calls[0].content)
        self.assertEqual(wire['model'],'claude-sonnet-5-5')
        self.assertEqual(wire['output_config']['effort'],'low')
        self.assertEqual(wire['service_tier'],'standard_only')
        self.assertEqual(wire['inference_geo'],'global')
        self.assertNotIn('speed',wire)
        self.assertNotIn('minimum',wire['output_config']['format']['schema']['properties']['score'])
        self.assertIn('minimum',wire['output_config']['format']['schema']['properties']['score']['description'])
        self.assertNotIn('tools',wire)
        self.assertEqual(calls[0].headers['anthropic-version'],'2026-10-21')
        self.assertNotIn('anthropic-workspace-id',calls[0].headers)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)

    async def test_optional_workspace_header_is_used_for_count_and_generation(self):
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(200,json=({'input_tokens':100}
                if request.url.path.endswith('/count_tokens') else response()))
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        workspace='wrkspc_01JwQvzr7rXLA5AGx3HKfFUJ'
        with patch.dict('os.environ',{'ANTHROPIC_WORKSPACE_ID':workspace}):
            await provider.acount(**self.args)
            await provider.agenerate(**self.args)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(call.headers['anthropic-workspace-id']==workspace for call in calls))
        self.assertTrue(all(call.headers['Authorization']=='Bearer offline-synthetic-placeholder' for call in calls))
        self.assertAlmostEqual(self.budget.snapshot()['spent_usd'],.0004)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)

    async def test_malformed_workspace_fails_before_http_or_budget_reservation(self):
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(200,json=response())
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        for workspace in (' ', 'wrkspc_', 'wrong_prefix', 'wrkspc_abc\r\nX-Custom: injected',
                          'wrkspc_a\x00b', 'wrkspc_пример', 'wrkspc_'+('x'*122)):
            with self.subTest(workspace=repr(workspace)), patch('claude_provider.os.environ',
                    {**os.environ,'ANTHROPIC_WORKSPACE_ID':workspace}):
                with self.assertRaisesRegex(ClaudeUnavailable,'workspace configuration'):
                    await provider.agenerate(**self.args)
                with self.assertRaises(ClaudeUnavailable):
                    await provider.acount(**self.args)
        self.assertFalse(calls)
        self.assertEqual(self.budget.snapshot()['spent_usd'],0)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)
        with self.assertRaises(ClaudeUnavailable):
            build_request({**self.args,'extra_headers':{'anthropic-workspace-id':'wrkspc_other'}})

    async def test_refusal_truncation_and_invalid_schema_are_paid_but_never_delivered(self):
        cases=[response(stop_reason='refusal'),response(stop_reason='max_tokens'),
               response('{"score":55,"answer":"bad"}'),response('{"score":"4","answer":"bad"}'),
               response(content=[{'type':'tool_use','name':'send_message','input':{}}])]
        for body in cases:
            async def handler(request):return httpx.Response(200,json=body)
            provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
            with self.assertRaises(ClaudeUnavailable):await provider.agenerate(**self.args)
        self.assertAlmostEqual(self.budget.snapshot()['spent_usd'],.002)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)

    async def test_failure_never_retries_or_releases_uncertain_cost(self):
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(429,json={'error':{'message':'private-provider-data'}})
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        with self.assertRaises(ClaudeUnavailable) as exc:await provider.agenerate(**self.args)
        self.assertEqual(len(calls),1)
        self.assertNotIn('private-provider-data',str(exc.exception))
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],1)

    async def test_cancellation_retains_hold_and_propagates(self):
        started=asyncio.Event()
        async def handler(request):
            started.set()
            await asyncio.Future()
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        task=asyncio.create_task(provider.agenerate(**self.args))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],1)

    async def test_count_endpoint_preserves_full_input_schema_without_paid_generation(self):
        calls=[]
        async def handler(request):
            calls.append(request)
            return httpx.Response(200,json={'input_tokens':423})
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        count=await provider.acount(**self.args)
        self.assertEqual(count.input_tokens,423)
        self.assertEqual(calls[0].url.path,'/v1/messages/count_tokens')
        self.assertNotIn('max_tokens',json.loads(calls[0].content))
        self.assertEqual(self.budget.snapshot()['spent_usd'],0)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)

    async def test_budget_denial_makes_no_network_call(self):
        self.budget=ClaudeBudget(self.budget.path,environ={'SECRETARY_CLAUDE_BASE_USD':'1','SECRETARY_CLAUDE_LIMIT_USD':'2'})
        handler=Mock()
        provider=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
        with self.assertRaisesRegex(ClaudeBudgetError,'claude_monthly_limit'):
            await provider.agenerate(**self.args)
        handler.assert_not_called()

    def test_unsupported_input_and_model_fail_before_transport(self):
        for overrides in [{'model':'unknown'}, {'tools':[{'type':'web_search'}]},
                          {'input':[{'role':'assistant','content':'prefill'}]},
                          {'previous_response_id':'private-id'}, {'input':'x'*260000}]:
            with self.subTest(overrides=overrides), self.assertRaises(ClaudeUnavailable):
                build_request({**self.args,**overrides})

    def test_visual_video_and_asr_remain_on_existing_sdk(self):
        with patch('abuse_limits.has_video_budget',return_value=False):
            self.assertTrue(uses_claude({'input':'text'}))
            self.assertFalse(uses_claude({'input':[{'role':'user','content':[{'type':'input_image','image_url':'data:offline'}]}]}))
        with patch('abuse_limits.has_video_budget',return_value=True):
            self.assertFalse(uses_claude({'input':'reply to video'}))
        sdk=Mock()
        with patch('openai.AsyncOpenAI',return_value=sdk):
            wrapped=AsyncOpenAI(api_key='offline-synthetic-placeholder')
        self.assertIs(wrapped.audio,sdk.audio)

    def test_sync_provider_uses_identical_budget_and_validation(self):
        provider=ClaudeHTTP(transport=httpx.MockTransport(lambda request:httpx.Response(200,json=response())),budget=self.budget)
        result=provider.generate(**self.args)
        self.assertEqual(result.output_parsed.score,4)
        self.assertEqual(self.budget.snapshot()['spent_usd'],.0004)

    async def test_standard_generation_accepts_models_that_reject_any_speed_parameter(self):
        calls=[]
        def handler(request):
            calls.append(request)
            wire=json.loads(request.content)
            # Native Sonnet rejected the explicit default with HTTP400; token
            # counting alone did not exercise this generation-only field.
            if 'speed' in wire:
                return httpx.Response(400,json={'type':'error','error':{
                    'type':'invalid_request_error','message':'speed is unsupported'}})
            return httpx.Response(200,json=response(model=wire['model'],usage=usage(speed='standard')))
        for model in ('claude-sonnet-5-5','claude-haiku-5-5','claude-opus-5-5'):
            with self.subTest(model=model):
                args={**self.args,'model':model}
                sync=ClaudeHTTP(transport=httpx.MockTransport(handler),budget=self.budget)
                asynchronous=ClaudeHTTP(async_transport=httpx.MockTransport(handler),budget=self.budget)
                self.assertEqual(sync.generate(**args).output_parsed.score,4)
                self.assertEqual((await asynchronous.agenerate(**args)).output_parsed.score,4)
        self.assertEqual(len(calls),6)
        self.assertEqual(self.budget.snapshot()['unresolved_calls'],0)

    async def test_existing_memory_path_counts_claude_preserves_context_and_uses_same_schema(self):
        from dialog_request import DialogRequest, ContextBudgetUnavailable
        from memory_budget import choose_payload
        calls=[]
        async def post(provider,endpoint,wire,headers):
            calls.append((endpoint,wire))
            if endpoint.endswith('count_tokens'):
                payload=json.loads(wire['messages'][0]['content'][0]['text'])
                return {'input_tokens':200 if payload['available_history'] else 100}
            return response()
        sdk=Mock()
        with patch('openai.AsyncOpenAI',return_value=sdk), \
             patch('claude_provider.ClaudeHTTP._apost',post), \
             patch('claude_provider.ClaudeBudget',return_value=self.budget):
            client=AsyncOpenAI(api_key='offline-synthetic-placeholder')
            request=DialogRequest('новый вопрос',summary='важная сводка',
                                  history=(('human','разрешённая реплика',False),),
                                  person_context='подтверждённая справка')
            payload,included=await choose_payload(request,'Synthetic policy',client,Answer)
            result=await client.responses.parse(**{**self.args,'input':payload,'instructions':'Synthetic policy'})
        self.assertTrue(included)
        self.assertEqual(result.output_parsed.score,4)
        self.assertIn('важная сводка',payload)
        self.assertIn('разрешённая реплика',payload)
        self.assertIn('подтверждённая справка',payload)
        self.assertTrue(all(wire['model']=='claude-sonnet-5-5' for _,wire in calls))
        generation=calls[-1][1]
        remembered=[wire for endpoint,wire in calls[:-1] if wire['messages']==generation['messages']]
        self.assertTrue(remembered)
        self.assertEqual(remembered[0]['output_config'],generation['output_config'])
        sdk.responses.parse.assert_not_called()
        sdk.responses.input_tokens.count.assert_not_called()

    async def test_existing_owner_adapter_accepts_only_validated_claude_final_text(self):
        from owner_tasks import OwnerPolicy, AsyncOwnerResponse, select_model
        from usage_meter import call_summary
        import storage
        storage.initialize_storage()
        async def post(provider,endpoint,wire,headers):return response('Synthetic owner answer')
        with patch('openai.AsyncOpenAI',return_value=Mock()), \
             patch('claude_provider.ClaudeHTTP._apost',post), \
             patch('claude_provider.ClaudeBudget',return_value=self.budget):
            client=AsyncOpenAI(api_key='offline-synthetic-placeholder')
            policy=OwnerPolicy(enabled=True)
            result=await AsyncOwnerResponse(client,policy)(select_model('question',policy),'question')
        self.assertEqual(result,'Synthetic owner answer')
        self.assertEqual(call_summary()['kinds'][0]['model'],'claude-sonnet-5-5')

    async def test_mail_summary_routes_once_to_claude_with_actual_model_and_common_budget(self):
        from unittest.mock import AsyncMock
        from google_state import MailHeader
        from mail_summary import OpenAIMailSummary,prepare_summary
        import storage
        storage.initialize_storage()
        calls=[]
        async def post(provider,endpoint,wire,headers):
            calls.append((endpoint,wire))
            return response('Синтетическое письмо о семинаре.')
        sdk=Mock();sdk.close=AsyncMock()
        with patch('openai.AsyncOpenAI',return_value=sdk), \
             patch('claude_provider.ClaudeHTTP._apost',post), \
             patch('claude_provider.ClaudeBudget',return_value=self.budget):
            client=AsyncOpenAI(api_key='offline-synthetic-placeholder')
            prepared=prepare_summary(MailHeader('id','author','subject','date'),'Семинар в четверг.')
            with patch('owner_api.create_client',return_value=client):
                result=await OpenAIMailSummary().generate(prepared)
        self.assertEqual(result.model,'claude-sonnet-5-5')
        self.assertEqual(len(calls),1)
        self.assertEqual((calls[0][0],calls[0][1]['max_tokens']),('messages',512))
        self.assertEqual(calls[0][1]['messages'][0]['content'][0]['text'],prepared.payload)
        self.assertNotIn('tools',calls[0][1])
        self.assertAlmostEqual(self.budget.snapshot()['spent_usd'],.0004)
        sdk.responses.create.assert_not_called()
        sdk.close.assert_awaited_once()

    def test_same_claude_route_does_not_trigger_a_paid_second_pass(self):
        from provider_clients import routes_differ
        with patch.dict('os.environ',{'SECRETARY_CLAUDE_COMPLEX_MODEL':'claude-sonnet-5-5'}):
            self.assertFalse(routes_differ('gpt-5.6-luna','gpt-5.6-sol'))
        self.assertTrue(routes_differ('gpt-5.6-luna','gpt-5.6-sol'))

    async def test_business_budget_error_survives_as_fixed_private_notice_reason(self):
        import importlib.util
        import sys
        from types import ModuleType,SimpleNamespace
        from unittest.mock import AsyncMock
        from business_runtime import AnalysisFailure
        config=ModuleType('config')
        config.OPENAI_API_KEY='offline-synthetic-placeholder'
        spec=importlib.util.spec_from_file_location('claude_ai_surface',Path(__file__).resolve().parents[1]/'ai.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'config':config,spec.name:module}),patch('openai.OpenAI'):
            spec.loader.exec_module(module)
        client=Mock()
        client.with_options.return_value.responses.parse=AsyncMock(side_effect=ClaudeBudgetError('claude_monthly_limit'))
        module._business_client=client
        with self.assertRaises(module.AnalysisUnavailableError) as exc:
            await module.analyze_message_async('Synthetic user message')
        self.assertEqual(exc.exception.reason,'claude_budget')
        self.assertEqual(AnalysisFailure(exc.exception.reason).reason,'claude_budget')
        self.assertNotIn('Synthetic user message',str(exc.exception))


if __name__ == '__main__':
    unittest.main()
