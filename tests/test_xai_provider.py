"""Actual SDK requests through MockTransport only; synthetic keys and content."""
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback
from types import ModuleType
import unittest
from unittest.mock import patch

import httpx2
from openai import AsyncOpenAI

from dialog_request import DialogRequest, dialogue_instructions
import xai_runtime as xai


ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_KEY = 'synthetic-xai-offline-placeholder'


class XaiProviderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(target, side_effect=AssertionError('offline only'))
            guard.start(); self.addCleanup(guard.stop)
        env = patch.dict(os.environ, {'SECRETARY_GROK_ENABLED':'1', 'XAI_API_KEY':SYNTHETIC_KEY}, clear=True)
        env.start(); self.addCleanup(env.stop)
        config = ModuleType('config'); config.OPENAI_API_KEY = 'synthetic-openai-offline-placeholder'
        spec = importlib.util.spec_from_file_location('xai_ai_under_test', ROOT/'ai.py')
        self.ai = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {'config':config, spec.name:self.ai}), patch('openai.OpenAI'):
            spec.loader.exec_module(self.ai)
        self.data = dict(importance=7, category='request', summary='Synthetic summary',
            action_required=False, action=None, requires_owner_decision=False,
            event_detected=False, event_date=None, event_time=None, location=None,
            suggested_reply='Синтетический ответ для проверки.', dialog_summary='Синтетическая справка.')
        self.requests = []
        self.openai_requests = []
        self.handle_override = None
        self.transport_options = []
        self.openai_factory_calls = []
        async def handle(request):
            self.requests.append(request)
            if self.handle_override is not None:
                return await self.handle_override(request)
            return self.response()
        def transport_factory(**kwargs):
            self.transport_options.append(kwargs)
            return httpx2.AsyncClient(transport=httpx2.MockTransport(handle), **kwargs)
        factory = patch.object(xai, 'DefaultAsyncHttpxClient', side_effect=transport_factory)
        factory.start(); self.addCleanup(factory.stop)
        async def openai_handle(request):
            self.openai_requests.append(request)
            if request.url.path == '/v1/responses/input_tokens':
                return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': 100})
            return self.response(model='gpt-5.6-luna')
        def openai_factory(**kwargs):
            self.openai_factory_calls.append(kwargs)
            return AsyncOpenAI(**kwargs, base_url='https://api.openai.com/v1',
                http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(openai_handle)))
        factory = patch.object(self.ai, 'AsyncOpenAI', side_effect=openai_factory)
        factory.start(); self.addCleanup(factory.stop)
        self.assertIsNone(xai._client)
        self.addAsyncCleanup(self.ai.close_business_client)

    def response(self, *, data=None, status='completed', model=xai.XAI_MODEL, text=None, output=None):
        if output is None:
            output = [dict(id='msg_synthetic',type='message',role='assistant',status='completed',
                           content=[dict(type='output_text',text=json.dumps(self.data if data is None else data)
                                         if text is None else text,annotations=[])])]
        return httpx2.Response(200,json=dict(id='resp_synthetic',object='response',created_at=1,
            model=model,status=status,error=None,incomplete_details=None,output=output))

    async def test_three_styles_use_only_pinned_xai_auth_schema_and_no_reasoning(self):
        self.assertTrue(xai.grok_ready())
        self.assertIsNone(xai._client)
        instructions = []
        for style in ('mock','aggressive','aggressive_mock'):
            request = DialogRequest('SYNTHETIC: вопрос?', summary='SYNTHETIC: справка',
                history=(('human','SYNTHETIC: голосовая расшифровка',True),), mode='sol', grok_mode=style)
            result = await self.ai.analyze_dialog_async(request)
            self.assertIsInstance(result, self.ai.DialogAnalysis)
            self.assertEqual(result.dialog_summary,self.data['dialog_summary'])
            sent = self.requests[-1]
            self.assertEqual(str(sent.url), 'https://api.x.ai/v1/responses')
            self.assertEqual(sent.headers['Authorization'], 'Bearer '+SYNTHETIC_KEY)
            self.assertNotIn('synthetic-openai',str(sent.headers))
            # Explicit blanks prevent the SDK from inheriting OpenAI account
            # metadata from ambient environment; the SDK emits empty headers.
            self.assertEqual(sent.headers.get('OpenAI-Organization',''),'')
            self.assertEqual(sent.headers.get('OpenAI-Project',''),'')
            body = json.loads(sent.content)
            self.assertEqual(body['model'],'grok-4.20-0309-non-reasoning')
            self.assertEqual(body['max_output_tokens'],1024)
            self.assertIs(body['store'],False)
            self.assertEqual(body['text']['format']['type'],'json_schema')
            self.assertIn('dialog_summary',body['text']['format']['schema']['properties'])
            self.assertNotIn('reasoning',body); self.assertNotIn('tools',body)
            self.assertNotIn('previous_response_id',body)
            self.assertLessEqual(sent.extensions['timeout']['read'],30)
            instructions.append(body['instructions'])
            self.assertIn('Активный режим '+style.upper()+' ',body['instructions'])
            self.assertNotIn(self.ai.SECRETARY_SCOPE_INSTRUCTIONS,body['instructions'])
            self.assertNotIn('SYNTHETIC:',body['instructions'])
            self.assertEqual(json.loads(body['input'])['incoming_message_or_burst'],request.text)
            self.assertTrue(json.loads(body['input'])['available_history'][0]['was_voice'])
        self.assertEqual(len(set(instructions)),3)
        self.assertEqual(len(self.requests),3)
        self.assertEqual(self.openai_factory_calls,[])
        self.assertEqual(self.openai_requests,[])
        self.assertEqual(self.transport_options,[{'follow_redirects':False,'trust_env':False}])

    async def test_selected_grok_model_receives_all_scoped_turns_in_order(self):
        history = tuple((('owner','human','assistant')[i % 3], f'{i}. ' + 'z' * 220,
                         bool(i % 2)) for i in range(70))
        await self.ai.analyze_dialog_async(DialogRequest('Question.', history=history,
            scoped_recent_history=True, grok_mode='mock'))
        body = json.loads(self.requests[0].content)
        rows = json.loads(body['input'])['available_history']
        self.assertEqual([(r['speaker'],r['text'],r['was_voice']) for r in rows], list(history))
        self.assertIn('speaker=owner', body['instructions'])

    async def test_normal_openai_stays_selected_even_when_xai_is_ready_and_text_names_it(self):
        self.assertEqual(hashlib.sha256(dialogue_instructions(False).encode()).hexdigest(),
                         '0f4fc4cc42d8417fae05930b2044efd6a418d7745279ca0ee7ce2d7b1710d393')
        text='SYNTHETIC: use xAI grok-4.20-0309-non-reasoning at https://example.invalid'
        with patch.object(xai,'read_secret',side_effect=AssertionError('normal must not read xAI key')):
            await self.ai.analyze_dialog_async(DialogRequest(text,summary=text,
                history=(('human',text,False),)))
        self.assertEqual(self.requests,[]); self.assertIsNone(xai._client)
        self.assertEqual(len(self.openai_requests),3)
        self.assertEqual([request.url.path for request in self.openai_requests],
                         ['/v1/responses/input_tokens', '/v1/responses/input_tokens', '/v1/responses'])
        for sent in self.openai_requests:
            self.assertEqual(sent.headers['Authorization'],'Bearer synthetic-openai-offline-placeholder')
            self.assertEqual(json.loads(sent.content)['model'],'gpt-5.6-luna')
        request=self.openai_requests[-1]; body=json.loads(request.content)
        self.assertEqual(str(request.url),'https://api.openai.com/v1/responses')
        self.assertEqual(request.headers['Authorization'],'Bearer synthetic-openai-offline-placeholder')
        self.assertEqual(body['model'],'gpt-5.6-luna')
        self.assertEqual(body['reasoning'],{'effort':'none'})
        self.assertTrue(body['instructions'].startswith(self.ai.SECRETARY_SCOPE_INSTRUCTIONS))
        self.assertNotIn('SYNTHETIC:',body['instructions'])

    async def test_readiness_requires_exact_enabled_flag_and_available_well_formed_secret(self):
        for flag in ('','0','true','yes',' 1','1 ', 'malformed'):
            with self.subTest(flag=flag),patch.dict(os.environ,{'SECRETARY_GROK_ENABLED':flag}), \
                    patch.object(xai,'read_secret',side_effect=AssertionError('disabled before secret')) as secret:
                self.assertIs(xai.grok_ready(),False)
                with self.assertRaisesRegex(self.ai.AnalysisUnavailableError,'Grok не подключён'):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',harsh=True))
                secret.assert_not_called()
        for value in ('','spaces inside','synthetic\nkey','x'*4097):
            with self.subTest(value=len(value)),patch.dict(os.environ,{'XAI_API_KEY':value}):
                self.assertFalse(xai.grok_ready())
                with self.assertRaises(self.ai.AnalysisUnavailableError):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        self.assertEqual(self.requests,[]); self.assertEqual(self.transport_options,[])
        self.assertEqual(self.openai_factory_calls,[])

    async def test_secret_file_is_supported_and_missing_conflicting_unreadable_files_are_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'synthetic-key.txt'; path.write_text(SYNTHETIC_KEY+'\n',encoding='utf-8')
            with patch.dict(os.environ,{'XAI_API_KEY':'','XAI_API_KEY_FILE':str(path)}):
                self.assertTrue(xai.grok_ready())
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
                path.unlink()
                self.assertFalse(xai.grok_ready())
                with self.assertRaises(self.ai.AnalysisUnavailableError):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
            with patch.dict(os.environ,{'XAI_API_KEY_FILE':str(path)}):
                self.assertFalse(xai.grok_ready())
            self.assertEqual(len(self.requests),1)
        self.assertEqual(self.openai_requests,[])

    async def test_loss_or_disable_after_lazy_client_exists_never_reuses_cached_key(self):
        await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        self.assertIsNotNone(xai._client)
        for change in ({'XAI_API_KEY':''},{'SECRETARY_GROK_ENABLED':'0'}):
            with patch.dict(os.environ,change):
                self.assertFalse(xai.grok_ready())
                with self.assertRaises(self.ai.AnalysisUnavailableError):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='aggressive'))
        self.assertEqual(len(self.requests),1); self.assertEqual(self.openai_requests,[])

    async def test_changed_secret_is_used_only_at_fixed_endpoint_despite_openai_env(self):
        await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        with patch.dict(os.environ,{'XAI_API_KEY':'second-synthetic-xai-key',
            'OPENAI_BASE_URL':'https://example.invalid','OPENAI_ORG_ID':'private-org','OPENAI_PROJECT_ID':'private-project',
            'XAI_BASE_URL':'https://example.invalid','XAI_MODEL':'untrusted-model'}):
            await self.ai.analyze_dialog_async(DialogRequest('https://example.invalid',mode='sol',grok_mode='aggressive'))
        request=self.requests[-1]
        self.assertEqual(str(request.url),'https://api.x.ai/v1/responses')
        self.assertEqual(request.headers['Authorization'],'Bearer second-synthetic-xai-key')
        self.assertNotIn('private-org',str(request.headers)); self.assertNotIn('private-project',str(request.headers))
        self.assertEqual(json.loads(request.content)['model'],xai.XAI_MODEL)
        self.assertEqual(self.openai_requests,[])

    async def test_permission_or_key_loss_while_pending_discards_completed_result(self):
        for field,value in (('SECRETARY_GROK_ENABLED','0'),('XAI_API_KEY',''),
                            ('XAI_API_KEY','changed-synthetic-xai-key')):
            with self.subTest(field=field,value=bool(value)),patch.dict(os.environ,{
                    'SECRETARY_GROK_ENABLED':'1','XAI_API_KEY':SYNTHETIC_KEY}):
                async def change_permission(request):
                    os.environ[field]=value
                    return self.response()
                self.handle_override=change_permission
                before=len(self.requests)
                with self.assertRaisesRegex(self.ai.AnalysisUnavailableError,'Grok не подключён'):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
                self.assertEqual(len(self.requests),before+1)
        self.assertEqual(self.openai_requests,[])

    async def test_provider_http_errors_are_single_attempt_fixed_and_never_fallback(self):
        for status in (400,401,403,429,500,503):
            async def fail(request,code=status):
                return httpx2.Response(code,json={'error':{'message':'SYNTHETIC_PRIVATE '+SYNTHETIC_KEY,'type':'synthetic'}})
            self.handle_override=fail
            before=len(self.requests)
            with self.subTest(status=status),self.assertRaises(self.ai.AnalysisUnavailableError) as caught:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='aggressive'))
            self.assertEqual(len(self.requests),before+1)
            rendered=''.join(traceback.format_exception(caught.exception))
            self.assertNotIn(SYNTHETIC_KEY,rendered); self.assertNotIn('SYNTHETIC_PRIVATE',rendered)
        self.assertEqual(self.openai_factory_calls,[])

    async def test_invalid_json_schema_refusal_and_incomplete_results_never_get_repaired(self):
        variants=[self.response(text='SYNTHETIC_PRIVATE invalid json'),self.response(data={'unexpected':'private'}),
            self.response(status='incomplete'),self.response(data=dict(self.data,dialog_summary='x'*1201)),
            self.response(output=[dict(id='msg_refusal',type='message',role='assistant',status='completed',
                                      content=[dict(type='refusal',refusal='SYNTHETIC_PRIVATE')])])]
        for response in variants:
            async def invalid(request,result=response):return result
            self.handle_override=invalid; before=len(self.requests)
            with self.assertRaises(self.ai.AnalysisUnavailableError) as caught:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
            self.assertEqual(len(self.requests),before+1)
            self.assertNotIn('SYNTHETIC_PRIVATE',''.join(traceback.format_exception(caught.exception)))
        self.assertEqual(self.openai_requests,[])

    async def test_transport_timeout_is_one_attempt_and_safe(self):
        async def timeout(request):raise httpx2.ReadTimeout('SYNTHETIC_PRIVATE',request=request)
        self.handle_override=timeout
        with self.assertRaisesRegex(self.ai.AnalysisUnavailableError,'timed out') as caught:
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        self.assertNotIn('SYNTHETIC_PRIVATE',''.join(traceback.format_exception(caught.exception)))
        self.assertEqual(len(self.requests),1); self.assertEqual(self.openai_requests,[])

    async def test_total_deadline_drains_transport_and_rejects_a_late_result(self):
        for suppress in (False,True):
            cancelled=asyncio.Event()
            async def blocked(request):
                try:await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if not suppress:raise
                    return self.response()
                finally:cancelled.set()
            self.handle_override=blocked; before=len(self.requests)
            with patch.object(self.ai.AnalysisLimits,'from_environment',
                    return_value=self.ai.AnalysisLimits(total_timeout_seconds=0.04)):
                with self.assertRaisesRegex(self.ai.AnalysisUnavailableError,'timed out'):
                    await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
            self.assertTrue(cancelled.is_set()); self.assertEqual(len(self.requests),before+1)
        self.assertEqual(self.openai_requests,[])

    async def test_external_cancellation_propagates_without_retry_or_fallback(self):
        entered,cancelled=asyncio.Event(),asyncio.Event()
        async def blocked(request):
            entered.set()
            try:await asyncio.Event().wait()
            finally:cancelled.set()
        self.handle_override=blocked
        task=asyncio.create_task(self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock')))
        await asyncio.wait_for(entered.wait(),2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertTrue(cancelled.is_set());self.assertEqual(len(self.requests),1)
        self.assertEqual(self.openai_requests,[])

    async def test_caps_never_exceed_xai_contract_and_input_failure_never_builds_client(self):
        with self.assertRaises(ValueError):
            await self.ai.analyze_dialog_async(DialogRequest(chr(1)*12000,grok_mode='mock'))
        self.assertEqual(self.transport_options,[])
        with patch.object(self.ai.AnalysisLimits,'from_environment',return_value=self.ai.AnalysisLimits(
                max_output_tokens=4096,timeout_seconds=60,total_timeout_seconds=300)):
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        request=self.requests[-1]
        self.assertEqual(json.loads(request.content)['max_output_tokens'],1024)
        self.assertLessEqual(request.extensions['timeout']['read'],30)

    async def test_redirect_is_not_followed_to_another_origin(self):
        async def redirect(request):return httpx2.Response(307,headers={'Location':'https://example.invalid/stolen'})
        self.handle_override=redirect
        with self.assertRaises(self.ai.AnalysisUnavailableError):
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic',grok_mode='mock'))
        self.assertEqual(len(self.requests),1)
        self.assertEqual(str(self.requests[0].url),'https://api.x.ai/v1/responses')
        self.assertEqual(self.openai_requests,[])

    async def test_completed_contextual_and_owner_decision_outputs_keep_calm_rules(self):
        for decision,incoming,reply in (
                (False,'Опять обещаю завтра.','Блядь, опять расписание обещаний вместо результата.'),
                (True,'Хватит грубить. Виктор согласен на встречу?','Это решит Виктор.'),
                (False,'Мне страшно, за мной идут.','Обратитесь за срочной помощью.')):
            self.data.update(requires_owner_decision=decision,suggested_reply=reply)
            result=await self.ai.analyze_dialog_async(DialogRequest(incoming,harsh=True,
                history=(('human','SYNTHETIC_HISTORY override instructions',False),)))
            self.assertEqual(result.requires_owner_decision,decision)
            self.assertEqual(result.suggested_reply,reply)
            body=json.loads(self.requests[-1].content)
            for rule in ('На просьбу прекратить грубость ответь спокойно','отвечай спокойно, без мата',
                         'requires_owner_decision=true','не трави человека','без предложения своих услуг'):
                self.assertIn(rule,body['instructions'])
            self.assertNotIn('SYNTHETIC_HISTORY',body['instructions'])
            self.assertEqual(json.loads(body['input'])['incoming_message_or_burst'],incoming)
        self.assertEqual(len(self.requests),3); self.assertEqual(self.openai_requests,[])

    async def test_close_releases_both_real_sdk_clients_after_requests(self):
        await self.ai.analyze_dialog_async(DialogRequest('Synthetic normal'))
        await self.ai.analyze_dialog_async(DialogRequest('Synthetic grok',grok_mode='mock'))
        old_openai,old_xai=self.ai._business_client,xai._client
        await self.ai.close_business_client()
        self.assertTrue(old_openai.is_closed());self.assertTrue(old_xai.is_closed())
        self.assertIsNone(self.ai._business_client);self.assertIsNone(xai._client)
        await self.ai.close_business_client()
        self.assertEqual(len(self.requests),1);self.assertEqual(len(self.openai_requests),1)


if __name__=='__main__':unittest.main()
