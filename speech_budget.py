"""Owner playback admission, never a provider invoice or a shared ASR allowance."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import re
import sqlite3
import time

NANO = 1_000_000_000
MODEL = 'tts-1-hd'
VOICE = 'nova'
MAX_TEXT = 1800
RATE_NANO_PER_CHARACTER = 30_000  # Official $30 / 1M characters, checked 2026-10-29.
MODEL_SUNSET = datetime(2027, 1, 6, tzinfo=timezone.utc).timestamp()
DAILY_ATTEMPTS = 100
REASONS = frozenset({
    'speech_disabled', 'speech_configuration', 'speech_unavailable', 'speech_invalid',
    'speech_text_limit', 'speech_model_expired', 'speech_monthly_limit',
    'speech_window_limit', 'speech_daily_limit', 'speech_already_attempted',
    'speech_budget_unavailable', 'speech_stale', 'speech_busy', 'speech_provider_error',
    'speech_invalid_audio', 'speech_timeout',
})


class SpeechError(ValueError):
    def __init__(self, reason, *, http_status=None):
        self.reason = reason if reason in REASONS else 'speech_unavailable'
        self.code = self.reason
        self.status = {'speech_invalid': 400, 'speech_text_limit': 413,
                       'speech_monthly_limit': 429, 'speech_window_limit': 429,
                       'speech_daily_limit': 429, 'speech_already_attempted': 409,
                       'speech_stale': 409, 'speech_busy': 409, 'speech_timeout': 504,
                       'speech_provider_error': 502, 'speech_invalid_audio': 502}.get(self.reason, 503)
        self.http_status = http_status if type(http_status) is int and 100 <= http_status <= 599 else None
        super().__init__(self.reason)


def require(condition, reason):
    if not condition:
        raise SpeechError(reason)


def money(value):
    try:
        amount = Decimal(str(value))
        require(amount.is_finite() and 0 <= amount <= 10_000, 'speech_configuration')
        nano = amount * NANO
        require(nano == nano.to_integral_value(), 'speech_configuration')
        return int(nano)
    except (InvalidOperation, TypeError, ValueError):
        raise SpeechError('speech_configuration') from None


def quote(text):
    require(isinstance(text, str) and bool(text.strip()), 'speech_invalid')
    require(len(text) <= MAX_TEXT, 'speech_text_limit')
    require(not any(ord(c) < 32 and c not in '\t\r\n' for c in text), 'speech_invalid')
    try:
        raw = text.encode('utf-8')
    except UnicodeError:
        raise SpeechError('speech_invalid') from None
    # UTF-8 byte count bounds both Unicode scalar and UTF-16 character counts.
    # Keep this whole conservative debit on success too: Speech returns no bill.
    return hashlib.sha256(raw).hexdigest(), len(raw) * RATE_NANO_PER_CHARACTER


def identity(owner_id, answer_id):
    require(type(owner_id) is int and 0 < owner_id < 2**63, 'speech_invalid')
    require(isinstance(answer_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', answer_id) is not None,
            'speech_invalid')
    return hashlib.sha256(f'{owner_id}:{answer_id}'.encode('ascii')).hexdigest()


@dataclass(frozen=True)
class SpeechAttempt:
    key: str
    text_sha256: str
    debit_nano: int


class SpeechBudget:
    def __init__(self, path, *, monthly_limit_usd='0', window_id='', window_limit_usd='0',
                 window_until=None, now=None):
        self.path = path
        self.monthly_limit = money(monthly_limit_usd)
        self.window_limit = money(window_limit_usd)
        self.window_id = window_id
        self.now = now or time.time
        require(isinstance(window_id, str) and (not window_id or
                re.fullmatch(r'[A-Za-z0-9_-]{1,80}', window_id)), 'speech_configuration')
        if window_id:
            require(self.window_limit > 0 and isinstance(window_until, str), 'speech_configuration')
            try:
                self.window_until = datetime.strptime(window_until, '%Y-%m-%dT%H:%M:%SZ').replace(
                    tzinfo=timezone.utc).timestamp()
            except (ValueError, OverflowError):
                raise SpeechError('speech_configuration') from None
        else:
            require(self.window_limit == 0 and window_until in (None, ''), 'speech_configuration')
            self.window_until = 0

    @property
    def enabled(self):
        return self.monthly_limit > 0 and self.now() < MODEL_SUNSET

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.execute('''CREATE TABLE IF NOT EXISTS speech_output_attempts (
                id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, answer_id TEXT NOT NULL,
                text_sha256 TEXT NOT NULL, model TEXT NOT NULL, voice TEXT NOT NULL,
                period TEXT NOT NULL, day TEXT NOT NULL, allowance_id TEXT NOT NULL,
                created_at REAL NOT NULL, state TEXT NOT NULL,
                debit_nano INTEGER NOT NULL CHECK(debit_nano>0),
                reason TEXT, http_status INTEGER,
                UNIQUE(owner_id,answer_id))''')
            db.commit()
            return db
        except BaseException:
            db.close()
            raise

    def initialize(self):
        try:
            with closing(self._connect()):
                pass
        except (sqlite3.Error, OSError):
            raise SpeechError('speech_budget_unavailable') from None

    @staticmethod
    def _amount(value):
        require(type(value) is int and value >= 0, 'speech_budget_unavailable')
        return value

    def reserve(self, owner_id, answer_id, text):
        key = identity(owner_id, answer_id)
        fingerprint, debit = quote(text)
        now = self.now()
        require(self.monthly_limit > 0, 'speech_disabled')
        require(now < MODEL_SUNSET, 'speech_model_expired')
        date = datetime.fromtimestamp(now, timezone.utc)
        period, day = date.strftime('%Y-%m'), date.strftime('%Y-%m-%d')
        window = self.window_id if now < self.window_until else ''
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                require(db.execute('SELECT 1 FROM speech_output_attempts WHERE id=?', (key,)).fetchone() is None,
                        'speech_already_attempted')
                invalid = db.execute("SELECT 1 FROM speech_output_attempts WHERE state NOT IN ('reserved','uncertain','completed') OR debit_nano<=0 OR typeof(debit_nano)!='integer' LIMIT 1").fetchone()
                require(invalid is None, 'speech_budget_unavailable')
                used = self._amount(db.execute("SELECT coalesce(sum(debit_nano),0) FROM speech_output_attempts WHERE period=? OR state IN ('reserved','uncertain')", (period,)).fetchone()[0])
                require(used + debit <= self.monthly_limit, 'speech_monthly_limit')
                if window:
                    used_window = self._amount(db.execute("SELECT coalesce(sum(debit_nano),0) FROM speech_output_attempts WHERE allowance_id=? OR state IN ('reserved','uncertain')", (window,)).fetchone()[0])
                    require(used_window + debit <= self.window_limit, 'speech_window_limit')
                count = db.execute('SELECT count(*) FROM speech_output_attempts WHERE day=?', (day,)).fetchone()[0]
                require(count < DAILY_ATTEMPTS, 'speech_daily_limit')
                db.execute('''INSERT INTO speech_output_attempts
                    (id,owner_id,answer_id,text_sha256,model,voice,period,day,allowance_id,created_at,state,debit_nano)
                    VALUES(?,?,?,?,?,?,?,?,?,?,'reserved',?)''',
                    (key, owner_id, answer_id, fingerprint, MODEL, VOICE, period, day, window, now, debit))
            return SpeechAttempt(key, fingerprint, debit)
        except (sqlite3.Error, OSError):
            raise SpeechError('speech_budget_unavailable') from None

    def complete(self, attempt):
        require(isinstance(attempt, SpeechAttempt), 'speech_invalid')
        try:
            with closing(self._connect()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute('SELECT state,text_sha256,debit_nano FROM speech_output_attempts WHERE id=?', (attempt.key,)).fetchone()
                require(row is not None and row[1:] == (attempt.text_sha256, attempt.debit_nano),
                        'speech_budget_unavailable')
                require(row[0] in ('reserved', 'completed'), 'speech_budget_unavailable')
                db.execute("UPDATE speech_output_attempts SET state='completed',reason=NULL WHERE id=?", (attempt.key,))
        except (sqlite3.Error, OSError):
            raise SpeechError('speech_budget_unavailable') from None

    def uncertain(self, attempt, *, reason='speech_unavailable', http_status=None):
        if not isinstance(attempt, SpeechAttempt):
            return
        safe = SpeechError(reason, http_status=http_status)
        try:
            with closing(self._connect()) as db, db:
                db.execute("UPDATE speech_output_attempts SET state='uncertain',reason=?,http_status=? WHERE id=? AND state='reserved'",
                           (safe.reason, safe.http_status, attempt.key))
        except (sqlite3.Error, OSError):
            pass  # The committed reservation remains charged, even if this write fails.

    def snapshot(self):
        try:
            now = self.now()
            period = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m')
            with closing(self._connect()) as db:
                used = self._amount(db.execute("SELECT coalesce(sum(debit_nano),0) FROM speech_output_attempts WHERE period=? OR state IN ('reserved','uncertain')", (period,)).fetchone()[0])
                unresolved = db.execute("SELECT count(*) FROM speech_output_attempts WHERE state IN ('reserved','uncertain')").fetchone()[0]
            return {'available': self.enabled, 'period': period, 'period_timezone': 'UTC',
                    'limit_usd': self.monthly_limit / NANO, 'budget_debit_usd': used / NANO,
                    'remaining_usd': max(0, self.monthly_limit - used) / NANO,
                    'unresolved_attempts': unresolved, 'provider_bill': False,
                    'window_active': bool(self.window_id and now < self.window_until),
                    'model_sunset': '2027-01-06', 'rates_date': '2026-10-29'}
        except (sqlite3.Error, OSError, SpeechError):
            return {'available': False, 'unavailable': True, 'provider_bill': False}
