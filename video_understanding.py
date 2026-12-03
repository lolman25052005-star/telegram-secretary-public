"""Small visual samples; one durable bounded provider attempt per video."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
from time import monotonic

import storage

DAILY_VIDEOS = 10
DESCRIPTION_TIMEOUT_SECONDS = 30


class VideoUnderstanding:
    def __init__(self, describe):
        self.describe = describe
        self.slot = asyncio.Semaphore(1)

    async def process(self, voice, owner_id, *, guard, authorize):
        from abuse_limits import AbuseRejected
        from voice_runtime import archived_voice_bytes
        from video_frames import extract_video_frames
        from voice_pipeline import VoicePolicy, validate_descriptor
        if (type(owner_id) is not int or not 0 < owner_id < 2**63
                or getattr(voice, 'source', None) not in {'video', 'video_note'}):
            raise ValueError('video_forbidden')
        validate_descriptor(voice, VoicePolicy(enabled=True))
        if (voice.chat_id >= 2**63 or voice.message_id >= 2**63
                or not 0 < len(voice.business_connection_id) <= 512):
            raise ValueError('video_forbidden')
        async def current(stage):
            return guard(stage) is True and await authorize() is True and guard(stage + '_current') is True
        async with self.slot:
            if not await current('video_start'):
                raise ValueError('video_forbidden')
            day = datetime.now(timezone.utc).date().isoformat()
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS video_visual_attempts(owner_id INTEGER, connection_id TEXT, '
                    'chat_id INTEGER, message_id INTEGER, day TEXT, PRIMARY KEY(owner_id,connection_id,chat_id,message_id))')
                db.execute('BEGIN IMMEDIATE')
                # Serialize the durable attempt with the owner/message check.
                # A stale caller guard cannot reserve another account's usage.
                owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                row = db.execute('SELECT business_connection_id,deleted,media_type,sender_id FROM messages '
                    'WHERE chat_id=? AND message_id=?', (voice.chat_id, voice.message_id)).fetchone()
                if (owner is None or owner[0] != str(owner_id) or row is None or row[0] != voice.business_connection_id
                        or row[1] or row[2] != voice.source or row[3] not in (owner_id, voice.chat_id)
                        or not guard('video_ledger')):
                    raise ValueError('video_forbidden')
                if db.execute('SELECT 1 FROM video_visual_attempts WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?',
                        (owner_id, voice.business_connection_id, voice.chat_id, voice.message_id)).fetchone():
                    raise ValueError('video_duplicate')
                if db.execute('SELECT COUNT(*) FROM video_visual_attempts WHERE owner_id=? AND day=?', (owner_id, day)).fetchone()[0] >= DAILY_VIDEOS:
                    raise ValueError('video_daily_limit')
                if not db.execute('INSERT OR IGNORE INTO video_visual_attempts VALUES(?,?,?,?,?)',
                    (owner_id, voice.business_connection_id, voice.chat_id, voice.message_id, day)).rowcount:
                    raise ValueError('video_duplicate')
            # Invalid files consume this durable claim too. Exhaustion and replay
            # are checked before archive reads, probing or native frame decoding.
            data = await archived_voice_bytes(voice, 8 * 1024 * 1024)
            if not guard('video_read'):
                raise ValueError('video_forbidden')
            sample = await extract_video_frames(data)
            del data
            if not await current('video_reserved'):
                raise ValueError('video_forbidden')
            deadline = monotonic() + DESCRIPTION_TIMEOUT_SECONDS
            try:
                async with asyncio.timeout(DESCRIPTION_TIMEOUT_SECONDS):
                    text = await self.describe(sample.frames)
            except asyncio.CancelledError:
                raise
            except AbuseRejected:
                raise
            except TimeoutError:
                raise ValueError('video_analysis_timeout') from None
            except Exception:
                raise ValueError('video_analysis_failed') from None
            if (monotonic() >= deadline or not await current('video_complete')
                    or not isinstance(text, str) or not 0 < len(text.strip()) <= 3000
                    or any(0xD800 <= ord(char) <= 0xDFFF or ord(char) < 32 and char not in '\n\t' for char in text)):
                raise ValueError('video_unavailable')
            return sample, ('[Видео: выборочный анализ кадров; промежутки между кадрами не просмотрены.]\n'
                            + text.strip())
