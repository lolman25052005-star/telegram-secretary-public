"""Real owner/service/HTTP fences; every provider response is synthetic."""
from contextlib import closing, redirect_stdout
from dataclasses import replace
import json
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from miniapp_auth import MiniAppError
from owner_tasks import OwnerPolicy
from speech_budget import SpeechBudget
from speech_output import SpeechOutput, pcm_audio
import test_miniapp_http as http_fixture
import test_miniapp_service as service_fixture


class Stream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'\x00\x00' * 2400


class SpeechServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp = service_fixture.MiniAppServiceTests.setUp
    action = service_fixture.MiniAppServiceTests.action
    request_id = service_fixture.MiniAppServiceTests.request_id

    def prepare(self, handler=None):
        self.speech_calls = []
        async def transport(request):
            self.speech_calls.append(json.loads(request.content))
            if handler:
                handler()
            return httpx.Response(200, headers={'content-type':'audio/pcm'}, stream=Stream())
        self.service.speech = SpeechOutput(SpeechBudget(self.path, monthly_limit_usd='20', now=lambda:1793311200),
            api_key='synthetic-test-key', transport=httpx.MockTransport(transport))
        self.addCleanup(self.service.speech.clear_cache)
        store = self.service.assistant_chat
        lease = store.begin(self.identity, 0, 'synthetic_speech_answer_00001')
        store.finish(self.identity, lease, 'Synthetic question', 'Only this saved server answer.', 0)
        self.answer_id = store.snapshot(self.identity)['messages'][-1]['speech_id']

    def attempts(self):
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='speech_output_attempts'").fetchone():
                return []
            return db.execute('SELECT state,debit_nano FROM speech_output_attempts').fetchall()

    async def test_only_retained_owner_answer_reaches_provider(self):
        self.prepare()
        audio = await self.service.speak_answer(self.identity, self.answer_id)
        self.assertEqual(self.speech_calls[0]['input'], 'Only this saved server answer.')
        self.assertTrue(audio.synthetic)
        self.assertEqual(self.attempts()[0][0], 'completed')
        self.application.bot.send_message.assert_not_awaited()
        self.client.create_event.assert_not_awaited()

    async def test_foreign_identity_unknown_answer_and_disabled_policy_do_not_reserve(self):
        self.prepare()
        for identity, answer_id in ((replace(self.identity,user_id=202), self.answer_id),
                                    (self.identity, '999'), (self.identity, '../1')):
            with self.assertRaises(MiniAppError):
                await self.service.speak_answer(identity, answer_id)
        self.policy = OwnerPolicy(enabled=False)
        with self.assertRaises(MiniAppError) as error:
            await self.service.speak_answer(self.identity, self.answer_id)
        self.assertEqual(error.exception.code, 'speech_disabled')
        self.assertEqual(self.speech_calls, [])
        self.assertEqual(self.attempts(), [])

    async def test_clearing_history_during_generation_suppresses_audio_keeps_debit(self):
        def clear():
            store = self.service.assistant_chat
            store.clear(self.identity, store.snapshot(self.identity)['revision'])
        self.prepare(clear)
        with self.assertRaises(MiniAppError) as error:
            await self.service.speak_answer(self.identity, self.answer_id)
        self.assertEqual(error.exception.code, 'speech_stale')
        self.assertEqual(self.attempts()[0][0], 'uncertain')
        self.assertEqual(self.service.speech._cache, {})

    async def test_owner_revocation_after_api_suppresses_audio(self):
        self.prepare(lambda:setattr(self,'owner',202))
        with self.assertRaises(MiniAppError) as error:
            await self.service.speak_answer(self.identity, self.answer_id)
        self.assertEqual(error.exception.code, 'speech_stale')
        self.assertEqual(self.attempts()[0][0], 'uncertain')
        self.assertFalse(self.service.speech._cache)

    async def test_confirmed_chat_clear_releases_cache_but_not_accounting(self):
        self.prepare()
        await self.service.speak_answer(self.identity, self.answer_id)
        self.assertEqual(len(self.service.speech._cache), 1)
        before = self.attempts()
        revision = self.service.assistant_chat.snapshot(self.identity)['revision']
        result = await self.action('assistant_chat_clear', {}, revision, confirm=True)
        self.assertEqual(result['conversation']['messages'], [])
        self.assertFalse(self.service.speech._cache)
        self.assertFalse(self.service.speech._cache_timers)
        self.assertEqual(self.attempts(), before)


class SpeechHttpTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = http_fixture.MiniAppHttpTests.asyncSetUp
    guard = http_fixture.MiniAppHttpTests.guard
    screen = http_fixture.MiniAppHttpTests.screen
    action = http_fixture.MiniAppHttpTests.action
    request = http_fixture.MiniAppHttpTests.request
    login = http_fixture.MiniAppHttpTests.login
    authorized = http_fixture.MiniAppHttpTests.authorized

    async def test_readonly_route_and_wrong_origin_never_trigger_generation(self):
        self.service.speak_answer = AsyncMock(return_value=pcm_audio(b'\0\0'))
        await self.login()
        response = await self.request('/api/v1/speech', headers=self.authorized())
        self.assertEqual(response.status, 404)
        denied = await self.request('/api/v1/speech', method='POST', body={'answer_id':'1'},
            headers={**self.authorized(), 'Origin':'https://untrusted.example'})
        self.assertEqual(denied.status, 403)
        self.service.speak_answer.assert_not_awaited()


class SpeechStartupTests(unittest.IsolatedAsyncioTestCase):
    async def startup(self, factory):
        server = http_fixture.server
        service = SimpleNamespace(speech=None)
        web_app = SimpleNamespace(on_cleanup=[])
        application = SimpleNamespace(bot_data={}, bot=SimpleNamespace(id=999))
        async def cleanup():
            for callback in web_app.on_cleanup:
                await callback(web_app)
        runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock(side_effect=cleanup))
        modules = {'config':SimpleNamespace(TELEGRAM_BOT_TOKEN='synthetic-bot-token'),
            'owner_commands':SimpleNamespace(configured_owner=lambda:101,context_store=lambda:None,
                policy_from_environment=lambda:OwnerPolicy(enabled=True)),
            'google_runtime':SimpleNamespace(current_service=lambda _:None),
            'miniapp_service':SimpleNamespace(MiniAppService=lambda *args,**kwargs:service)}
        output = io.StringIO()
        with patch.dict(sys.modules,modules), \
                patch.dict('os.environ',{'SECRETARY_MINIAPP_ENABLED':'1', 'SECRETARY_MINIAPP_ORIGIN':http_fixture.ORIGIN,
                    'SECRETARY_MINIAPP_BIND':'127.0.0.1','SECRETARY_SPEECH_ENABLED':'1'}), \
                patch('speech_output.create_speech_output',factory), \
                patch('runtime_config.read_secret',return_value='synthetic-api-key'), \
                patch.object(server,'create_app',return_value=web_app), \
                patch.object(server.web,'AppRunner',return_value=runner), \
                patch.object(server.web,'TCPSite',return_value=SimpleNamespace(start=AsyncMock())), \
                redirect_stdout(output):
            await server.start_miniapp(application)
        return application,service,runner,output.getvalue()

    async def test_shutdown_clears_audio_and_expiry_handles_without_clearing_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'synthetic.db'
            output = SpeechOutput(SpeechBudget(path,monthly_limit_usd='20',now=lambda:1793311200),
                api_key='synthetic-api-key', transport=httpx.MockTransport(lambda _:httpx.Response(200,
                    headers={'content-type':'audio/pcm'},stream=Stream())))
            await output.speak(101,'1','Hello',current=lambda:True)
            self.addCleanup(output.clear_cache)
            application,service,runner,_ = await self.startup(Mock(return_value=output))
            self.assertEqual(application.bot_data['miniapp_status'],'ready')
            self.assertEqual(len(output._cache),1)
            await http_fixture.server.stop_miniapp(application)
            runner.cleanup.assert_awaited_once()
            self.assertFalse(output._cache)
            self.assertFalse(output._cache_timers)
            self.assertEqual(output.budget.snapshot()['budget_debit_usd'],.00015)

    async def test_voice_factory_failure_keeps_text_server_ready_and_prints_no_detail(self):
        application,service,_,printed = await self.startup(Mock(side_effect=ValueError('SYNTHETIC_PRIVATE_PROVIDER_DETAIL')))
        self.assertEqual(application.bot_data['miniapp_status'],'ready')
        self.assertIsNone(service.speech)
        self.assertNotIn('SYNTHETIC_PRIVATE_PROVIDER_DETAIL',printed)
        self.assertIn('text remains active',printed)

class SpeechHttpDeliveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = http_fixture.MiniAppHttpTests.asyncSetUp
    guard = http_fixture.MiniAppHttpTests.guard
    screen = http_fixture.MiniAppHttpTests.screen
    action = http_fixture.MiniAppHttpTests.action
    request = http_fixture.MiniAppHttpTests.request
    login = http_fixture.MiniAppHttpTests.login
    authorized = http_fixture.MiniAppHttpTests.authorized

    async def test_owner_change_after_speech_provider_cannot_expose_binary(self):
        async def output(*args):
            self.owner = 202
            return pcm_audio(b'\0\0')
        self.service.speak_answer = AsyncMock(side_effect=output)
        await self.login()
        denied = await self.request('/api/v1/speech', method='POST', body={'answer_id':'1'}, headers=self.authorized())
        self.assertEqual(denied.status, 401)
        self.assertEqual(denied.content_type, 'application/json')
        self.assertNotIn(b'RIFF', await denied.read())

    async def test_budget_rejection_is_fixed_json_and_never_cacheable(self):
        self.service.speak_answer = AsyncMock(side_effect=MiniAppError('speech_window_limit',429))
        await self.login()
        response = await self.request('/api/v1/speech', method='POST', body={'answer_id':'1'}, headers=self.authorized())
        self.assertEqual(response.status, 429)
        self.assertEqual((await response.json())['error']['code'], 'speech_window_limit')
        self.assertEqual(response.headers['Cache-Control'], 'no-store')

    async def test_query_extra_body_fields_and_duplicate_json_keys_are_rejected(self):
        self.service.speak_answer = AsyncMock(return_value=pcm_audio(b'\0\0'))
        await self.login()
        for path,raw in (('/api/v1/speech?text=x','{"answer_id":"1"}'),
                         ('/api/v1/speech','{"answer_id":"1","text":"client text"}'),
                         ('/api/v1/speech','{"answer_id":"1","answer_id":"2"}')):
            response = await self.request(path,method='POST',raw=raw,
                headers={**self.authorized(),'Content-Type':'application/json'})
            self.assertEqual(response.status,400)
        self.service.speak_answer.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
