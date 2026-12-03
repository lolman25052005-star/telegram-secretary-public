"""Bounded web action ledger and short-lived confirmations, without private body logs."""
from contextlib import closing
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time

from miniapp_auth import MiniAppError, VerifiedMiniAppIdentity


def fingerprint(value):
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':'), allow_nan=False).encode()
        if len(encoded) > 32768:
            raise ValueError
        return hashlib.sha256(encoded).hexdigest()
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise MiniAppError('invalid_request') from None


class WebState:
    def __init__(self, path, owner):
        self.path, self.owner = path, owner
        self.confirmations = {}

    def claim(self, identity, request_id, action, payload, revision):
        if not isinstance(identity, VerifiedMiniAppIdentity) or not identity.valid(self.owner()):
            raise MiniAppError('unauthorized', 401)
        if (not isinstance(action, str) or re.fullmatch(r'[a-z_.]{1,60}', action) is None
                or type(payload) is not dict):
            raise MiniAppError('invalid_request')
        if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{20,80}', request_id):
            raise MiniAppError('invalid_request')
        digest, now = fingerprint([action, payload, revision]), time.time()
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            if not owner or owner[0] != str(identity.user_id):
                raise MiniAppError('unauthorized', 401)
            if not identity.valid(int(owner[0])):
                raise MiniAppError('unauthorized', 401)
            db.execute('''CREATE TABLE IF NOT EXISTS miniapp_actions (
                owner_id INTEGER NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
                action TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(owner_id,request_id))''')
            db.execute('DELETE FROM miniapp_actions WHERE created_at<?', (now - 86400,))
            row = db.execute('SELECT fingerprint,state FROM miniapp_actions WHERE owner_id=? AND request_id=?',
                             (identity.user_id, request_id)).fetchone()
            if row:
                raise MiniAppError('already_attempted' if hmac.compare_digest(row[0], digest) else 'conflict', 409)
            count = db.execute('SELECT count(*) FROM miniapp_actions WHERE owner_id=? AND created_at>?',
                               (identity.user_id, now - 60)).fetchone()[0]
            if count >= 30:
                raise MiniAppError('rate_limited', 429)
            if action == 'ask':
                count = db.execute("SELECT count(*) FROM miniapp_actions WHERE owner_id=? AND action='ask'",
                                   (identity.user_id,)).fetchone()[0]
                if count >= 50:
                    raise MiniAppError('rate_limited', 429)
            db.execute('INSERT INTO miniapp_actions VALUES(?,?,?,?,?,?)',
                       (identity.user_id, request_id, digest, action, 'started', now))

    def finish(self, identity, request_id):
        if not isinstance(identity, VerifiedMiniAppIdentity) or not identity.valid(self.owner()):
            raise MiniAppError('unauthorized', 401)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            if not owner or owner[0] != str(identity.user_id):
                raise MiniAppError('unauthorized', 401)
            db.execute("UPDATE miniapp_actions SET state='finished' WHERE owner_id=? AND request_id=?",
                       (identity.user_id, request_id))

    def confirmation(self, identity, action, payload, revision):
        if not isinstance(identity, VerifiedMiniAppIdentity) or not identity.valid(self.owner()):
            raise MiniAppError('unauthorized', 401)
        if type(payload) is not dict:
            raise MiniAppError('invalid_request')
        now = time.time()
        self.confirmations = {k: v for k, v in self.confirmations.items() if v[0] > now}
        content = dict(payload)
        supplied = content.pop('confirmation_token', None)
        digest = fingerprint([identity.session_id, action, content, revision])
        if supplied is None:
            if len(self.confirmations) >= 30:
                raise MiniAppError('rate_limited', 429)
            token = secrets.token_urlsafe(32)
            self.confirmations[token] = (now + 120, digest)
            return token
        if not isinstance(supplied, str):
            raise MiniAppError('invalid_request')
        saved = self.confirmations.pop(supplied, None)
        if saved is None or not hmac.compare_digest(saved[1], digest):
            raise MiniAppError('stale', 409)
        return None
