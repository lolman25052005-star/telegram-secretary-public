"""Telegram Mini App authentication. No Telegram Update or message ID is fabricated."""
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import math
import re
import secrets
import time
from urllib.parse import parse_qsl


class MiniAppError(ValueError):
    def __init__(self, code, status=400):
        self.code, self.status = code, status
        super().__init__(code)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise MiniAppError('invalid_request')
        result[key] = value
    return result


@dataclass(frozen=True)
class VerifiedMiniAppIdentity:
    # Internal server value, issued only after validating signed Telegram data.
    user_id: int
    bot_id: int
    session_id: str = field(repr=False)
    expires_at: float

    def valid(self, owner, now=None):
        instant = time.time() if now is None else now
        return (type(instant) in (int, float) and math.isfinite(instant) and instant > 0
                and type(owner) is int and type(self.user_id) is int
                and 0 < owner == self.user_id < 2**63
                and type(self.bot_id) is int and 0 < self.bot_id < 2**63
                and isinstance(self.session_id, str)
                and re.fullmatch(r'[A-Za-z0-9_-]{43}', self.session_id) is not None
                and type(self.expires_at) in (int, float)
                and math.isfinite(self.expires_at)
                and instant < self.expires_at <= instant + 1800)


@dataclass(frozen=True)
class MiniAppCommand:
    identity: VerifiedMiniAppIdentity
    request_id: str

    @property
    def owner_id(self):
        return self.identity.user_id

    def valid(self):
        return (isinstance(self.identity, VerifiedMiniAppIdentity)
                and self.identity.valid(self.owner_id)
                and isinstance(self.request_id, str)
                and re.fullmatch(r'[A-Za-z0-9_-]{20,80}', self.request_id) is not None)


def claim_command(db, command):
    """Separate web command lane; it never advances Telegram message watermarks."""
    if not isinstance(command, MiniAppCommand) or not command.valid():
        raise MiniAppError('unauthorized', 401)
    db.execute('''CREATE TABLE IF NOT EXISTS miniapp_commands (
        owner_id INTEGER NOT NULL, session_id TEXT NOT NULL, request_id TEXT NOT NULL,
        expires_at REAL NOT NULL, PRIMARY KEY(owner_id,session_id,request_id))''')
    db.execute('DELETE FROM miniapp_commands WHERE expires_at<?', (time.time() - 1800,))
    return db.execute('INSERT OR IGNORE INTO miniapp_commands VALUES(?,?,?,?)',
        (command.owner_id, command.identity.session_id, command.request_id,
         command.identity.expires_at)).rowcount == 1


class Sessions:
    TTL = 900

    def __init__(self, bot_token, bot_id, owner, *, clock=time.time):
        if (not isinstance(bot_token, str) or not 1 <= len(bot_token) <= 4096
                or type(bot_id) is not int or not 0 < bot_id < 2**63 or not callable(owner)
                or not callable(clock)):
            raise MiniAppError('invalid_configuration')
        self._token, self.bot_id, self.owner, self.clock = bot_token, bot_id, owner, clock
        self._sessions, self._used, self._attempts = {}, {}, []

    def exchange(self, raw, *, existing_token=None):
        now = self.clock()
        self._sessions = {k: v for k, v in self._sessions.items() if v[0].expires_at > now}
        self._used = {k: v for k, v in self._used.items() if v > now}
        if not isinstance(raw, str) or not 1 <= len(raw) <= 8192 or re.search(r'%(?![0-9A-Fa-f]{2})', raw):
            raise MiniAppError('unauthorized', 401)
        try:
            raw_digest = hashlib.sha256(raw.encode('utf-8')).digest()
        except UnicodeError:
            raise MiniAppError('unauthorized', 401) from None
        existing = self._sessions.get(existing_token) if isinstance(existing_token, str) else None
        if existing is not None and hmac.compare_digest(raw_digest, existing[2]):
            # A reload may resume exactly the session previously issued from these
            # signed bytes. Recheck owner and original expiry; never slide the TTL.
            # An unrelated cookie or different initData must pass the complete
            # signature/freshness/single-use path below and cannot recover its CSRF.
            self.get(existing_token)
            self._admit_owner(now)
            return existing_token, existing[1]
        try:
            pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, max_num_fields=20,
                              encoding='utf-8', errors='strict')
            values = unique_object(pairs)
            if any(re.fullmatch(r'[a-z_]{1,64}', key) is None for key in values):
                raise ValueError
            supplied = values.pop('hash', '')
            if not re.fullmatch(r'[0-9a-f]{64}', supplied):
                raise ValueError
            check = '\n'.join(f'{key}={values[key]}' for key in sorted(values))
            secret = hmac.new(b'WebAppData', self._token.encode(), hashlib.sha256).digest()
            expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(supplied, expected):
                raise ValueError
            if not re.fullmatch(r'[0-9]{1,12}', values.get('auth_date', '')):
                raise ValueError
            stamp = int(values['auth_date'])
            user = json.loads(values['user'], object_pairs_hook=unique_object)
            owner = self.owner()
            if (not now - 300 <= stamp <= now + 30 or type(owner) is not int or not 0 < owner < 2**63
                    or type(user) is not dict or type(user.get('id')) is not int
                    or user['id'] != owner or user.get('is_bot', False) is not False
                    or values.get('chat_type', 'sender') not in {'sender', 'private'}):
                raise ValueError
        except Exception:
            raise MiniAppError('unauthorized', 401) from None
        if supplied in self._used:
            raise MiniAppError('expired_session', 401)
        # Unsigned public requests must not consume the owner's login allowance.
        # The HTTP layer separately bounds anonymous body parsing/concurrency.
        self._admit_owner(now)
        # A fresh verified launch replaces the oldest owner lease. Revoked
        # cookies remain invalid, and consumed initData stays consumed.
        self._sessions = {k:v for k,v in self._sessions.items() if v[0].user_id == owner}
        if len(self._sessions) >= 8:
            oldest = min(self._sessions, key=lambda token:self._sessions[token][0].expires_at)
            del self._sessions[oldest]
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        identity = VerifiedMiniAppIdentity(owner, self.bot_id, token, now + self.TTL)
        self._sessions[token] = (identity, csrf, raw_digest)
        self._used[supplied] = now + 360
        return token, csrf

    def _admit_owner(self, now):
        self._attempts = [x for x in self._attempts if x > now - 60]
        if len(self._attempts) >= 20:
            raise MiniAppError('rate_limited', 429)
        self._attempts.append(now)

    def get(self, token, csrf=None):
        if not isinstance(token, str) or re.fullmatch(r'[A-Za-z0-9_-]{43}', token) is None:
            raise MiniAppError('unauthorized', 401)
        item = self._sessions.get(token)
        try:
            valid = item is not None and item[0].valid(self.owner(), self.clock())
        except Exception:
            valid = False
        if not valid:
            raise MiniAppError('unauthorized', 401)
        if csrf is not None and (not isinstance(csrf, str)
                or re.fullmatch(r'[A-Za-z0-9_-]{43}', csrf) is None
                or not hmac.compare_digest(csrf, item[1])):
            raise MiniAppError('forbidden', 403)
        return item[0]
