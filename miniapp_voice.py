"""Explicit owner-only browser transcription; no text action or audio archive.

Decode a bounded prefix locally, charge actual samples durably, then call the
existing ASR adapter once. Browser data, MIME and claimed duration are untrusted.
"""
import asyncio
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from email.policy import default
import hashlib
import io
import json
import math
import os
import re
import shutil
import sqlite3
import time
import wave

import storage
from miniapp_auth import MiniAppError, VerifiedMiniAppIdentity

MAX_AUDIO = 5 * 1024 * 1024
MAX_MULTIPART = 6 * 1024 * 1024
MAX_SECONDS = 60
DAILY_SECONDS = 180
DAILY_ATTEMPTS = 12
TRANSCRIBE_SECONDS = 30
SAMPLE_RATE = 16000
MAX_PCM = (MAX_SECONDS + 1) * SAMPLE_RATE * 2
FORMATS = {'audio/webm': 'matroska', 'audio/ogg': 'ogg', 'audio/mp4': 'mov',
           'audio/wav': 'wav', 'audio/x-wav': 'wav'}
CODECS = {'opus', 'vorbis', 'aac', 'pcm_s16le', 'pcm_s24le', 'pcm_f32le', 'pcm_u8', 'pcm_s32le'}


def parse_upload(raw, content_type):
    """Exactly three bounded form parts; never process a client filename."""
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_MULTIPART:
        raise MiniAppError('voice_size_limit', 413)
    if not isinstance(content_type, str) or len(content_type) > 300:
        raise MiniAppError('invalid_request')
    try:
        header = BytesHeaderParser(policy=default).parsebytes(('Content-Type: ' + content_type + '\r\n\r\n').encode('ascii'))
    except UnicodeError:
        raise MiniAppError('invalid_request') from None
    boundary = header.get_boundary()
    if header.get_content_type() != 'multipart/form-data' or not isinstance(boundary, str) or not re.fullmatch(r'[A-Za-z0-9\-]{1,70}', boundary):
        raise MiniAppError('invalid_request')
    chunks = raw.split(b'--' + boundary.encode('ascii'))
    if len(chunks) != 5 or chunks[0] or chunks[-1] not in (b'--', b'--\r\n'):
        raise MiniAppError('invalid_request')
    fields, mime = {}, None
    for part in chunks[1:-1]:
        if not part.startswith(b'\r\n') or not part.endswith(b'\r\n'):
            raise MiniAppError('invalid_request')
        heads, sep, payload = part[2:-2].partition(b'\r\n\r\n')
        if not sep or len(heads) > 2048:
            raise MiniAppError('invalid_request')
        headers = BytesHeaderParser(policy=default).parsebytes(heads + b'\r\n\r\n')
        if headers.defects or any(key.lower() not in {'content-disposition', 'content-type'} for key in headers):
            raise MiniAppError('invalid_request')
        if len(headers.get_all('Content-Disposition', [])) != 1 or len(headers.get_all('Content-Type', [])) > 1:
            raise MiniAppError('invalid_request')
        name = headers.get_param('name', header='content-disposition')
        if headers.get_content_disposition() != 'form-data' or name not in {'audio', 'purpose', 'idempotency_key'} or name in fields:
            raise MiniAppError('invalid_request')
        if name == 'audio':
            mime = headers.get_content_type()
            if mime not in FORMATS or not 0 < len(payload) <= MAX_AUDIO:
                raise MiniAppError('voice_size_limit' if len(payload) > MAX_AUDIO else 'voice_invalid',
                                   413 if len(payload) > MAX_AUDIO else 422)
            fields[name] = payload
        else:
            if not 0 < len(payload) <= 80:
                raise MiniAppError('invalid_request')
            try:
                fields[name] = payload.decode('ascii')
            except UnicodeError:
                raise MiniAppError('invalid_request') from None
    if set(fields) != {'audio', 'purpose', 'idempotency_key'}:
        raise MiniAppError('invalid_request')
    validate_fields(fields['audio'], mime, fields['purpose'], fields['idempotency_key'])
    return fields['audio'], mime, fields['purpose'], fields['idempotency_key']


def validate_fields(data, mime, purpose, request_id):
    if type(data) is not bytes or not 0 < len(data) <= MAX_AUDIO or mime not in FORMATS:
        raise MiniAppError('voice_invalid', 422)
    if purpose not in {'ask', 'calendar_draft'} or not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,80}', request_id):
        raise MiniAppError('invalid_request')


async def _process(executable, args, data, *, maximum, video_limits=False):
    """No shell/files/URLs. Bounded pipes/time and cancellation-safe cleanup."""
    if video_limits:
        from pathlib import Path
        import sys
        args = ['-I', str(Path(__file__).with_name('video_decoder_worker.py').resolve()),
                str(Path(executable).resolve()), *args]
        executable = sys.executable
    process = None
    spawn = asyncio.create_task(asyncio.create_subprocess_exec(executable, *args,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        limit=8192))
    async def write():
        try:
            for start in range(0, len(data), 65536):
                process.stdin.write(data[start:start + 65536])
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()
    async def read(stream, limit):
        chunks, size = [], 0
        while True:
            chunk = await stream.read(min(8192, limit - size + 1))
            if not chunk:
                return b''.join(chunks)
            size += len(chunk)
            if size > limit:
                raise MiniAppError('voice_invalid', 422)
            chunks.append(chunk)
    try:
        async with asyncio.timeout(15):
            process = await asyncio.shield(spawn)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(write())
                output = tasks.create_task(read(process.stdout, maximum))
                tasks.create_task(read(process.stderr, 4096))
                tasks.create_task(process.wait())
        if process.returncode:
            raise MiniAppError('voice_invalid', 422)
        return output.result()
    except asyncio.CancelledError:
        raise
    except (TimeoutError, ExceptionGroup):
        raise MiniAppError('voice_invalid', 422) from None
    finally:
        if process is None:
            process = await asyncio.shield(spawn)
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        async with asyncio.timeout(2):
            async def discard(stream):
                while await stream.read(8192):
                    pass
            async with asyncio.TaskGroup() as cleanup:
                cleanup.create_task(discard(process.stdout))
                cleanup.create_task(discard(process.stderr))
                cleanup.create_task(process.wait())


@dataclass(frozen=True)
class BrowserAudio:
    duration_seconds: float
    encoded_seconds: float
    filename: str = 'voice.wav'
    content_type: str = 'audio/wav'


async def decode_audio(data, mime):
    demuxer = FORMATS.get(mime)
    if not demuxer:
        raise MiniAppError('voice_invalid', 422)
    probe, decoder = shutil.which('ffprobe'), shutil.which('ffmpeg')
    if not probe or not decoder:
        raise MiniAppError('not_ready', 503)
    # Forced demuxers plus pipe-only protocols reject playlists, local files
    # and URLs embedded in containers. No sender filename is used.
    common = ['-v', 'error', '-max_alloc', '16777216', '-protocol_whitelist', 'pipe',
              '-probesize', str(MAX_AUDIO), '-analyzeduration', '5000000', '-f', demuxer, '-i', 'pipe:0']
    info = await _process(probe, [*common, '-show_entries',
        'stream=codec_type,codec_name,channels,sample_rate:format=duration', '-of', 'json'], data, maximum=8192)
    try:
        metadata = json.loads(info)
        streams = metadata['streams']
        if len(streams) != 1 or streams[0]['codec_type'] != 'audio' or streams[0]['codec_name'] not in CODECS:
            raise ValueError
        if streams[0]['channels'] not in (1, 2) or not 8000 <= int(streams[0]['sample_rate']) <= 96000:
            raise ValueError
        declared = metadata.get('format', {}).get('duration')
        if declared is not None and (not math.isfinite(float(declared)) or not 0 < float(declared) <= MAX_SECONDS):
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError, AttributeError):
        raise MiniAppError('voice_invalid', 422) from None
    pcm = await _process(decoder, ['-nostdin', '-threads', '1', *common, '-map', '0:a:0',
        '-vn', '-sn', '-dn', '-t', str(MAX_SECONDS + 1), '-ac', '1', '-ar', str(SAMPLE_RATE),
        '-threads', '1', '-f', 's16le', 'pipe:1'], data, maximum=MAX_PCM)
    # Metadata duration is only an early rejection. Actual samples determine
    # acceptance and charge; a lying header cannot lower the reservation.
    seconds = len(pcm) / (SAMPLE_RATE * 2)
    if len(pcm) % 2 or not 0 < seconds <= MAX_SECONDS:
        raise MiniAppError('voice_invalid', 422)
    output = io.BytesIO()
    with wave.open(output, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return output.getvalue(), BrowserAudio(seconds, seconds)


class VoiceLedger:
    def __init__(self, owner, guard):
        self.owner, self.guard = owner, guard

    def check(self, db, identity):
        self.guard(identity)
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if (not isinstance(identity, VerifiedMiniAppIdentity) or not row or row[0] != str(identity.user_id)
                or not identity.valid(self.owner())):
            raise MiniAppError('unauthorized', 401)

    def claim(self, identity, request_id, purpose, data):
        now = time.time()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        fingerprint = hashlib.sha256(purpose.encode() + b'\0' + data).hexdigest()
        with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.check(db, identity)
            db.execute('''CREATE TABLE IF NOT EXISTS miniapp_voice_attempts (
                owner_id INTEGER NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                purpose TEXT NOT NULL, claimed_at REAL NOT NULL, claim_day TEXT NOT NULL,
                status TEXT NOT NULL, charged_seconds INTEGER NOT NULL DEFAULT 0, charged_day TEXT,
                PRIMARY KEY(owner_id,request_id))''')
            db.execute('DELETE FROM miniapp_voice_attempts WHERE claimed_at<?', (now - 30 * 86400,))
            existing = db.execute('SELECT fingerprint FROM miniapp_voice_attempts WHERE owner_id=? AND request_id=?',
                                  (identity.user_id, request_id)).fetchone()
            if existing:
                raise MiniAppError('already_attempted' if existing[0] == fingerprint else 'conflict', 409)
            count = db.execute('SELECT count(*) FROM miniapp_voice_attempts WHERE owner_id=? AND claim_day=?',
                               (identity.user_id, day)).fetchone()[0]
            if count >= DAILY_ATTEMPTS:
                raise MiniAppError('voice_limit', 429)
            db.execute('INSERT INTO miniapp_voice_attempts VALUES(?,?,?,?,?,?,?,0,NULL)',
                       (identity.user_id, request_id, fingerprint, purpose, now, day, 'claimed'))
            self.check(db, identity)

    def reserve(self, identity, request_id, seconds):
        if type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 < seconds <= MAX_SECONDS:
            raise MiniAppError('voice_invalid', 422)
        charge = math.ceil(seconds)
        day = datetime.now(timezone.utc).date().isoformat()
        with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.check(db, identity)
            used = db.execute('SELECT coalesce(sum(charged_seconds),0) FROM miniapp_voice_attempts WHERE owner_id=? AND charged_day=?',
                              (identity.user_id, day)).fetchone()[0]
            if used + charge > DAILY_SECONDS:
                raise MiniAppError('voice_limit', 429)
            updated = db.execute("UPDATE miniapp_voice_attempts SET status='started',charged_seconds=?,charged_day=? WHERE owner_id=? AND request_id=? AND status='claimed'",
                                (charge, day, identity.user_id, request_id))
            if updated.rowcount != 1:
                raise MiniAppError('already_attempted', 409)
            self.check(db, identity)

    def finish(self, identity, request_id):
        with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.check(db, identity)
            db.execute("UPDATE miniapp_voice_attempts SET status='finished' WHERE owner_id=? AND request_id=? AND status='started'",
                       (identity.user_id, request_id))
            self.check(db, identity)


class MiniAppVoice:
    def __init__(self, *, owner, guard, transcribe=None, decode=decode_audio):
        self.owner, self.guard, self.transcribe, self.decode = owner, guard, transcribe, decode
        self.ledger = VoiceLedger(owner, guard)
        self.task = None

    @property
    def available(self):
        return (self.transcribe is not None and os.getenv('SECRETARY_VOICE_ENABLED', '0') == '1'
                and shutil.which('ffmpeg') is not None and shutil.which('ffprobe') is not None)

    @asynccontextmanager
    async def admit(self, identity):
        self.guard(identity)
        if not self.available:
            raise MiniAppError('not_ready', 503)
        if self.task is not None:
            raise MiniAppError('busy', 409)
        self.task = asyncio.current_task()
        try:
            yield self
        finally:
            self.task = None

    async def process(self, identity, data, mime, purpose, request_id):
        self.guard(identity)
        if self.task is not asyncio.current_task() or not self.available:
            raise MiniAppError('not_ready', 503)
        validate_fields(data, mime, purpose, request_id)
        self.ledger.claim(identity, request_id, purpose, data)
        wav, info = await self.decode(data, mime)
        self.guard(identity)
        if not self.available:
            raise MiniAppError('not_ready', 503)
        self.ledger.reserve(identity, request_id, info.encoded_seconds)
        deadline = time.monotonic() + TRANSCRIBE_SECONDS
        try:
            async with asyncio.timeout(TRANSCRIBE_SECONDS):
                text = await self.transcribe(wav, info)
        except asyncio.CancelledError:
            raise
        except Exception:
            raise MiniAppError('voice_failed', 503) from None
        self.guard(identity)
        if time.monotonic() >= deadline:
            raise MiniAppError('voice_failed', 503)
        if not self.available:
            raise MiniAppError('not_ready', 503)
        if not isinstance(text, str) or not text.strip() or len(text) > 4096:
            raise MiniAppError('voice_transcript_limit', 422)
        self.ledger.finish(identity, request_id)
        return text.strip()
