"""HTTP contract against an ephemeral loopback server and synthetic services only."""
import asyncio
from contextlib import closing
import json
import io
from contextlib import redirect_stdout
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from yarl import URL

import miniapp_auth as auth
import miniapp_server as server
from miniapp_state import WebState
from miniapp_voice import MiniAppVoice, BrowserAudio
from test_miniapp_voice import browser_form
import storage
from test_miniapp_auth import signed, STAMP, TOKEN
import http_loopback_fixture


ORIGIN = 'https://secretary.example.test'
HOST = 'secretary.example.test'


class MiniAppHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner, self.now, self.actions = 101, float(STAMP), []
        clock = patch.object(auth.time, 'time', lambda: self.now)
        clock.start(); self.addCleanup(clock.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        assets = self.path / 'assets'
        assets.mkdir()
        for name in ('index.html','style.css','app.mjs','api.mjs'):
            (assets / name).write_text('synthetic-public-asset', encoding='utf-8')
        (assets / 'demo.mjs').write_text('SYNTHETIC_DEMO_MUST_NOT_BE_SERVED', encoding='utf-8')
        (self.path / 'secret.txt').write_text('SYNTHETIC_SECRET_MUST_NOT_BE_SERVED', encoding='utf-8')
        bound = patch.object(server, 'ASSET_DIRECTORY', assets)
        bound.start(); self.addCleanup(bound.stop)
        db_path = self.path / 'actions.db'
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.state = WebState(db_path, lambda: self.owner)
        self.sessions = auth.Sessions(TOKEN, 999, lambda: self.owner, clock=lambda: self.now)
        self.service = SimpleNamespace(screen=AsyncMock(side_effect=self.screen),
                                        action=AsyncMock(side_effect=self.action), guard=self.guard)
        self.app = server.create_app(self.service, self.sessions, ORIGIN)
        self.client = TestClient(TestServer(self.app))
        await self.client.server.start_server(auto_decompress=False)
        await self.client.start_server()
        sites = tuple(self.client.server.runner.sites)
        self.assertEqual(len(sites), 1)
        self.listener_token = http_loopback_fixture.register(sites[0]._server)
        self.addCleanup(http_loopback_fixture.unregister, self.listener_token)
        self.addAsyncCleanup(self.client.close)

    def guard(self, identity):
        if not identity.valid(self.owner, self.now):
            raise auth.MiniAppError('unauthorized', 401)

    async def screen(self, identity, name, query):
        self.guard(identity)
        if name != 'bootstrap': raise auth.MiniAppError('not_found', 404)
        return {'owner': 'SYNTHETIC_PRIVATE_OWNER'}, 7

    async def action(self, identity, action, payload, revision, request_id):
        self.state.claim(identity, request_id, action, payload, revision)
        self.actions.append(action)
        self.state.finish(identity, request_id)
        return {'done': True}, 8

    async def request(self, path, *, method='GET', body=None, raw=None, headers=None):
        values = {'Host': HOST}
        if method == 'POST': values['Origin'] = ORIGIN
        if headers: values.update(headers)
        return await self.client.request(method, path, json=body, data=raw, headers=values)

    async def login(self):
        response = await self.request('/api/v1/session', method='POST', body={'init_data':signed()})
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.token = response.cookies[server.COOKIE].value
        self.csrf = payload['data']['csrf_token']
        return response

    def authorized(self, *, csrf=True):
        return {'Cookie': server.COOKIE+'='+self.token,
                **({'X-CSRF-Token':self.csrf} if csrf else {})}

    def action_body(self, request='one'):
        return {'action':'context.save','payload':{'text':'SYNTHETIC'},'revision':0,
                'idempotency_key':'synthetic-action-request-'+request}

    async def test_speech_requires_owner_csrf_and_server_answer_id_only(self):
        self.service.speak_answer = AsyncMock(return_value=SimpleNamespace(data=b'RIFFsyntheticWAVE',content_type='audio/wav'))
        denied = await self.request('/api/v1/speech',method='POST',body={'answer_id':'1'})
        self.assertIn(denied.status,(401,403))
        self.service.speak_answer.assert_not_awaited()
        await self.login()
        missing = await self.request('/api/v1/speech',method='POST',body={'answer_id':'1'},headers=self.authorized(csrf=False))
        self.assertEqual(missing.status,403)
        injected = await self.request('/api/v1/speech',method='POST',body={'answer_id':'1','text':'CLIENT_TEXT'},headers=self.authorized())
        self.assertEqual(injected.status,400)
        self.service.speak_answer.assert_not_awaited()
        response = await self.request('/api/v1/speech',method='POST',body={'answer_id':'1'},headers=self.authorized())
        self.assertEqual(response.status,200)
        self.assertEqual(response.content_type,'audio/wav')
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        self.assertEqual(response.headers['X-Synthetic-Audio'],'true')
        self.assertEqual(await response.read(),b'RIFFsyntheticWAVE')
        self.assertEqual(self.service.speak_answer.await_args.args[1],'1')

    async def test_uncategorized_query_reaches_service_without_duplicate_parameters(self):
        await self.login()
        self.service.screen.side_effect=None
        self.service.screen.return_value=({'items':[]},0)
        response=await self.request('/api/v1/contacts?uncategorized=1',headers=self.authorized())
        self.assertEqual(response.status,200)
        self.assertEqual(self.service.screen.await_args.args[2],{'uncategorized':'1'})
        duplicate=await self.request('/api/v1/contacts?uncategorized=1&uncategorized=0',headers=self.authorized())
        self.assertEqual(duplicate.status,400)
        self.service.screen.assert_awaited_once()

    async def test_signed_exchange_cookie_attributes_and_authenticated_screen(self):
        response = await self.login()
        cookie = response.headers.get('Set-Cookie')
        for required in ('__Host-secretary=', 'HttpOnly', 'Secure', 'SameSite=None',
                         'Partitioned', 'Path=/', 'Max-Age=900'):
            self.assertIn(required, cookie)
        self.assertNotIn('Domain=', cookie)
        self.assertNotIn(self.token, await response.text())
        data = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(data.status, 200)
        self.assertEqual((await data.json())['revision'], 7)
        self.assertEqual(data.headers['Cache-Control'], 'no-store')

    async def test_draft_recipient_filter_reaches_service_only_with_owner_session_and_unique_query(self):
        denied=await self.request('/api/v1/drafts?recipient=opaque-recipient')
        self.assertEqual(denied.status,401)
        self.service.screen.assert_not_awaited()
        await self.login()
        async def draft_screen(identity,name,query):
            self.guard(identity)
            self.assertEqual(name,'drafts')
            self.assertEqual(query,{'recipient':'opaque-recipient','offset':'50'})
            return {'items':[],'pending_count':50,'has_more':False,'next_offset':None},0
        self.service.screen.side_effect=draft_screen
        result=await self.request('/api/v1/drafts?recipient=opaque-recipient&offset=50',headers=self.authorized())
        self.assertEqual(result.status,200)
        self.assertEqual((await result.json())['data']['pending_count'],50)
        self.service.screen.assert_awaited_once()
        duplicate=await self.request('/api/v1/drafts?recipient=opaque-recipient&recipient=other',headers=self.authorized())
        self.assertEqual(duplicate.status,400)
        self.service.screen.assert_awaited_once()

    async def test_reload_resumes_existing_session_without_cookie_or_server_ttl_extension(self):
        await self.login()
        identity = self.sessions.get(self.token)
        self.now += 400
        response = await self.request('/api/v1/session', method='POST',
            body={'init_data': signed()}, headers=self.authorized(csrf=False))
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['data']['csrf_token'], self.csrf)
        self.assertNotIn('Set-Cookie', response.headers)
        self.assertIs(self.sessions.get(self.token), identity)
        self.assertEqual(identity.expires_at, STAMP + 900)
        screen = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(screen.status, 200)
        response = await self.request('/api/v1/actions', method='POST',
            body=self.action_body('after-reload'), headers=self.authorized())
        self.assertEqual(response.status, 200)
        self.assertEqual(self.actions, ['context.save'])

    async def test_reload_needs_exact_origin_even_with_valid_cookie_and_bound_raw(self):
        await self.login()
        for extra in ({'Origin': 'https://evil.example.test'}, {'Origin': ''},
                      {'Host': 'evil.example.test'}, {'Sec-Fetch-Site': 'cross-site'}):
            response = await self.request('/api/v1/session', method='POST',
                body={'init_data': signed()}, headers={**self.authorized(csrf=False), **extra})
            self.assertEqual(response.status, 403)
            self.assertNotIn(self.csrf, await response.text())
            self.assertNotIn('Set-Cookie', response.headers)

    async def test_replay_cannot_recover_csrf_without_original_cookie_or_with_other_cookie(self):
        await self.login()
        other_raw = signed(query='another-authorized-launch')
        other = await self.request('/api/v1/session', method='POST', body={'init_data': other_raw})
        self.assertEqual(other.status, 200)
        other_token = other.cookies[server.COOKIE].value
        for cookie in ('', server.COOKIE + '=' + 'F' * 43, server.COOKIE + '=' + other_token):
            response = await self.request('/api/v1/session', method='POST', body={'init_data': signed()},
                headers={'Cookie': cookie})
            self.assertEqual(response.status, 401)
            self.assertNotIn(self.csrf, await response.text())
            self.assertNotIn('Set-Cookie', response.headers)
        self.assertEqual(len(self.sessions._sessions), 2)

    async def test_cookie_only_tampered_or_different_raw_never_resumes_session(self):
        await self.login()
        for raw in ('', None, signed().replace('synthetic-query', 'tampered'),
                    '&'.join(reversed(signed().split('&'))), signed(user=202, query='wrong-owner')):
            response = await self.request('/api/v1/session', method='POST', body={'init_data': raw},
                headers=self.authorized(csrf=False))
            self.assertEqual(response.status, 401)
            self.assertNotIn(self.csrf, await response.text())
            self.assertNotIn('Set-Cookie', response.headers)
        self.assertEqual(len(self.sessions._sessions), 1)

    async def test_reload_exact_expiry_and_owner_change_fail_closed(self):
        await self.login()
        self.owner = 202
        response = await self.request('/api/v1/session', method='POST', body={'init_data': signed()},
            headers=self.authorized(csrf=False))
        self.assertEqual(response.status, 401)
        self.assertNotIn(self.csrf, await response.text())
        self.owner = 101
        self.now = float(STAMP + 900)
        response = await self.request('/api/v1/session', method='POST', body={'init_data': signed()},
            headers=self.authorized(csrf=False))
        self.assertEqual(response.status, 401)
        self.assertNotIn('Set-Cookie', response.headers)
        screen = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(screen.status, 401)
        self.service.screen.assert_not_awaited()

    async def test_new_signed_launch_with_old_cookie_issues_fresh_session_only_after_full_validation(self):
        await self.login()
        self.now += 100
        fresh = signed(stamp=int(self.now), query='fresh-real-launch')
        response = await self.request('/api/v1/session', method='POST', body={'init_data': fresh},
            headers=self.authorized(csrf=False))
        self.assertEqual(response.status, 200)
        new_token = response.cookies[server.COOKIE].value
        self.assertNotEqual(new_token, self.token)
        self.assertIn('Max-Age=900', response.headers['Set-Cookie'])
        self.assertEqual(self.sessions.get(self.token).expires_at, STAMP + 900)
        self.assertEqual(self.sessions.get(new_token).expires_at, self.now + 900)
        replay = await self.request('/api/v1/session', method='POST', body={'init_data': fresh},
            headers=self.authorized(csrf=False))
        self.assertEqual(replay.status, 401)

    async def test_session_exchange_rejects_duplicate_cookie_before_resuming_or_issuing(self):
        await self.login()
        for raw in (signed(), signed(query='fresh-launch')):
            response = await self.request('/api/v1/session', method='POST', body={'init_data': raw},
                headers={'Cookie': server.COOKIE+'='+self.token+'; '+server.COOKIE+'='+self.token})
            self.assertEqual(response.status, 401)
            self.assertNotIn('Set-Cookie', response.headers)
        self.assertEqual(len(self.sessions._sessions), 1)

    async def test_missing_forged_duplicate_or_expired_cookie_never_reads_private_data(self):
        await self.login()
        for cookie in ('', server.COOKIE+'=forged',
                       server.COOKIE+'='+self.token+'; '+server.COOKIE+'='+self.token):
            response = await self.request('/api/v1/bootstrap', headers={'Cookie':cookie})
            self.assertEqual(response.status, 401)
            self.assertNotIn('SYNTHETIC_PRIVATE', await response.text())
        self.now += 900
        response = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(response.status, 401)
        self.service.screen.assert_not_awaited()

    async def test_actions_require_exact_origin_host_csrf_and_same_site_fetch_context(self):
        await self.login()
        cases = ({'Origin':'https://evil.example.test'}, {'Host':'evil.example.test'},
                 {'X-CSRF-Token':'wrong'}, {'X-CSRF-Token':''}, {'Sec-Fetch-Site':'cross-site'})
        for extra in cases:
            response = await self.request('/api/v1/actions', method='POST', body=self.action_body(),
                                          headers={**self.authorized(), **extra})
            self.assertEqual(response.status, 403)
        response = await self.request('/api/v1/actions', method='POST', body=self.action_body(),
                                      headers=self.authorized(csrf=False))
        self.assertEqual(response.status, 403)
        self.service.action.assert_not_awaited()

    async def test_duplicate_security_headers_are_rejected(self):
        await self.login()
        for name, value in (('Origin',ORIGIN), ('X-CSRF-Token',self.csrf), ('Host',HOST)):
            content = json.dumps(self.action_body()).encode()
            headers = [('Host',HOST), ('Origin',ORIGIN), *self.authorized().items(), (name,value),
                       ('Content-Type','application/json'), ('Content-Length',str(len(content))),
                       ('Connection','close')]
            # A normal HTTP client normalizes duplicate Host headers before sending.
            reader, writer = await asyncio.open_connection(self.client.server.host, self.client.server.port)
            try:
                writer.write(('POST /api/v1/actions HTTP/1.1\r\n'
                    + '\r\n'.join(key+': '+item for key,item in headers)+'\r\n\r\n').encode()+content)
                await writer.drain()
                if name == 'Host':
                    with self.assertLogs('aiohttp.server',level='ERROR'):
                        result = await asyncio.wait_for(reader.read(8192), 5)
                else:
                    result = await asyncio.wait_for(reader.read(8192), 5)
                status = int(result.split(b'\r\n',1)[0].split()[1])
                self.assertIn(status, {400,403}, name)
            finally:
                writer.close()
                await writer.wait_closed()
        self.service.action.assert_not_awaited()

    async def test_session_post_without_origin_and_foreign_origin_get_fail_closed(self):
        response = await self.client.post('/api/v1/session', json={'init_data':signed()}, headers={'Host':HOST})
        self.assertEqual(response.status, 403)
        await self.login()
        response = await self.request('/api/v1/bootstrap', headers={**self.authorized(),'Origin':'https://evil.example.test'})
        self.assertEqual(response.status, 403)

    async def test_action_replay_same_or_changed_payload_never_calls_effect_twice(self):
        await self.login()
        for body, status in ((self.action_body(),200),(self.action_body(),409),
                            ({**self.action_body(),'payload':{'text':'CHANGED'}},409)):
            response = await self.request('/api/v1/actions', method='POST', body=body, headers=self.authorized())
            self.assertEqual(response.status, status)
        self.assertEqual(self.actions, ['context.save'])

    async def test_json_duplicates_constants_wrong_type_compression_and_large_body_rejected(self):
        await self.login()
        for raw in ('{"action":"ask","action":"context.save"}', '[1]', '{"payload":NaN}', '{"x":Infinity}'):
            response = await self.request('/api/v1/actions', method='POST', raw=raw,
                headers={**self.authorized(),'Content-Type':'application/json'})
            self.assertEqual(response.status, 400)
        response = await self.request('/api/v1/actions', method='POST', body=self.action_body(),
                                      headers={**self.authorized(),'Content-Encoding':'identity, gzip'})
        self.assertEqual(response.status, 400)
        response = await self.request('/api/v1/actions', method='POST', raw='x'*16385,
            headers={**self.authorized(),'Content-Type':'application/json'})
        self.assertEqual(response.status, 413)
        self.service.action.assert_not_awaited()

    async def test_query_duplicates_unknown_fields_and_post_query_are_rejected(self):
        await self.login()
        for path in ('/api/v1/bootstrap?source=all&source=gmail', '/api/v1/bootstrap?token=secret'):
            response = await self.request(path, headers=self.authorized())
            self.assertEqual(response.status, 400)
        response = await self.request('/api/v1/actions?ignored=yes', method='POST', body=self.action_body(), headers=self.authorized())
        self.assertEqual(response.status, 400)
        self.service.screen.assert_not_awaited()
        self.service.action.assert_not_awaited()

    async def test_owner_revoked_while_screen_waits_does_not_leak_late_response(self):
        await self.login()
        async def changed(*args):
            self.owner = 202
            return {'private':'SYNTHETIC_LATE_PRIVATE'}, 1
        self.service.screen.side_effect = changed
        response = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(response.status, 401)
        self.assertNotIn('SYNTHETIC_LATE_PRIVATE', await response.text())

    async def test_fixed_errors_and_no_provider_details_or_tracebacks(self):
        await self.login()
        self.service.screen.side_effect = RuntimeError('SYNTHETIC_PRIVATE_PROVIDER_RESPONSE')
        response = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(response.status, 503)
        self.assertNotIn('SYNTHETIC_PRIVATE', await response.text())
        self.assertNotIn('Traceback', await response.text())

    async def test_claude_budget_http_errors_are_fixed_and_do_not_repeat_service(self):
        from claude_budget import ClaudeBudgetError
        await self.login()
        for reason,code,status in (('claude_monthly_limit','claude_budget',429),
                ('SYNTHETIC_PRIVATE_REASON','claude_accounting',503)):
            self.service.screen.reset_mock()
            self.service.screen.side_effect=ClaudeBudgetError(reason)
            response=await self.request('/api/v1/bootstrap',headers=self.authorized())
            self.assertEqual(response.status,status)
            payload=await response.json()
            self.assertEqual(payload['error']['code'],code)
            self.assertNotIn('SYNTHETIC_PRIVATE',await response.text())
            self.assertNotIn('Traceback',await response.text())
            self.service.screen.assert_awaited_once()

    async def test_static_allowlist_traversal_and_demo_are_not_served(self):
        for path in ('/miniapp/index.html','/miniapp/app.mjs','/miniapp/api.mjs','/miniapp/style.css','/'):
            response = await self.request(path)
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.text(), 'synthetic-public-asset')
            self.assertIn("default-src 'none'", response.headers['Content-Security-Policy'])
            self.assertEqual(response.headers['X-Content-Type-Options'], 'nosniff')
        for path in ('/miniapp/demo.mjs','/miniapp/CONTRACT.md','/miniapp/%2e%2e%2fsecret.txt',
                     '/miniapp/%252e%252e%252fsecret.txt','/miniapp/.env','/secret.txt'):
            response = await self.client.get(URL(path, encoded=True), headers={'Host':HOST})
            self.assertEqual(response.status, 404)
            self.assertNotIn('SYNTHETIC_SECRET', await response.text())
            self.assertNotIn('SYNTHETIC_DEMO', await response.text())
        response = await self.request('/miniapp/?demo=1')
        self.assertEqual(response.status, 200)
        self.assertNotIn('SYNTHETIC_DEMO', await response.text())

    async def test_static_size_bound_and_host_rejection(self):
        (self.path/'assets'/'style.css').write_bytes(b'x'*(server.MAX_ASSET_BYTES+1))
        response = await self.request('/miniapp/style.css')
        self.assertEqual(response.status, 503)
        response = await self.request('/miniapp/app.mjs', headers={'Host':'attacker.example.test'})
        self.assertEqual(response.status, 403)

    async def test_authenticated_api_rate_bound_precedes_service_work(self):
        await self.login()
        for _ in range(120):
            response = await self.request('/api/v1/bootstrap', headers=self.authorized())
            self.assertEqual(response.status, 200)
            await response.read()
        response = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(response.status, 429)
        self.assertEqual(self.service.screen.await_count, 120)

    async def test_unauthenticated_noise_does_not_consume_owner_api_or_login_quota(self):
        for number in range(130):
            response = await self.request('/api/v1/bootstrap', headers={
                'X-Forwarded-For': str(number), 'Forwarded': 'for=attacker'})
            self.assertEqual(response.status, 401)
            await response.read()
        for _ in range(25):
            response = await self.request('/api/v1/session', method='POST', body={'init_data': 'invalid'})
            self.assertEqual(response.status, 401)
            await response.read()
        await self.login()
        response = await self.request('/api/v1/bootstrap', headers=self.authorized())
        self.assertEqual(response.status, 200)
        self.assertEqual(self.service.screen.await_count, 1)

    async def test_public_login_slots_do_not_block_authenticated_owner(self):
        from multidict import CIMultiDict
        from aiohttp import web
        await self.login()
        release, entered = asyncio.Event(), asyncio.Queue()
        async def waiting(_request):
            entered.put_nowait(True)
            await release.wait()
            return web.json_response({'synthetic': True})
        request = SimpleNamespace(method='POST', path='/api/v1/session', host=HOST,
            headers=CIMultiDict({'Host': HOST, 'Origin': ORIGIN}), cookies={})
        middleware = self.app.middlewares[0]
        tasks = [asyncio.create_task(middleware(request, waiting)) for _ in range(4)]
        try:
            for _ in range(4):
                await asyncio.wait_for(entered.get(), 5)
            response = await middleware(request, waiting)
            self.assertEqual(response.status, 429)
            response = await self.request('/api/v1/bootstrap', headers=self.authorized())
            self.assertEqual(response.status, 200)
        finally:
            release.set()
            responses = await asyncio.gather(*tasks)
            self.assertTrue(all(response.status == 200 for response in responses))

    async def test_concurrency_bound_releases_slots_after_completion(self):
        await self.login()
        release, entered = asyncio.Event(), asyncio.Queue()
        async def waiting(*args):
            entered.put_nowait(True)
            await release.wait()
            return {'done':True}, 1
        self.service.screen.side_effect = waiting
        tasks = [asyncio.create_task(self.request('/api/v1/bootstrap',headers=self.authorized())) for _ in range(4)]
        try:
            for _ in range(4): await asyncio.wait_for(entered.get(), 5)
            response = await self.request('/api/v1/bootstrap',headers=self.authorized())
            self.assertEqual(response.status, 429)
        finally:
            release.set()
            responses = await asyncio.gather(*tasks)
            self.assertTrue(all(response.status == 200 for response in responses))
        response = await self.request('/api/v1/bootstrap',headers=self.authorized())
        self.assertEqual(response.status, 200)

    async def test_offline_registry_grants_only_its_live_socket_and_revokes_on_close(self):
        address = (self.client.server.host, self.client.server.port)
        self.assertTrue(http_loopback_fixture.permits(address))
        for other in (('localhost', address[1]), ('127.0.0.2', address[1]),
                      ('127.0.0.1', address[1]+1), ('127.0.0.1',443), ('example.test',443)):
            self.assertFalse(http_loopback_fixture.permits(other))
        with self.assertRaises(AssertionError):
            http_loopback_fixture.register(SimpleNamespace(is_serving=lambda: True))
        await self.client.close()
        self.assertFalse(http_loopback_fixture.permits(address))

    def enable_voice(self):
        for active in (patch.object(storage, 'DB_PATH', self.state.path),
                       patch.dict('os.environ', {'SECRETARY_VOICE_ENABLED': '1'}),
                       patch('miniapp_voice.shutil.which', side_effect=lambda name: '/synthetic/' + name)):
            active.start(); self.addCleanup(active.stop)
        self.decode_voice = AsyncMock(return_value=(b'NORMALIZED WAV', BrowserAudio(1, 1)))
        self.transcribe_voice = AsyncMock(return_value='Синтетический текст')
        self.service.voice = MiniAppVoice(owner=lambda: self.owner, guard=self.guard,
            transcribe=self.transcribe_voice, decode=self.decode_voice)

    async def test_voice_large_multipart_succeeds_only_on_explicit_authenticated_route(self):
        self.enable_voice()
        await self.login()
        raw, mime = browser_form(b'VOICE' * 12000)
        response = await self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
            headers={**self.authorized(), 'Content-Type': mime})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())['data'], {'text': 'Синтетический текст'})
        self.assertIn('microphone=(self)', response.headers['Permissions-Policy'])
        self.assertIn('media-src blob:', response.headers['Content-Security-Policy'])
        self.assertEqual(self.actions, [])
        self.transcribe_voice.assert_awaited_once()
        replay = await self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
            headers={**self.authorized(), 'Content-Type': mime})
        self.assertEqual(replay.status, 409)
        self.assertEqual(self.transcribe_voice.await_count, 1)
        response = await self.request('/api/v1/actions', method='POST',
            body={**self.action_body('large'), 'payload': {'text': 'x' * 20000}}, headers=self.authorized())
        self.assertEqual(response.status, 413)

    async def test_voice_auth_failures_never_decode_or_send_to_provider(self):
        self.enable_voice()
        await self.login()
        raw, mime = browser_form()
        for extra, status in (({'Cookie': ''}, 401), ({'X-CSRF-Token': ''}, 403),
                              ({'Origin': 'https://evil.example.test'}, 403),
                              ({'Host': 'evil.example.test'}, 403)):
            response = await self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
                headers={**self.authorized(), 'Content-Type': mime, **extra})
            self.assertEqual(response.status, status)
        self.owner = 202
        response = await self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
            headers={**self.authorized(), 'Content-Type': mime})
        self.assertEqual(response.status, 401)
        self.decode_voice.assert_not_awaited(); self.transcribe_voice.assert_not_awaited()

    async def test_voice_invalid_type_encoding_fields_or_oversize_never_reaches_asr(self):
        self.enable_voice()
        await self.login()
        raw, mime = browser_form()
        for content, extra, status in ((raw, {'Content-Type': 'application/json'}, 400),
                (raw, {'Content-Encoding': 'gzip'}, 400),
                (browser_form(purpose='calendar.confirm')[0], {}, 400),
                (browser_form(b'x' * (5 * 1024 * 1024 + 1))[0], {}, 413)):
            response = await self.request('/api/v1/voice/transcribe', method='POST', raw=content,
                headers={**self.authorized(), 'Content-Type': mime, **extra})
            self.assertEqual(response.status, status)
        self.decode_voice.assert_not_awaited(); self.transcribe_voice.assert_not_awaited()

    async def test_voice_inflight_keeps_emergency_action_reachable_and_rejects_second(self):
        self.enable_voice()
        await self.login()
        entered, finish = asyncio.Event(), asyncio.Event()
        async def blocked(*args):
            entered.set(); await finish.wait(); return 'Готово'
        self.transcribe_voice.side_effect = blocked
        raw, mime = browser_form()
        first = asyncio.create_task(self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
            headers={**self.authorized(), 'Content-Type': mime}))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            response = await self.request('/api/v1/voice/transcribe', method='POST', raw=raw,
                headers={**self.authorized(), 'Content-Type': mime})
            self.assertEqual(response.status, 409)
            response = await self.request('/api/v1/actions', method='POST', body=self.action_body('during-voice'),
                headers=self.authorized())
            self.assertEqual(response.status, 200)
        finally:
            finish.set()
            self.assertEqual((await first).status, 200)


class MiniAppConfigurationTests(unittest.TestCase):
    def test_only_exact_configured_origins_are_accepted(self):
        self.assertEqual(server.validate_origin(ORIGIN+'/'), ORIGIN)
        self.assertEqual(server.validate_origin('http://127.0.0.1:8080',local_test=True), 'http://127.0.0.1:8080')
        for value in ('http://example.test','https://user:pass@example.test','https://example.test/path',
                      'https://example.test?secret=value','https://example.test#fragment',
                      'https://example.test:8443','https://example.test\nevil','https://example.test\\evil'):
            with self.assertRaises(auth.MiniAppError): server.validate_origin(value)
        with self.assertRaises(auth.MiniAppError):
            server.validate_origin('http://example.test:8080',local_test=True)


class MiniAppStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_or_failed_optional_server_leaves_telegram_available(self):
        application = SimpleNamespace(bot_data={})
        callback = AsyncMock(side_effect=RuntimeError('SYNTHETIC_PRIVATE_STARTUP_DETAIL'))
        with patch.object(server, '_start_miniapp', callback), patch.dict('os.environ',{'SECRETARY_MINIAPP_ENABLED':'0'}):
            await server.start_miniapp(application)
            callback.assert_not_awaited()
            self.assertEqual(application.bot_data['miniapp_status'],'disabled')
        output = io.StringIO()
        with patch.object(server, '_start_miniapp', callback), patch.dict('os.environ',{'SECRETARY_MINIAPP_ENABLED':'1'}), redirect_stdout(output):
            await server.start_miniapp(application)
        self.assertEqual(application.bot_data['miniapp_status'],'unavailable')
        self.assertNotIn('SYNTHETIC_PRIVATE', output.getvalue())

    async def test_successful_optional_server_is_reported_ready(self):
        application = SimpleNamespace(bot_data={})
        with patch.object(server, '_start_miniapp', AsyncMock()), patch.dict('os.environ',{'SECRETARY_MINIAPP_ENABLED':'1'}):
            await server.start_miniapp(application)
        self.assertEqual(application.bot_data['miniapp_status'],'ready')


if __name__ == '__main__': unittest.main()
