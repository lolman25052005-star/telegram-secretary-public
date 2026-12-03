"""Ordinary private-owner voice intake for an already-open calendar input page.

No Business identity, synthetic Update, transcript persistence or event insertion.
The injected menu admission advances real-message ordering synchronously; its
current guard includes account/generation, menu identity and expiration. A paid
ASR attempt is durably reserved once and remains charged after failure/cancellation.
The owner budget is separate from Business ASR usage: at most 180 encoded seconds
per UTC day by default, with one 60-second note at a time and no waiting queue.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import io
import math
import time
from urllib.parse import unquote, urlsplit

from audio_validation import VoiceRejected, normalize_telegram_ogg_opus


RUNTIME_KEY = "owner_calendar_voice_runtime"
_TERMINAL = frozenset(("applied", "stale", "cancelled", "download_failed", "invalid_audio",
                      "asr_failed", "asr_timeout", "transcript_rejected", "usage_denied", "processing_failed"))
_NOTICES = {
    "busy": "Предыдущее голосовое ещё обрабатывается. Дождитесь завершения и отправьте сведения заново либо напишите их текстом.",
    "invalid": "Для календаря нужен голосовой файл Ogg/Opus до 60 секунд и 8 МБ. Можно написать сведения текстом.",
    "limit": "Лимит голосового ввода календаря на сегодня исчерпан. Напишите сведения текстом.",
    "failed": "Не удалось обработать голосовое. Автоматического повтора нет. Напишите сведения текстом или запишите новое сообщение.",
    "action": "Голосовое можно использовать для сведений о встрече. Подтверждение записи выполняется только отдельной кнопкой после проверки предложения.",
}


def _valid_id(value):
    return type(value) is int and 0 < value < 2**63


def voice_identity(update, *, owner_id, bot_id):
    """Return original ordinary owner voice identity, without config or other I/O."""
    message = getattr(update, "message", None)
    user, chat = getattr(update, "effective_user", None), getattr(update, "effective_chat", None)
    if (not _valid_id(owner_id) or not _valid_id(bot_id) or message is None
            or message is not getattr(update, "effective_message", None)
            or user is None or chat is None or getattr(user, "id", None) != owner_id
            or not _valid_id(getattr(user, "id", None)) or not _valid_id(getattr(chat, "id", None))
            or getattr(user, "is_bot", None) is not False or getattr(chat, "id", None) != owner_id
            or getattr(chat, "type", None) != "private"
            or not _valid_id(getattr(message, "message_id", None))
            or getattr(message, "voice", None) is None or getattr(message, "text", None) is not None):
        return None
    for field_name in ("edited_message", "business_message", "edited_business_message", "channel_post", "edited_channel_post"):
        if getattr(update, field_name, None) is not None:
            return None
    for field_name in ("business_connection_id", "sender_business_bot", "sender_chat", "via_bot", "edit_date",
                       "forward_origin", "forward_date", "forward_from", "forward_from_chat", "forward_sender_name"):
        if getattr(message, field_name, None) is not None:
            return None
    if getattr(message, "is_automatic_forward", False):
        return None
    sender, own_chat = getattr(message, "from_user", None), getattr(message, "chat", None)
    if (sender is None or getattr(sender, "id", None) != owner_id or getattr(sender, "is_bot", None) is not False
            or not _valid_id(getattr(sender, "id", None))
            or own_chat is None or getattr(own_chat, "id", None) != owner_id or getattr(own_chat, "type", None) != "private"):
        return None
    return owner_id, bot_id, owner_id


@dataclass(frozen=True, slots=True)
class OwnerCalendarVoicePolicy:
    enabled: bool = False
    max_seconds: int = 60
    daily_seconds: int = 180
    max_bytes: int = 8 * 1024 * 1024
    max_transcript_chars: int = 4096
    download_timeout: float = 20
    normalization_timeout: float = 10
    transcribe_timeout: float = 30
    processing_timeout: float = 95
    max_message_age: int = 300
    daily_attempts: int = 12

    def __post_init__(self):
        valid = type(self.enabled) is bool
        for value, minimum, maximum in ((self.max_seconds, 1, 60), (self.daily_seconds, 60, 180),
                                        (self.max_bytes, 1024, 8 * 1024 * 1024),
                                        (self.max_transcript_chars, 1, 4096), (self.max_message_age, 1, 300),
                                        (self.daily_attempts, 1, 30)):
            valid &= type(value) is int and minimum <= value <= maximum
        for value, maximum in ((self.download_timeout, 20), (self.normalization_timeout, 10),
                               (self.transcribe_timeout, 30), (self.processing_timeout, 95)):
            valid &= type(value) in (float, int) and math.isfinite(value) and 0 < value <= maximum
        if not valid:
            raise ValueError("invalid_owner_calendar_voice_policy")


@dataclass(frozen=True, slots=True)
class OwnerVoiceSource:
    owner_id: int
    bot_id: int
    chat_id: int
    message_id: int
    file_id: str = field(repr=False)
    file_unique_id: str = field(repr=False)
    declared_bytes: int
    declared_seconds: float
    sent_at: datetime

    @property
    def key(self):
        return self.bot_id, self.owner_id, self.chat_id, self.message_id


class OwnerCalendarVoiceLedger:
    """Only metadata/attempt accounting; connect is injected and called explicitly."""

    def __init__(self, connect, *, clock=time.time):
        self.connect, self.clock = connect, clock

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS owner_calendar_voice_attempts (
                bot_id INTEGER NOT NULL, owner_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL, file_unique_id TEXT NOT NULL,
                status TEXT NOT NULL, claimed_at REAL NOT NULL, claim_day TEXT NOT NULL,
                charged_seconds INTEGER, charged_day TEXT, finished_at REAL,
                PRIMARY KEY(bot_id,owner_id,chat_id,message_id),
                UNIQUE(bot_id,owner_id,file_unique_id)
            )""")

    def claim(self, source, *, daily_attempts):
        now = self.clock()
        day = datetime.fromtimestamp(now, timezone.utc).date().isoformat()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            duplicate = db.execute("""SELECT 1 FROM owner_calendar_voice_attempts
                WHERE bot_id=? AND owner_id=? AND ((chat_id=? AND message_id=?) OR file_unique_id=?)""",
                (*source.key, source.file_unique_id)).fetchone()
            if duplicate:
                return "duplicate"
            count = db.execute("""SELECT COUNT(*) FROM owner_calendar_voice_attempts
                WHERE owner_id=? AND claim_day=?""", (source.owner_id, day)).fetchone()[0]
            if count >= daily_attempts:
                return "limit"
            db.execute("""INSERT INTO owner_calendar_voice_attempts
                (bot_id,owner_id,chat_id,message_id,file_unique_id,status,claimed_at,claim_day)
                VALUES (?,?,?,?,?,'claimed',?,?)""", (*source.key, source.file_unique_id, now, day))
            return "claimed"

    def reserve_asr(self, source, encoded_seconds, *, daily_seconds):
        if (type(encoded_seconds) not in (int, float) or not math.isfinite(encoded_seconds)
                or not 0 < encoded_seconds <= 61 or type(daily_seconds) is not int or not 60 <= daily_seconds <= 180):
            return False
        seconds = math.ceil(encoded_seconds)
        day = datetime.fromtimestamp(self.clock(), timezone.utc).date().isoformat()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            used = db.execute("""SELECT COALESCE(SUM(charged_seconds), 0)
                FROM owner_calendar_voice_attempts WHERE owner_id=? AND charged_day=?""",
                (source.owner_id, day)).fetchone()[0]
            if used + seconds > daily_seconds:
                return False
            cursor = db.execute("""UPDATE owner_calendar_voice_attempts
                SET status='asr_started', charged_seconds=?, charged_day=?
                WHERE bot_id=? AND owner_id=? AND chat_id=? AND message_id=? AND status='claimed'""",
                (seconds, day, *source.key))
            return cursor.rowcount == 1

    def finish(self, source, status):
        if status not in _TERMINAL:
            raise ValueError("invalid_owner_calendar_voice_status")
        with closing(self.connect()) as db, db:
            return db.execute("""UPDATE owner_calendar_voice_attempts SET status=?, finished_at=?
                WHERE bot_id=? AND owner_id=? AND chat_id=? AND message_id=?
                AND status IN ('claimed','asr_started')""", (status, self.clock(), *source.key)).rowcount == 1


class _LimitedBuffer(io.BytesIO):
    def __init__(self, maximum):
        super().__init__()
        self.maximum = maximum

    def write(self, data):
        if self.tell() + len(data) > self.maximum:
            raise VoiceRejected("owner_voice_size_limit")
        return super().write(data)


class OwnerCalendarVoiceRuntime:
    """One task/no queue, with original-update menu hooks and existing ASR injection.

    admit(update, context) -> state|None runs synchronously and advances menu order.
    current(update, context, state) -> bool checks the current menu/account snapshot.
    process_text(update, context, state, text) -> awaitable[bool] consumes only
    calendar draft input and must refuse menu action keys, especially confirmation.
    It gets the real voice Update, original message_id/date, and explicit text.
    """

    def __init__(self, *, ledger, configured_owner, transcribe, admit, current, process_text,
                 policy=None, clock=time.time):
        self.ledger = ledger
        self.configured_owner, self.transcribe = configured_owner, transcribe
        self.admit, self.current, self.process_text = admit, current, process_text
        self.policy = policy or OwnerCalendarVoicePolicy()
        self.clock = clock
        self.task = None
        self.stopping = False

    def _identity(self, update, context):
        try:
            if self.stopping or context.application.bot_data.get("owner_stopping"):
                return None
            return voice_identity(update, owner_id=self.configured_owner(), bot_id=context.bot.id)
        except Exception:
            return None

    def _guard(self, update, context, state, identity):
        try:
            return self._identity(update, context) == identity and self.current(update, context, state) is True
        except Exception:
            return False

    def _source(self, update, identity):
        message, voice = update.message, update.message.voice
        seconds = voice.duration.total_seconds() if isinstance(voice.duration, timedelta) else voice.duration
        date = message.date
        if (not isinstance(date, datetime) or date.tzinfo is None or date.utcoffset() is None
                or not self.clock() - self.policy.max_message_age <= date.timestamp() <= self.clock() + 5):
            raise VoiceRejected("owner_voice_invalid_date")
        if (type(seconds) not in (int, float) or not math.isfinite(seconds) or not 0 < seconds <= self.policy.max_seconds
                or type(voice.file_size) is not int or not 0 < voice.file_size <= self.policy.max_bytes
                or voice.mime_type not in (None, "audio/ogg", "audio/opus", "application/ogg")):
            raise VoiceRejected("owner_voice_invalid_media")
        for value in (voice.file_id, voice.file_unique_id):
            if not isinstance(value, str) or not 1 <= len(value) <= 512 or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise VoiceRejected("owner_voice_invalid_media")
        return OwnerVoiceSource(*identity, message.message_id, voice.file_id, voice.file_unique_id,
                                voice.file_size, float(seconds), date)

    async def _notice(self, update, context, state, identity, kind):
        if not self._guard(update, context, state, identity):
            return
        try:
            async with asyncio.timeout(5):
                await context.bot.send_message(chat_id=identity[2], text=_NOTICES[kind],
                                               parse_mode=None, disable_web_page_preview=True)
        except Exception:
            pass  # Never retry a possibly delivered notice or expose transport data.

    async def handle(self, update, context):
        if not self.policy.enabled:
            return False
        identity = self._identity(update, context)
        if identity is None:
            return False
        try:
            state = self.admit(update, context)
        except Exception:
            return True
        if state is None or getattr(state, "mode", None) != "google_input":
            return False
        if not self._guard(update, context, state, identity):
            return True
        # Admission comes first: a newer voice invalidates a result already in
        # flight, but is never queued behind that billable call.
        if self.task is not None and not self.task.done():
            await self._notice(update, context, state, identity, "busy")
            return True
        try:
            source = self._source(update, identity)
        except (VoiceRejected, AttributeError, TypeError, ValueError, OverflowError):
            await self._notice(update, context, state, identity, "invalid")
            return True
        try:
            claim = self.ledger.claim(source, daily_attempts=self.policy.daily_attempts)
        except Exception:
            await self._notice(update, context, state, identity, "failed")
            return True
        if claim != "claimed":
            if claim == "limit":
                await self._notice(update, context, state, identity, "limit")
            return True
        self.task = asyncio.create_task(self._run(update, context, state, identity, source),
                                        name="secretary-owner-calendar-voice")
        return True

    async def _download(self, update, context, state, identity, source):
        file = await context.bot.get_file(source.file_id)
        if not self._guard(update, context, state, identity):
            raise VoiceRejected("owner_voice_stale")
        remote_path = getattr(file, "file_path", None)
        base = getattr(context.bot, "base_file_url", None)
        if not isinstance(remote_path, str) or not isinstance(base, str) or not remote_path.startswith(base + "/"):
            raise VoiceRejected("owner_voice_file_endpoint")
        url = urlsplit(remote_path)
        if (url.scheme != "https" or url.hostname != "api.telegram.org" or url.port not in (None, 443)
                or url.username is not None or url.password is not None or url.query or url.fragment
                or not url.path.startswith("/file/bot") or ".." in unquote(url.path).split("/")):
            raise VoiceRejected("owner_voice_file_endpoint")
        if (getattr(file, "file_size", source.declared_bytes) != source.declared_bytes
                or getattr(file, "file_unique_id", source.file_unique_id) != source.file_unique_id):
            raise VoiceRejected("owner_voice_size_mismatch")
        # PTB may buffer its HTTP response before writing this bounded sink. This
        # limits accepted bytes; it is not a streaming transport-allocation claim.
        with _LimitedBuffer(self.policy.max_bytes) as buffer:
            await file.download_to_memory(out=buffer, read_timeout=self.policy.download_timeout,
                                          write_timeout=self.policy.download_timeout, connect_timeout=5, pool_timeout=5)
            if not self._guard(update, context, state, identity):
                raise VoiceRejected("owner_voice_stale")
            data = buffer.getvalue()
        if len(data) != source.declared_bytes:
            raise VoiceRejected("owner_voice_size_mismatch")
        return data

    def _finish(self, source, status):
        try:
            self.ledger.finish(source, status)
        except Exception:
            pass  # An unfinished durable claim still prevents automatic retry.

    async def _run(self, update, context, state, identity, source):
        status, notice = "stale", None
        try:
            if not self._guard(update, context, state, identity):
                return
            status = "download_failed"
            async with asyncio.timeout(self.policy.download_timeout):
                data = await self._download(update, context, state, identity, source)
            if not self._guard(update, context, state, identity):
                status = "stale"
                return
            status = "invalid_audio"
            async with asyncio.timeout(self.policy.normalization_timeout):
                data, info = await asyncio.to_thread(normalize_telegram_ogg_opus, data,
                    max_bytes=self.policy.max_bytes, max_seconds=self.policy.max_seconds)
            if not self._guard(update, context, state, identity):
                status = "stale"
                return
            status = "usage_denied"
            if self.ledger.reserve_asr(source, info.encoded_seconds, daily_seconds=self.policy.daily_seconds) is not True:
                notice = "limit"
                return
            # No await between the durable paid-attempt reservation and call.
            status = "asr_failed"
            try:
                async with asyncio.timeout(self.policy.transcribe_timeout):
                    text = await self.transcribe(data, info)
            except TimeoutError:
                status = "asr_timeout"
                notice = "failed"
                return
            if not self._guard(update, context, state, identity):
                status = "stale"
                return
            status = "transcript_rejected"
            if (not isinstance(text, str) or not 0 < len(text.strip()) <= self.policy.max_transcript_chars
                    or any(ord(c) < 32 and c not in "\n\t" for c in text)):
                notice = "failed"
                return
            text = text.strip()
            # Defense in depth: the menu hook also refuses action dispatch from
            # ASR. Do not import the menu/module configuration into this boundary.
            if text.casefold().strip(" .!?") in {"подтвердить запись", "подтверждаю", "да, подтверждаю", "назад", "отменить", "отклонить предложение"} or text.startswith("/"):
                notice = "action"
                return
            status = "processing_failed"
            async with asyncio.timeout(self.policy.processing_timeout):
                consumed = await self.process_text(update, context, state, text)
            status = "applied" if consumed is True else "stale"
        except asyncio.CancelledError:
            status = "cancelled"
            raise
        except VoiceRejected as exc:
            if exc.args == ("owner_voice_stale",):
                status = "stale"
            else:
                notice = "failed"
        except Exception:
            notice = "failed"
        finally:
            self._finish(source, status)
            if notice and self._guard(update, context, state, identity):
                await self._notice(update, context, state, identity, notice)

    async def shutdown(self):
        self.stopping = True
        if self.task is not None and not self.task.done():
            self.task.cancel()
            # Do not turn cancellation-resistant provider code into an unbounded
            # shutdown wait. The stopping guard permanently rejects its result.
            await asyncio.wait((self.task,), timeout=5)


def register_owner_calendar_voice(application, runtime):
    """Register once after explicit ledger initialization, without starting ASR."""
    from telegram.ext import ApplicationHandlerStop, MessageHandler, filters
    if RUNTIME_KEY in application.bot_data:
        raise ValueError("owner_calendar_voice_already_registered")
    application.bot_data[RUNTIME_KEY] = runtime

    async def handler(update, context):
        if await runtime.handle(update, context):
            raise ApplicationHandlerStop

    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.VOICE, handler), group=-1)
