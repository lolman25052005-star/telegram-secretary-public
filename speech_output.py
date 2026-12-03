"""One explicit owner playback request, bounded PCM and no automatic paid retry."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import inspect
import io
import time
import wave

import httpx

from speech_budget import MODEL, VOICE, MAX_TEXT, SpeechBudget, SpeechError, identity, quote, require

SAMPLE_RATE = 24000
MAX_SECONDS = 120
MAX_PCM_BYTES = SAMPLE_RATE * 2 * MAX_SECONDS
MAX_WAV_BYTES = MAX_PCM_BYTES + 44
REQUEST_SECONDS = 30
CACHE_ENTRIES = 3
CACHE_SECONDS = 600
ENDPOINT = 'https://api.openai.com/v1/audio/speech'


@dataclass(frozen=True)
class SpeechAudio:
    data: bytes
    duration_seconds: float
    content_type: str = 'audio/wav'
    synthetic: bool = True


def pcm_audio(pcm):
    require(type(pcm) is bytes and 0 < len(pcm) <= MAX_PCM_BYTES and len(pcm) % 2 == 0,
            'speech_invalid_audio')
    require(not pcm.startswith((b'RIFF', b'OggS', b'ID3', b'<html')), 'speech_invalid_audio')
    output = io.BytesIO()
    with wave.open(output, 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(SAMPLE_RATE)
        stream.writeframes(pcm)
    data = output.getvalue()
    require(len(data) <= MAX_WAV_BYTES, 'speech_invalid_audio')
    return SpeechAudio(data, len(pcm) / (SAMPLE_RATE * 2))


class SpeechOutput:
    def __init__(self, budget, *, api_key, transport=None, clock=None):
        require(isinstance(api_key, str) and bool(api_key) and '\n' not in api_key and '\r' not in api_key,
                'speech_configuration')
        self.budget = budget
        self._api_key = api_key
        self._transport = transport
        self._clock = clock or time.monotonic
        self._lock = asyncio.Lock()
        self._cache = OrderedDict()
        self._cache_timers = {}

    @property
    def available(self):
        return self.budget.enabled

    async def _current(self, callback):
        try:
            value = callback()
            if inspect.isawaitable(value):
                value = await value
            require(value is True, 'speech_stale')
        except asyncio.CancelledError:
            raise
        except Exception:
            self.clear_cache()
            raise SpeechError('speech_stale') from None

    def _drop(self, key):
        self._cache.pop(key, None)
        timer = self._cache_timers.pop(key, None)
        if timer is not None:
            timer.cancel()

    def _cached(self, key, fingerprint):
        now = self._clock()
        for stale in [k for k, (_, _, expiry) in self._cache.items() if expiry <= now]:
            self._drop(stale)
        cached = self._cache.get(key)
        if cached:
            if cached[0] != fingerprint:
                self._drop(key)
                raise SpeechError('speech_stale')
            self._cache.move_to_end(key)
            return cached[1]
        return None

    async def _generate(self, text, current):
        transport = self._transport or httpx.AsyncHTTPTransport(retries=0)
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(20),
                                    follow_redirects=False, trust_env=False) as client:
            await self._current(current)
            async with client.stream('POST', ENDPOINT,
                    headers={'Authorization': 'Bearer ' + self._api_key, 'Accept-Encoding': 'identity'},
                    json={'model': MODEL, 'voice': VOICE, 'input': text, 'response_format': 'pcm'}) as response:
                if response.status_code != 200:
                    raise SpeechError('speech_provider_error', http_status=response.status_code)
                mime = response.headers.get('content-type', '').split(';', 1)[0].strip().lower()
                require(mime in {'audio/pcm', 'audio/x-pcm', 'application/octet-stream'}, 'speech_invalid_audio')
                require(response.headers.get('content-encoding', 'identity').lower() == 'identity',
                        'speech_invalid_audio')
                length = response.headers.get('content-length')
                if length is not None:
                    require(length.isascii() and length.isdigit() and len(length) <= 10
                            and 0 < int(length) <= MAX_PCM_BYTES, 'speech_invalid_audio')
                chunks, size = [], 0
                async for chunk in response.aiter_raw(chunk_size=8192):
                    size += len(chunk)
                    require(size <= MAX_PCM_BYTES, 'speech_invalid_audio')
                    chunks.append(chunk)
                if length is not None:
                    require(size == int(length), 'speech_invalid_audio')
                return pcm_audio(b''.join(chunks))

    async def speak(self, owner_id, answer_id, text, *, current):
        key = identity(owner_id, answer_id)
        fingerprint, _ = quote(text)
        require(callable(current), 'speech_invalid')
        await self._current(current)
        require(self.budget.enabled, 'speech_disabled')
        cached = self._cached(key, fingerprint)
        if cached:
            await self._current(current)
            return cached
        require(not self._lock.locked(), 'speech_busy')
        attempt = None
        async with self._lock:
            try:
                await self._current(current)
                attempt = self.budget.reserve(owner_id, answer_id, text)
                async with asyncio.timeout(REQUEST_SECONDS):
                    audio = await self._generate(text, current)
                    await self._current(current)
                self.budget.complete(attempt)
                await self._current(current)
                self._cache[key] = (fingerprint, audio, self._clock() + CACHE_SECONDS)
                self._cache_timers[key] = asyncio.get_running_loop().call_later(CACHE_SECONDS, self._drop, key)
                self._cache.move_to_end(key)
                while len(self._cache) > CACHE_ENTRIES:
                    self._drop(next(iter(self._cache)))
                return audio
            except asyncio.CancelledError:
                self.budget.uncertain(attempt)
                raise
            except SpeechError as error:
                self.budget.uncertain(attempt, reason=error.reason, http_status=error.http_status)
                raise
            except TimeoutError:
                self.budget.uncertain(attempt, reason='speech_timeout')
                raise SpeechError('speech_timeout') from None
            except Exception:
                self.budget.uncertain(attempt)
                raise SpeechError('speech_unavailable') from None

    def clear_cache(self):
        for key in tuple(self._cache):
            self._drop(key)

    def discard(self,owner_id,answer_id):
        self._drop(identity(owner_id,answer_id))


def shared_speech_output(application):
    """One limiter/cache/budget for owner playback and Business deliveries."""
    if 'speech_output' in application.bot_data:return application.bot_data['speech_output']
    import os
    import storage
    from runtime_config import read_secret
    output=None
    try:
        if os.environ.get('SECRETARY_SPEECH_ENABLED','0')!='0':
            output=create_speech_output(storage.DB_PATH,api_key=read_secret('OPENAI_API_KEY'),environ=os.environ)
    except Exception:print('Speech output unavailable; text remains active.')
    application.bot_data['speech_output']=output
    return output


def create_speech_output(path, *, api_key, environ):
    """Trusted startup only; no secrets are read here and no provider call occurs."""
    enabled = environ.get('SECRETARY_SPEECH_ENABLED', '0')
    require(enabled in ('0', '1'), 'speech_configuration')
    if enabled == '0':
        return None
    budget = SpeechBudget(path,
        monthly_limit_usd=environ.get('SECRETARY_SPEECH_MONTHLY_USD', '0'),
        window_id=environ.get('SECRETARY_SPEECH_WINDOW_ID', ''),
        window_limit_usd=environ.get('SECRETARY_SPEECH_WINDOW_USD', '0'),
        window_until=environ.get('SECRETARY_SPEECH_WINDOW_UNTIL'))
    require(budget.enabled, 'speech_disabled')
    output = SpeechOutput(budget, api_key=api_key)
    budget.initialize()
    return output
