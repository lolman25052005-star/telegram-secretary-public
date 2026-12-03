"""Durable, fail-closed admission. Store hashes and counters, never request text.

Reservations are intentionally never refunded: cancellation/transport failure
does not prove the provider did not bill. All monetary amounts are integer USD
millionths, before tax/FX, at the explicitly selected standard service tier.
"""
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import math
import os
import re
import sqlite3
import time
import uuid

VIDEO_CAP = 200_000
ASR_RESERVE = 30_000
PRICE_VALID_UNTIL = datetime(2026, 11, 21, tzinfo=timezone.utc).timestamp()
DAY = 86400
_scope = ContextVar('secretary_cost_scope', default=None)
_runtime = None


class AbuseRejected(ValueError):
    def __init__(self, reason='abuse_rate_limit'):
        self.reason = reason if reason in {
            'abuse_rate_limit', 'abuse_duplicate', 'abuse_media_limit',
            'video_budget_exceeded', 'video_cost_unavailable',
            'abuse_limits_unavailable', 'abuse_scope_invalid',
        } else 'abuse_limits_unavailable'
        super().__init__(self.reason)


@dataclass(frozen=True)
class RequestScope:
    owner_id: int
    connection_id: str = ''
    chat_id: int = 0
    request_id: str = ''
    video_ids: tuple = ()


@dataclass(frozen=True)
class ProviderPermit:
    attempt_id: str
    scope: RequestScope
    model: str
    kind: str
    runtime: object


def _digest(*values):
    h = hashlib.sha256()
    for value in values:
        encoded = str(value).encode('utf-8')
        h.update(str(len(encoded)).encode('ascii') + b':' + encoded)
    return h.hexdigest()


def _valid_scope(scope):
    if (not isinstance(scope, RequestScope) or type(scope.owner_id) is not int
            or not 0 < scope.owner_id < 2**63 or type(scope.chat_id) is not int
            or not 0 <= scope.chat_id < 2**63
            or type(scope.connection_id) is not str or len(scope.connection_id) > 512
            or type(scope.request_id) is not str or len(scope.request_id) > 1024
            or type(scope.video_ids) is not tuple or len(scope.video_ids) > 20
            or any(type(v) is not str or not re.fullmatch('[a-f0-9]{64}', v) for v in scope.video_ids)
            or len(set(scope.video_ids)) != len(scope.video_ids)):
        raise AbuseRejected('abuse_scope_invalid')
    return scope


@contextmanager
def bind_scope(scope):
    token = _scope.set(_valid_scope(scope))
    try:
        yield scope
    finally:
        _scope.reset(token)


def has_video_budget():
    return bool(_scope.get() and _scope.get().video_ids)


def accounting_scope():
    scope = _scope.get()
    if scope is None:
        return 'unknown'
    return 'business' if scope.connection_id and scope.chat_id else 'owner'


class AbuseLimits:
    def __init__(self, path, *, clock=time.time):
        self.path, self.clock = path, clock
        try:
            with closing(sqlite3.connect(path, timeout=2)) as db, db:
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS abuse_clock (
                        singleton INTEGER PRIMARY KEY CHECK(singleton=1), high_water REAL NOT NULL);
                    CREATE TABLE IF NOT EXISTS abuse_events (
                        event_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, peer TEXT NOT NULL,
                        category TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL,
                        at REAL NOT NULL, bytes INTEGER NOT NULL DEFAULT 0,
                        reserved INTEGER NOT NULL DEFAULT 0);
                    CREATE INDEX IF NOT EXISTS abuse_events_window ON abuse_events(owner_id,category,at);
                    CREATE INDEX IF NOT EXISTS abuse_events_fingerprint ON abuse_events(owner_id,peer,category,fingerprint,at);
                    CREATE TABLE IF NOT EXISTS abuse_videos (
                        video_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, peer TEXT NOT NULL,
                        fingerprint TEXT NOT NULL, at REAL NOT NULL,
                        reserved_micro_usd INTEGER NOT NULL DEFAULT 0
                            CHECK(reserved_micro_usd BETWEEN 0 AND 200000));
                    CREATE INDEX IF NOT EXISTS abuse_videos_window ON abuse_videos(owner_id,at);
                ''')
        except sqlite3.Error:
            raise AbuseRejected('abuse_limits_unavailable') from None

    @contextmanager
    def transaction(self, scope):
        _valid_scope(scope)
        try:
            with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                if row is None or str(row[0]) != str(scope.owner_id):
                    raise AbuseRejected('abuse_scope_invalid')
                now = float(self.clock())
                if not math.isfinite(now) or now <= 0:
                    raise AbuseRejected('abuse_limits_unavailable')
                prior = db.execute('SELECT high_water FROM abuse_clock WHERE singleton=1').fetchone()
                # Never let wall-clock rollback reopen a spent window.
                now = max(now, prior[0] if prior else now)
                db.execute('INSERT INTO abuse_clock VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET high_water=excluded.high_water', (now,))
                db.execute('DELETE FROM abuse_events WHERE at < ?', (now - 7 * DAY,))
                db.execute('DELETE FROM abuse_videos WHERE at < ?', (now - 30 * DAY,))
                yield db, now, _digest(scope.connection_id, scope.chat_id)
        except sqlite3.Error:
            raise AbuseRejected('abuse_limits_unavailable') from None

    def owner_scope(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=2)) as db:
                row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            return _valid_scope(RequestScope(int(row[0]), request_id=uuid.uuid4().hex))
        except (sqlite3.Error, TypeError, ValueError, IndexError):
            raise AbuseRejected('abuse_limits_unavailable') from None

    @staticmethod
    def window(db, now, owner, peer, category, seconds, maximum, *, global_=False):
        clause = '' if global_ else ' AND peer=?'
        values = (owner, category, now - seconds) + (() if global_ else (peer,))
        count = db.execute('SELECT COUNT(*) FROM abuse_events WHERE owner_id=? AND category=? AND at>?'+clause, values).fetchone()[0]
        if count >= maximum:
            raise AbuseRejected('abuse_rate_limit')

    @staticmethod
    def new_dialogue(db, now, scope, peer):
        if not scope.connection_id and scope.chat_id == 0:
            return
        # A newly encountered person cannot multiply all per-person allowances
        # without bound. Previously admitted active peers keep their own limits.
        values = (scope.owner_id, now - DAY)
        if db.execute("SELECT 1 FROM abuse_events WHERE owner_id=? AND at>? AND peer=? AND category IN ('paid','work') LIMIT 1", (*values,peer)).fetchone():
            return
        count = db.execute("SELECT count(DISTINCT peer) FROM abuse_events WHERE owner_id=? AND at>? AND category IN ('paid','work') AND peer!=?", (*values,_digest('',0))).fetchone()[0]
        if count >= 30:
            raise AbuseRejected('abuse_rate_limit')

    def admit_work(self, kind, scope, fingerprint='', size=0):
        if type(size) is not int or not 0 <= size <= 20 * 1024 * 1024:
            raise AbuseRejected('abuse_media_limit')
        event = _digest('work', scope.owner_id, scope.connection_id, scope.chat_id, scope.request_id, kind)
        fp = _digest(kind, fingerprint) if fingerprint else ''
        with self.transaction(scope) as (db, now, peer):
            own = not scope.connection_id and scope.chat_id == 0
            category = 'owner_work' if own else 'work'
            self.new_dialogue(db,now,scope,peer)
            self.window(db, now, scope.owner_id, peer, category, 600, 20 if own else 8)
            self.window(db, now, scope.owner_id, peer, category, DAY, 60 if own else 40)
            self.window(db, now, scope.owner_id, peer, category, DAY, 100, global_=True)
            if db.execute('SELECT 1 FROM abuse_events WHERE event_id=?', (event,)).fetchone():
                raise AbuseRejected('abuse_duplicate')
            if fp and db.execute("SELECT 1 FROM abuse_events WHERE owner_id=? AND peer=? AND category=? AND fingerprint=? AND at>?", (scope.owner_id, peer, category, fp, now-DAY)).fetchone():
                raise AbuseRejected('abuse_duplicate')
            used = db.execute("SELECT COALESCE(SUM(bytes),0) FROM abuse_events WHERE owner_id=? AND category=? AND at>?", (scope.owner_id, category, now-DAY)).fetchone()[0]
            if used + size > 200 * 1024 * 1024:
                raise AbuseRejected('abuse_media_limit')
            db.execute('INSERT INTO abuse_events(event_id,owner_id,peer,category,kind,fingerprint,at,bytes) VALUES(?,?,?,?,?,?,?,?)', (event,scope.owner_id,peer,category,kind,fp,now,size))

    def begin_video(self, scope, file_unique_id=''):
        identity = _digest('video', scope.owner_id, scope.connection_id, scope.chat_id, scope.request_id)
        fp = _digest(file_unique_id) if file_unique_id else identity
        with self.transaction(scope) as (db, now, peer):
            for seconds, maximum, global_ in ((3600,3,False),(DAY,5,False),(DAY,10,True)):
                clause = '' if global_ else ' AND peer=?'
                values = (scope.owner_id,now-seconds) + (() if global_ else (peer,))
                if db.execute('SELECT COUNT(*) FROM abuse_videos WHERE owner_id=? AND at>?'+clause,values).fetchone()[0] >= maximum:
                    raise AbuseRejected('abuse_rate_limit')
            if db.execute('SELECT 1 FROM abuse_videos WHERE video_id=? OR (owner_id=? AND peer=? AND fingerprint=? AND at>?)', (identity, scope.owner_id,peer,fp,now-DAY)).fetchone():
                raise AbuseRejected('abuse_duplicate')
            db.execute('INSERT INTO abuse_videos(video_id,owner_id,peer,fingerprint,at) VALUES(?,?,?,?,?)', (identity,scope.owner_id,peer,fp,now))
        return identity

    def admit_provider(self, kind, model, fingerprint='', *, scope=None):
        scope = scope or _scope.get() or self.owner_scope()
        if not isinstance(kind, str) or not re.fullmatch('[a-z_]{1,32}',kind) or not isinstance(model,str) or not 0 < len(model) <= 128:
            raise AbuseRejected('abuse_scope_invalid')
        if kind == 'video' and not scope.video_ids:
            raise AbuseRejected('abuse_scope_invalid')
        if scope.video_ids:
            self.require_video_model(model)
        counting = kind == 'token_count'
        own = not scope.connection_id and scope.chat_id == 0
        category = ('owner_' if own else '') + ('count' if counting else 'paid')
        fp = _digest(kind, model, fingerprint)
        event = uuid.uuid4().hex if counting else _digest(scope.owner_id,scope.connection_id,scope.chat_id,scope.request_id,kind,model,fingerprint)
        with self.transaction(scope) as (db,now,peer):
            if scope.video_ids and now >= PRICE_VALID_UNTIL:
                raise AbuseRejected('video_cost_unavailable')
            if not counting:
                self.new_dialogue(db,now,scope,peer)
            if counting:
                windows = ((60,60,False),(DAY,600,False),(60,180,True),(DAY,3000,True))
            else:
                windows = ((60,6,False),(3600,30,False),(DAY,60,False),(60,60,True),(DAY,300,True))
            for seconds,maximum,global_ in windows:
                self.window(db,now,scope.owner_id,peer,category,seconds,maximum,global_=global_)
            if not counting and db.execute('SELECT 1 FROM abuse_events WHERE event_id=? OR (owner_id=? AND peer=? AND category=? AND fingerprint=? AND at>?)', (event,scope.owner_id,peer,category,fp,now-300)).fetchone():
                raise AbuseRejected('abuse_duplicate')
            # Bind every participating video to this exact owner and peer.
            for video in scope.video_ids:
                if not db.execute('SELECT 1 FROM abuse_videos WHERE video_id=? AND owner_id=? AND peer=?', (video,scope.owner_id,peer)).fetchone():
                    raise AbuseRejected('abuse_scope_invalid')
            db.execute('INSERT INTO abuse_events(event_id,owner_id,peer,category,kind,fingerprint,at) VALUES(?,?,?,?,?,?,?)', (event,scope.owner_id,peer,category,kind,fp,now))
        return ProviderPermit(event,scope,model,kind,self)

    def require_video_model(self, model):
        if self.clock() >= PRICE_VALID_UNTIL or model not in ('gpt-5.6-sol','gpt-5.6-luna','gpt-4o-mini-transcribe-2025-12-15'):
            raise AbuseRejected('video_cost_unavailable')

    def reserve(self, permit, amount):
        if not isinstance(permit, ProviderPermit) or permit.runtime is not self:
            raise AbuseRejected('abuse_scope_invalid')
        if not permit.scope.video_ids:
            return
        self.require_video_model(permit.model)
        if type(amount) is not int or not 0 < amount <= VIDEO_CAP:
            raise AbuseRejected('video_budget_exceeded')
        with self.transaction(permit.scope) as (db,now,peer):
            if now >= PRICE_VALID_UNTIL:
                raise AbuseRejected('video_cost_unavailable')
            event = db.execute("SELECT reserved FROM abuse_events WHERE event_id=? AND owner_id=? AND peer=? AND category IN ('paid','owner_paid')", (permit.attempt_id,permit.scope.owner_id,peer)).fetchone()
            if event is None or event[0] != 0:
                raise AbuseRejected('abuse_duplicate')
            for video in permit.scope.video_ids:
                row = db.execute('SELECT reserved_micro_usd FROM abuse_videos WHERE video_id=? AND owner_id=? AND peer=?', (video,permit.scope.owner_id,peer)).fetchone()
                if row is None:
                    raise AbuseRejected('abuse_scope_invalid')
                if row[0] + amount > VIDEO_CAP:
                    raise AbuseRejected('video_budget_exceeded')
            for video in permit.scope.video_ids:
                db.execute('UPDATE abuse_videos SET reserved_micro_usd=reserved_micro_usd+? WHERE video_id=?', (amount,video))
            db.execute('UPDATE abuse_events SET reserved=? WHERE event_id=?', (amount,permit.attempt_id))


def initialize_runtime_limits(path=None):
    global _runtime
    if path is None:
        from storage import DB_PATH
        path = DB_PATH
    _runtime = AbuseLimits(path)
    return _runtime


def _active():
    if _runtime is None and os.getenv('SECRETARY_ENV','development') != 'development':
        raise AbuseRejected('abuse_limits_unavailable')
    return _runtime


def admit_work(kind, owner_id, connection_id, chat_id, request_id, fingerprint='', size=0):
    runtime = _active()
    if runtime:
        runtime.admit_work(kind,RequestScope(owner_id,connection_id,chat_id,str(request_id)),fingerprint,size)


def begin_video(owner_id, connection_id, chat_id, message_id, file_unique_id=''):
    runtime = _active()
    scope = RequestScope(owner_id,connection_id,chat_id,str(message_id))
    return runtime.begin_video(scope,file_unique_id) if runtime else _digest('test-video',owner_id,connection_id,chat_id,message_id)


def admit_provider(kind, model, fingerprint=''):
    runtime = _active()
    return runtime.admit_provider(kind,model,fingerprint) if runtime else None


def admit_owner_work(kind, *, size=0):
    """Bound explicit authenticated owner file operations before I/O/decoding."""
    runtime = _active()
    if runtime:
        runtime.admit_work(kind, runtime.owner_scope(), size=size)


def require_video_model(model):
    runtime = _active()
    if runtime and has_video_budget():
        runtime.require_video_model(model)


def reserve_cost(permit, input_tokens, max_output_tokens):
    if permit is None or not permit.scope.video_ids:
        return
    if (type(input_tokens) is not int or type(max_output_tokens) is not int
            or not 0 < input_tokens <= 272000 or not 0 < max_output_tokens <= 4096):
        raise AbuseRejected('video_cost_unavailable')
    # Cache-write premiums are included; no discount for cache hits is assumed.
    if permit.model == 'gpt-5.6-sol':
        amount = input_tokens * 5 + max_output_tokens * 20
    elif permit.model == 'gpt-5.6-luna':
        amount = (input_tokens+3)//4 + (max_output_tokens*6+4)//5
    else:
        raise AbuseRejected('video_cost_unavailable')
    permit.runtime.reserve(permit,amount)


def reserve_asr(permit):
    if permit is not None and permit.scope.video_ids:
        if permit.model != 'gpt-4o-mini-transcribe-2025-12-15':
            raise AbuseRejected('video_cost_unavailable')
        permit.runtime.reserve(permit,ASR_RESERVE)
