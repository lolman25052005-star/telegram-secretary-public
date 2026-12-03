"""Optional same-origin HTTP endpoint; disabled until an HTTPS origin is configured."""
import asyncio
import json
import logging
import os
from pathlib import Path
import re
import time
from functools import partial
from urllib.parse import urlsplit

from aiohttp import web
from miniapp_auth import MiniAppError, Sessions, unique_object
from abuse_limits import AbuseRejected
from claude_budget import ClaudeBudgetError

COOKIE = '__Host-secretary'
ASSETS = {'index.html': 'text/html', 'style.css': 'text/css',
          'app.mjs': 'text/javascript', 'api.mjs': 'text/javascript', 'personalization.mjs': 'text/javascript',
          'voice.mjs': 'text/javascript', 'timing.mjs': 'text/javascript', 'contacts.mjs': 'text/javascript',
          'academic.mjs': 'text/javascript', 'exports.mjs': 'text/javascript',
          'assistant.mjs': 'text/javascript', 'speech.mjs': 'text/javascript'}
ASSET_DIRECTORY = Path(__file__).parent / 'miniapp'
MAX_ASSET_BYTES = 524288
JSON_DUMPS = partial(json.dumps, ensure_ascii=False)


def validate_origin(origin, *, local_test=False):
    try:
        if not isinstance(origin, str) or len(origin) > 2048 or any(ord(c) <= 32 or c == '\\' for c in origin):
            raise ValueError
        parsed = urlsplit(origin)
        valid = (parsed.scheme == 'https' and parsed.hostname and not parsed.username
                 and not parsed.password and parsed.path in ('', '/')
                 and not parsed.query and not parsed.fragment and parsed.port in {None, 443}
                 and re.fullmatch(r'[A-Za-z0-9.-]+', parsed.hostname) is not None)
        if local_test:
            valid = (parsed.scheme == 'http' and parsed.hostname in {'127.0.0.1', 'localhost'}
                     and parsed.port and not parsed.username and not parsed.password
                     and not parsed.query and not parsed.fragment and parsed.path in ('', '/'))
        if not valid: raise ValueError
        return f'{parsed.scheme}://{parsed.netloc}'
    except Exception:
        raise MiniAppError('invalid_origin') from None


def create_app(service, sessions, origin, *, local_test=False):
    origin = validate_origin(origin, local_test=local_test)
    host = urlsplit(origin).netloc
    attempts = []
    active = set()
    public_active = set()
    archive_active = False

    @web.middleware
    async def protect(request, handler):
        # Never reflect arbitrary request text, URLs or provider exceptions.
        try:
            for name in ('Host', 'Origin', 'X-CSRF-Token'):
                if len(request.headers.getall(name, [])) > 1:
                    raise MiniAppError('forbidden', 403)
            if request.host != host:
                raise MiniAppError('forbidden', 403)
            if request.method not in {'GET', 'POST'}:
                raise MiniAppError('forbidden', 403)
            if request.path.startswith('/api/'):
                if request.method == 'POST' and request.headers.get('Origin') != origin:
                    raise MiniAppError('forbidden', 403)
                if request.method == 'GET' and request.headers.get('Origin') not in (None, origin):
                    raise MiniAppError('forbidden', 403)
                if request.headers.get('Sec-Fetch-Site') == 'cross-site':
                    raise MiniAppError('forbidden', 403)
                session_exchange = request.method == 'POST' and request.path == '/api/v1/session'
                identity = None
                if session_exchange:
                    existing = cookie(request, optional=True)
                    if existing is not None:
                        try:
                            identity = sessions.get(existing)
                        except MiniAppError:
                            pass  # Fresh signed initData may replace an expired cookie.
                else:
                    csrf = request.headers.get('X-CSRF-Token')
                    if request.method == 'POST' and csrf is None:
                        raise MiniAppError('forbidden', 403)
                    identity = sessions.get(cookie(request), csrf)
                    if request.method == 'GET' and csrf is None:
                        raise MiniAppError('forbidden', 403)
                if identity is not None:
                    service.guard(identity)
                    now = time.monotonic()
                    attempts[:] = [stamp for stamp in attempts if stamp > now - 60]
                    if len(attempts) >= 120:
                        raise MiniAppError('rate_limited', 429)
                    attempts.append(now)
                # Anonymous login bodies cannot occupy the owner's API slots or
                # quota. No client-supplied Forwarded/X-Forwarded-For is trusted.
                lane = active if identity is not None else public_active
                if len(lane) >= 4:
                    raise MiniAppError('busy', 429)
                task = asyncio.current_task()
                lane.add(task)
                try:
                    async with asyncio.timeout(100 if identity is not None else 10):
                        response = await handler(request)
                finally:
                    lane.discard(task)
            else:
                response = await handler(request)
        except ClaudeBudgetError as exc:
            code = 'claude_budget' if exc.reason == 'claude_monthly_limit' else 'claude_accounting'
            response = web.json_response({'error': {'code': code,
                'message': 'Запрос остановлен проверкой бюджета Claude.'}}, status=429 if code == 'claude_budget' else 503)
        except AbuseRejected:
            response = web.json_response({'error': {'code': 'rate_limited',
                'message': 'Достигнут защитный лимит обработки. Попробуйте позже.'}}, status=429)
        except MiniAppError as exc:
            response = web.json_response({'error': {'code': exc.code, 'message': 'Не удалось выполнить действие.'}}, status=exc.status)
        except web.HTTPException as exc:
            response = web.json_response({'error': {'code': 'invalid_request', 'message': 'Недопустимый запрос.'}}, status=exc.status)
        except asyncio.CancelledError:
            raise
        except Exception:
            response = web.json_response({'error': {'code': 'unavailable', 'message': 'Сервис временно недоступен.'}}, status=503)
        response.headers.update({'Cache-Control': 'no-store', 'Pragma': 'no-cache',
            'Referrer-Policy': 'no-referrer', 'X-Content-Type-Options': 'nosniff',
            'Permissions-Policy': 'camera=(), microphone=(self), geolocation=()',
            'Content-Security-Policy': "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self' 'unsafe-inline'; img-src 'self' data:; media-src blob:; connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors https://web.telegram.org https://*.web.telegram.org"})
        if not local_test:
            response.headers['Strict-Transport-Security'] = 'max-age=31536000'
        return response

    async def body(request):
        if (request.content_type != 'application/json' or request.query_string
                or request.headers.get('Content-Encoding', 'identity') != 'identity'):
            raise MiniAppError('invalid_request')
        try:
            raw = await request.read()
            if len(raw) > 16384: raise ValueError
            data = json.loads(raw, object_pairs_hook=unique_object,
                              parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
            if type(data) is not dict: raise ValueError
            return data
        except web.HTTPRequestEntityTooLarge:
            raise
        except Exception:
            raise MiniAppError('invalid_request') from None

    async def exchange(request):
        data = await body(request)
        if set(data) != {'init_data'}: raise MiniAppError('invalid_request')
        existing = cookie(request, optional=True)
        token, csrf = sessions.exchange(data['init_data'], existing_token=existing)
        response = web.json_response({'data': {'csrf_token': csrf}, 'revision': 0})
        if token != existing:
            response.set_cookie(COOKIE, token, httponly=True, secure=not local_test,
                                samesite='Strict' if local_test else 'None', partitioned=not local_test,
                                max_age=Sessions.TTL, path='/')
        # A continued session keeps its original browser cookie expiration too.
        # Returning Set-Cookie with a new Max-Age here would imply a sliding lease.
        return response

    def cookie(request, *, optional=False):
        headers = request.headers.getall('Cookie', [])
        matches = re.findall(r'(?:^|;)\s*' + re.escape(COOKIE) + r'\s*=', ';'.join(headers))
        if optional and not matches:
            return None
        if len(matches) != 1:
            raise MiniAppError('unauthorized', 401)
        return request.cookies.get(COOKIE)

    async def screen(request):
        identity = sessions.get(cookie(request))
        allowed = {'offset', 'query', 'search', 'id', 'scope', 'source', 'view', 'dialog', 'recipient',
                   'category', 'connection', 'fact_offset', 'request', 'uncategorized'}
        if any(k not in allowed or len(request.query.getall(k)) != 1 for k in request.query):
            raise MiniAppError('invalid_request')
        data, version = await service.screen(identity, request.match_info['screen'], dict(request.query))
        service.guard(identity)
        return web.json_response({'data': data, 'revision': version}, dumps=JSON_DUMPS)

    async def actions(request):
        csrf = request.headers.get('X-CSRF-Token')
        if csrf is None: raise MiniAppError('forbidden', 403)
        identity = sessions.get(cookie(request), csrf)
        data = await body(request)
        if set(data) - {'action', 'payload', 'revision', 'idempotency_key'}:
            raise MiniAppError('invalid_request')
        value, version = await service.action(identity, data.get('action'), data.get('payload'),
                                               data.get('revision'), data.get('idempotency_key'))
        service.guard(identity)
        return web.json_response({'data': value, 'revision': version}, dumps=JSON_DUMPS)

    async def speech(request):
        identity = sessions.get(cookie(request), request.headers.get('X-CSRF-Token'))
        service.guard(identity)
        data = await body(request)
        if set(data) != {'answer_id'}:
            raise MiniAppError('invalid_request')
        audio = await service.speak_answer(identity, data['answer_id'])
        service.guard(identity)
        return web.Response(body=audio.data, content_type=audio.content_type,
                            headers={'X-Synthetic-Audio': 'true'})

    async def voice(request):
        # Authenticate before reading even one audio byte. Only this route has
        # a larger body ceiling; ordinary JSON remains capped at 16 KiB.
        from miniapp_voice import MAX_MULTIPART, parse_upload
        csrf = request.headers.get('X-CSRF-Token')
        if csrf is None:
            raise MiniAppError('forbidden', 403)
        identity = sessions.get(cookie(request), csrf)
        service.guard(identity)
        if (request.query_string or len(request.headers.getall('Content-Type', [])) != 1
                or request.content_type != 'multipart/form-data'
                or request.headers.get('Content-Encoding', 'identity') != 'identity'):
            raise MiniAppError('invalid_request')
        if request.content_length is not None and request.content_length > MAX_MULTIPART:
            raise MiniAppError('voice_size_limit', 413)
        async with service.voice.admit(identity):
            # One admitted job owns upload, decoding and ASR; no waiting queue.
            # Parsing from a bounded buffer avoids multipart preamble/part floods.
            try:
                async with asyncio.timeout(20):
                    raw = await request.clone(client_max_size=MAX_MULTIPART).read()
            except web.HTTPRequestEntityTooLarge:
                raise MiniAppError('voice_size_limit', 413) from None
            except TimeoutError:
                raise MiniAppError('voice_failed', 503) from None
            service.guard(identity)
            data, mime, purpose, request_id = parse_upload(raw, request.headers['Content-Type'])
            text = await service.voice.process(identity, data, mime, purpose, request_id)
        service.guard(identity)
        return web.json_response({'data': {'text': text}, 'revision': 0})

    async def archive_import(request):
        nonlocal archive_active
        from miniapp_archive import MAX_MULTIPART, parse_upload
        csrf = request.headers.get('X-CSRF-Token')
        if csrf is None:
            raise MiniAppError('forbidden', 403)
        identity = sessions.get(cookie(request), csrf)
        service.guard(identity)
        if (request.query_string or len(request.headers.getall('Content-Type', [])) != 1
                or request.content_type != 'multipart/form-data'
                or request.headers.get('Content-Encoding', 'identity') != 'identity'):
            raise MiniAppError('invalid_request')
        if request.content_length is not None and request.content_length > MAX_MULTIPART:
            raise MiniAppError('archive_size_limit', 413)
        # Authenticate before buffering. A single upload slot bounds memory and
        # leaves emergency actions reachable; there is no waiting upload queue.
        if archive_active:
            raise MiniAppError('busy', 409)
        archive_active = True
        try:
            try:
                async with asyncio.timeout(20):
                    raw = await request.clone(client_max_size=MAX_MULTIPART).read()
            except web.HTTPRequestEntityTooLarge:
                raise MiniAppError('archive_size_limit', 413) from None
            except TimeoutError:
                raise MiniAppError('archive_failed', 503) from None
            service.guard(identity)
            data, recipients, request_id = parse_upload(raw, request.headers['Content-Type'])
            result = await service.import_archive(identity, data, recipients, request_id)
            service.guard(identity)
            return web.json_response({'data': result, 'revision': 0})
        finally:
            archive_active = False

    async def static(request):
        name = request.match_info.get('asset', 'index.html')
        if name not in ASSETS: raise MiniAppError('not_found', 404)
        path = ASSET_DIRECTORY / name
        if ASSET_DIRECTORY.is_symlink() or path.is_symlink() or not path.is_file():
            raise MiniAppError('not_found', 404)
        with path.open('rb') as stream:
            content = stream.read(MAX_ASSET_BYTES + 1)
        if len(content) > MAX_ASSET_BYTES:
            raise MiniAppError('unavailable', 503)
        return web.Response(body=content, content_type=ASSETS[name], charset='utf-8')

    app = web.Application(middlewares=[protect], client_max_size=16384)
    app.router.add_post('/api/v1/session', exchange)
    app.router.add_post('/api/v1/actions', actions)
    app.router.add_post('/api/v1/voice/transcribe', voice)
    app.router.add_post('/api/v1/speech', speech)
    app.router.add_post('/api/v1/archive/import', archive_import)
    app.router.add_get('/api/v1/{screen}', screen)
    app.router.add_get('/', static)
    app.router.add_get('/miniapp/', static)
    app.router.add_get('/miniapp/{asset}', static)
    return app


async def start_miniapp(application, *, summary_callback=None):
    if os.getenv('SECRETARY_MINIAPP_ENABLED', '0') != '1':
        application.bot_data['miniapp_status'] = 'disabled'
        return
    try:
        await _start_miniapp(application, summary_callback=summary_callback)
        application.bot_data['miniapp_status'] = 'ready'
    except asyncio.CancelledError:
        raise
    except Exception:
        application.bot_data['miniapp_status'] = 'unavailable'
        print('Mini App startup unavailable; Telegram chat remains active.')


async def _start_miniapp(application, *, summary_callback=None):
    from config import TELEGRAM_BOT_TOKEN
    from owner_commands import configured_owner, context_store, policy_from_environment
    from google_runtime import current_service
    from miniapp_service import MiniAppService
    async def transcribe(data, info):
        # Existing configured provider/client, loaded only after explicit upload
        # and durable quota reservation. No new credential or model selection.
        from ai import transcribe_voice
        return await transcribe_voice(data, info)
    origin = validate_origin(os.getenv('SECRETARY_MINIAPP_ORIGIN', ''))
    # The bridge deployment uses 0.0.0.0 only inside the isolated container;
    # compose publishes no HTTP port. The local default remains loopback.
    bind = os.getenv('SECRETARY_MINIAPP_BIND', '127.0.0.1')
    if bind not in {'127.0.0.1', '0.0.0.0'}:
        raise MiniAppError('invalid_bind')
    service = MiniAppService(application, current_owner=configured_owner,
        google_service=lambda: current_service(application), context_store=context_store,
        owner_policy=policy_from_environment, summary_callback=summary_callback,
        voice_transcribe=transcribe)
    from speech_output import shared_speech_output
    service.speech=shared_speech_output(application)
    sessions = Sessions(TELEGRAM_BOT_TOKEN, application.bot.id, configured_owner)
    # HTTP parser exceptions can contain fragments of untrusted requests.
    # Runtime startup uses a separate fixed status; request bodies never enter logs.
    request_logger = logging.Logger('secretary.miniapp.http')
    request_logger.addHandler(logging.NullHandler())
    request_logger.propagate = False
    web_app = create_app(service, sessions, origin)
    async def clear_speech(_app):
        if service.speech is not None:
            service.speech.clear_cache()
    web_app.on_cleanup.append(clear_speech)
    runner = web.AppRunner(web_app, access_log=None,
        logger=request_logger,
        shutdown_timeout=10, handler_cancellation=False, auto_decompress=False,
        max_line_size=8192, max_field_size=8192)
    try:
        await runner.setup()
        await web.TCPSite(runner, bind, 8080).start()
    except BaseException:
        await runner.cleanup()
        raise
    application.bot_data['miniapp_runner'] = runner


async def stop_miniapp(application):
    runner = application.bot_data.pop('miniapp_runner', None)
    if runner is not None:
        await runner.cleanup()
