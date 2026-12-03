"""Optional Google state: no secrets, network, or import/construction-time I/O.

The caller verifies the Google account before configuring it, and rechecks the
account immediately before an external request or Telegram delivery. A claimed
operation is never automatically reclaimed: a crash can make its outcome unknown.
"""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from owner_context import OwnerContextIdentity
from miniapp_auth import VerifiedMiniAppIdentity, MiniAppCommand, MiniAppError, claim_command
import storage


MAX_MAIL_CACHE = 100
MAX_MAIL_BATCH = 1000
DEFAULT_PROPOSAL_SECONDS = 1800


class GoogleStateError(ValueError):
    """Fixed, non-private reason codes only."""


@dataclass(frozen=True)
class GoogleAccount:
    owner_id: int
    email: str = field(repr=False)
    generation: str
    calendar_id: str = "primary"


@dataclass(frozen=True)
class MailHeader:
    message_id: str = field(repr=False)
    sender: str = field(repr=False)
    subject: str = field(repr=False)
    date: str = field(repr=False)
    source: str = "gmail"


@dataclass(frozen=True)
class CalendarProposal:
    proposal_id: str
    revision: int
    status: str
    title: str = field(repr=False)
    start: str = field(repr=False)
    end: str = field(repr=False)
    time_zone: str
    location: str | None = field(repr=False)
    interlocutor_key: str | None = field(repr=False)
    expires_at: float
    event_id: str
    payload_fingerprint: str
    confirmation_after_message_id: int
    notice_state: str
    duration_proposed: bool = False

    @property
    def payload(self):
        # A fresh value prevents caller mutation from changing the durable intent.
        result = {"id": self.event_id, "summary": self.title,
                  "start": {"dateTime": self.start, "timeZone": self.time_zone},
                  "end": {"dateTime": self.end, "timeZone": self.time_zone}}
        if self.location is not None:
            result["location"] = self.location
        return result


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _text(value, limit, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit
            or (not empty and not value.strip())):
        raise GoogleStateError("google_input_invalid")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise GoogleStateError("google_input_invalid") from None
    return value


def _email(value):
    value = _text(value, 254)
    if re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}", value) is None:
        raise GoogleStateError("google_account_invalid")
    return value.lower()


def _token(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        raise GoogleStateError("google_input_invalid")
    return value


def _cursor(value):
    value = _text(value, 128)
    if re.fullmatch(r"[0-9]+", value) is None:
        raise GoogleStateError("google_cursor_invalid")
    return value


def _header(item):
    if isinstance(item, dict):
        if set(item) - {"message_id", "sender", "subject", "date", "source"}:
            raise GoogleStateError("google_mail_header_invalid")
        try:
            item = MailHeader(**item)
        except TypeError:
            raise GoogleStateError("google_mail_header_invalid") from None
    if not isinstance(item, MailHeader):
        raise GoogleStateError("google_mail_header_invalid")
    if (not isinstance(item.message_id, str)
            or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", item.message_id) is None):
        raise GoogleStateError("google_mail_header_invalid")
    for value, size in ((item.sender, 1000), (item.subject, 2000), (item.date, 256)):
        _text(value, size, empty=True)
    if item.source not in ("gmail", "yandex", "university"):
        raise GoogleStateError("google_mail_header_invalid")
    return item


def _calendar_fields(title, start, end, time_zone, location, interlocutor_key):
    _text(title, 500)
    for value in (start, end):
        _text(value, 80)
    _text(time_zone, 100)
    try:
        first, last = datetime.fromisoformat(start), datetime.fromisoformat(end)
        zone = ZoneInfo(time_zone)
        if (first.tzinfo is None or last.tzinfo is None or first >= last
                or first.utcoffset() != first.astimezone(zone).utcoffset()
                or last.utcoffset() != last.astimezone(zone).utcoffset()):
            raise ValueError
    except (ValueError, TypeError, OverflowError, ZoneInfoNotFoundError):
        raise GoogleStateError("google_calendar_time_invalid") from None
    if location is not None:
        _text(location, 1000)
    if interlocutor_key is not None:
        _text(interlocutor_key, 256)
    return title, start, end, time_zone, location, interlocutor_key


def _fingerprint(event_id, title, start, end, time_zone, location, *, duration_proposed=False):
    payload = {"id": event_id, "summary": title,
               "start": {"dateTime": start, "timeZone": time_zone},
               "end": {"dateTime": end, "timeZone": time_zone}}
    if location is not None:
        payload["location"] = location
    if duration_proposed:
        # Bound owner approval to the disclosed assumption. Old versions cannot
        # claim this new intent without recognizing the warning after rollback.
        payload["proposal_metadata"] = {"duration_proposed": True}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class GoogleState:
    def __init__(self, connect=None, *, clock=time.time):
        self.connect = connect if connect is not None else lambda: sqlite3.connect(storage.DB_PATH)
        self.clock = clock

    @staticmethod
    def _owner(db, owner_id):
        if not _positive(owner_id):
            raise GoogleStateError("google_owner_denied")
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if row is None or row[0] != str(owner_id):
            raise GoogleStateError("google_owner_denied")

    @staticmethod
    def _identity(identity):
        if isinstance(identity, VerifiedMiniAppIdentity):
            if not identity.valid(identity.user_id):
                raise GoogleStateError("google_owner_denied")
            return identity.user_id
        if (not isinstance(identity, OwnerContextIdentity) or not _positive(identity.user_id)
                or type(identity.chat_id) is not int or identity.chat_id != identity.user_id
                or identity.chat_type != "private" or identity.user_is_bot is not False
                or identity.update_kind != "message" or identity.business_connection_id is not None
                or identity.sender_business_bot_id is not None):
            raise GoogleStateError("google_owner_denied")
        return identity.user_id

    @staticmethod
    def _account(db, account):
        if (not isinstance(account, GoogleAccount) or account.calendar_id != "primary"
                or not _positive(account.owner_id)):
            raise GoogleStateError("google_account_stale")
        row = db.execute("SELECT email,generation FROM google_accounts WHERE owner_id=? AND active=1",
                         (account.owner_id,)).fetchone()
        if row is None or tuple(row) != (account.email, account.generation):
            raise GoogleStateError("google_account_stale")

    def _run(self, operation, *, owner_id=None, account=None, write=False):
        try:
            with closing(self.connect()) as db:
                if (not isinstance(db, sqlite3.Connection) or db.in_transaction
                        or getattr(db, "autocommit", None) is True):
                    raise GoogleStateError("google_connection_invalid")
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    if owner_id is not None:
                        self._owner(db, owner_id)
                    if account is not None:
                        self._owner(db, account.owner_id)
                        self._account(db, account)
                    result = operation(db)
                    if owner_id is not None:
                        self._owner(db, owner_id)
                    if account is not None:
                        self._owner(db, account.owner_id)
                        self._account(db, account)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
                # Fresh post-commit lookup also protects returned private values.
                if owner_id is not None:
                    self._owner(db, owner_id)
                if account is not None:
                    self._owner(db, account.owner_id)
                    self._account(db, account)
                return result
        except GoogleStateError:
            raise
        except Exception:
            raise GoogleStateError("google_state_unavailable") from None

    def initialize(self):
        def create(db):
            statements = (
                """CREATE TABLE IF NOT EXISTS google_accounts (
                    owner_id INTEGER PRIMARY KEY,email TEXT NOT NULL,generation TEXT NOT NULL,
                    active INTEGER NOT NULL DEFAULT 0,cursor TEXT)""",
                """CREATE TABLE IF NOT EXISTS google_mail_seen (
                    owner_id INTEGER NOT NULL,generation TEXT NOT NULL,message_id TEXT NOT NULL,
                    notice_state TEXT NOT NULL,PRIMARY KEY(owner_id,generation,message_id))""",
                """CREATE TABLE IF NOT EXISTS google_mail_headers (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,owner_id INTEGER NOT NULL,
                    generation TEXT NOT NULL,message_id TEXT NOT NULL,sender TEXT NOT NULL,
                    subject TEXT NOT NULL,date TEXT NOT NULL,source TEXT NOT NULL,
                    UNIQUE(owner_id,generation,message_id))""",
                """CREATE TABLE IF NOT EXISTS google_mail_staging (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,owner_id INTEGER NOT NULL,
                    generation TEXT NOT NULL,expected_cursor TEXT NOT NULL,message_id TEXT NOT NULL,
                    sender TEXT NOT NULL,subject TEXT NOT NULL,date TEXT NOT NULL,source TEXT NOT NULL,
                    UNIQUE(owner_id,generation,expected_cursor,message_id))""",
                """CREATE TABLE IF NOT EXISTS google_calendar_proposals (
                    owner_id INTEGER NOT NULL,generation TEXT NOT NULL,proposal_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,status TEXT NOT NULL,title TEXT NOT NULL,
                    start TEXT NOT NULL,end TEXT NOT NULL,time_zone TEXT NOT NULL,location TEXT,
                    interlocutor_key TEXT,expires_at REAL NOT NULL,event_id TEXT NOT NULL UNIQUE,
                    payload_fingerprint TEXT NOT NULL,confirmation_after_message_id INTEGER NOT NULL,
                    notice_state TEXT NOT NULL DEFAULT 'blocked',confirmed_bot_id INTEGER,
                    confirmed_message_id INTEGER)""",
                """CREATE TABLE IF NOT EXISTS google_owner_commands (
                    owner_id INTEGER NOT NULL,bot_id INTEGER NOT NULL,chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,PRIMARY KEY(owner_id,bot_id,chat_id))""",
                """CREATE TABLE IF NOT EXISTS google_mail_summaries (
                    owner_id INTEGER NOT NULL,generation TEXT NOT NULL,message_id TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,claimed_at REAL NOT NULL,status TEXT NOT NULL,
                    summary TEXT,PRIMARY KEY(owner_id,generation,message_id,fingerprint))""",
            )
            for statement in statements:
                db.execute(statement)
            columns = {row[1] for row in db.execute('PRAGMA table_info(google_calendar_proposals)')}
            if 'duration_proposed' not in columns:
                db.execute('ALTER TABLE google_calendar_proposals ADD COLUMN duration_proposed INTEGER NOT NULL DEFAULT 0 CHECK(duration_proposed IN (0,1))')
            columns = {row[1] for row in db.execute('PRAGMA table_info(google_mail_summaries)')}
            if 'model' not in columns:
                # Old summaries and unknown attempts stay intact; the old
                # release uses named columns and can still read this table.
                db.execute('ALTER TABLE google_mail_summaries ADD COLUMN model TEXT')
        self._run(create, write=True)

    def configure_account(self, identity, email, *, verified_email):
        owner = self._identity(identity)
        email = _email(email)
        if email != _email(verified_email):
            raise GoogleStateError("google_account_mismatch")
        account = GoogleAccount(owner, email, uuid.uuid4().hex)
        def configure(db):
            db.execute("""INSERT INTO google_accounts(owner_id,email,generation,active,cursor)
                VALUES (?,?,?,1,NULL) ON CONFLICT(owner_id) DO UPDATE SET email=excluded.email,
                generation=excluded.generation,active=1,cursor=NULL""",
                       (owner, account.email, account.generation))
            return account
        return self._run(configure, owner_id=owner, write=True)

    def current_account(self, identity):
        owner = self._identity(identity)
        def read(db):
            row = db.execute("SELECT email,generation FROM google_accounts WHERE owner_id=? AND active=1",
                             (owner,)).fetchone()
            return None if row is None else GoogleAccount(owner, row["email"], row["generation"])
        return self._run(read, owner_id=owner)

    def disconnect_account(self, identity):
        owner = self._identity(identity)
        return self._run(lambda db: db.execute("UPDATE google_accounts SET active=0 WHERE owner_id=?",
                                              (owner,)).rowcount == 1, owner_id=owner, write=True)

    def account_is_current(self, account):
        try:
            return self._run(lambda db: True, account=account)
        except GoogleStateError:
            return False

    def get_cursor(self, account):
        return self._run(lambda db: db.execute("SELECT cursor FROM google_accounts WHERE owner_id=?",
                                              (account.owner_id,)).fetchone()[0], account=account)

    def set_cursor(self, account, cursor):
        """Establish a startup baseline only; never import old archive notices."""
        cursor = _cursor(cursor)
        return self._run(lambda db: db.execute("""UPDATE google_accounts SET cursor=?
            WHERE owner_id=? AND generation=? AND cursor IS NULL""",
            (cursor, account.owner_id, account.generation)).rowcount == 1, account=account, write=True)

    def commit_mail_batch(self, account, *, expected_cursor, next_cursor, items, complete=True):
        expected_cursor, next_cursor = _cursor(expected_cursor), _cursor(next_cursor)
        if int(next_cursor) < int(expected_cursor) or type(complete) is not bool:
            raise GoogleStateError("google_cursor_invalid")
        if not isinstance(items, (list, tuple)) or len(items) > MAX_MAIL_BATCH:
            raise GoogleStateError("google_mail_batch_invalid")
        headers = tuple(_header(item) for item in items)
        key = (account.owner_id, account.generation)
        def commit(db):
            if db.execute("SELECT cursor FROM google_accounts WHERE owner_id=?", (account.owner_id,)).fetchone()[0] != expected_cursor:
                return False
            for item in headers:
                db.execute("""INSERT OR IGNORE INTO google_mail_staging
                    (owner_id,generation,expected_cursor,message_id,sender,subject,date,source)
                    VALUES (?,?,?,?,?,?,?,?)""", (*key, expected_cursor, item.message_id,
                    item.sender, item.subject, item.date, item.source))
            count = db.execute("""SELECT COUNT(*) FROM google_mail_staging
                WHERE owner_id=? AND generation=? AND expected_cursor=?""", (*key, expected_cursor)).fetchone()[0]
            if count > MAX_MAIL_BATCH:
                raise GoogleStateError("google_mail_batch_invalid")
            if not complete:
                return True
            rows = db.execute("""SELECT * FROM google_mail_staging
                WHERE owner_id=? AND generation=? AND expected_cursor=? ORDER BY sequence""",
                (*key, expected_cursor)).fetchall()
            for row in rows:
                inserted = db.execute("""INSERT OR IGNORE INTO google_mail_seen
                    (owner_id,generation,message_id,notice_state) VALUES (?,?,?,'pending')""",
                    (*key, row["message_id"])).rowcount == 1
                if inserted:
                    db.execute("""INSERT INTO google_mail_headers
                        (owner_id,generation,message_id,sender,subject,date,source) VALUES (?,?,?,?,?,?,?)""",
                        (*key, row["message_id"], row["sender"], row["subject"], row["date"], row["source"]))
            db.execute("""DELETE FROM google_mail_headers WHERE owner_id=? AND generation=?
                AND sequence NOT IN (SELECT sequence FROM google_mail_headers WHERE owner_id=?
                AND generation=? ORDER BY sequence DESC LIMIT ?)""", (*key, *key, MAX_MAIL_CACHE))
            # Keep identifier/state tombstones forever; only the bounded header
            # cache is pruned. An evicted pending notice cannot be resurrected.
            db.execute("""UPDATE google_mail_seen SET notice_state='unknown'
                WHERE owner_id=? AND generation=? AND notice_state='pending' AND message_id NOT IN
                (SELECT message_id FROM google_mail_headers WHERE owner_id=? AND generation=?)""", (*key, *key))
            db.execute("DELETE FROM google_mail_staging WHERE owner_id=? AND generation=?", key)
            db.execute("UPDATE google_accounts SET cursor=? WHERE owner_id=?", (next_cursor, account.owner_id))
            return True
        return self._run(commit, account=account, write=True)

    @staticmethod
    def _mail_row(row):
        return MailHeader(*(row[name] for name in ("message_id", "sender", "subject", "date", "source")))

    def recent_mail(self, account, *, limit=10):
        if type(limit) is not int or not 1 <= limit <= MAX_MAIL_CACHE:
            raise GoogleStateError("google_mail_limit_invalid")
        return self._run(lambda db: tuple(self._mail_row(row) for row in db.execute(
            """SELECT * FROM google_mail_headers WHERE owner_id=? AND generation=?
            ORDER BY sequence DESC LIMIT ?""", (account.owner_id, account.generation, limit)).fetchall()), account=account)

    def claim_mail_notice(self, account, message_id=None):
        if message_id is not None:
            _text(message_id, 128)
        def claim(db):
            row = db.execute("""SELECT h.* FROM google_mail_headers h JOIN google_mail_seen s
                USING(owner_id,generation,message_id) WHERE h.owner_id=? AND h.generation=?
                AND s.notice_state='pending' AND (? IS NULL OR h.message_id=?)
                ORDER BY h.sequence DESC LIMIT 1""",
                (account.owner_id, account.generation, message_id, message_id)).fetchone()
            if row is None:
                return None
            db.execute("""UPDATE google_mail_seen SET notice_state='claimed'
                WHERE owner_id=? AND generation=? AND message_id=? AND notice_state='pending'""",
                (account.owner_id, account.generation, row["message_id"]))
            return self._mail_row(row)
        return self._run(claim, account=account, write=True)

    def finish_mail_notice(self, account, message_id, *, outcome):
        _text(message_id, 128)
        if outcome not in ("sent", "unknown"):
            raise GoogleStateError("google_notice_outcome_invalid")
        return self._run(lambda db: db.execute("""UPDATE google_mail_seen SET notice_state=?
            WHERE owner_id=? AND generation=? AND message_id=? AND notice_state='claimed'""",
            (outcome, account.owner_id, account.generation, message_id)).rowcount == 1, account=account, write=True)

    @staticmethod
    def _summary_key(message_id, fingerprint):
        if (not isinstance(message_id, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", message_id) is None
                or not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None):
            raise GoogleStateError("google_summary_input_invalid")

    def mail_summary(self, account, message_id, fingerprint, *, include_model=False):
        """Only explicit summary callers use this; no body is stored in this table."""
        self._summary_key(message_id, fingerprint)
        def read(db):
            row = db.execute("""SELECT status,summary,model FROM google_mail_summaries
                WHERE owner_id=? AND generation=? AND message_id=? AND fingerprint=?""",
                (account.owner_id, account.generation, message_id, fingerprint)).fetchone()
            return None if row is None else ((row["status"], row["summary"], row["model"])
                if include_model else (row["status"], row["summary"]))
        return self._run(read, account=account)

    def claim_mail_summary(self, account, message_id, fingerprint):
        """Reserve at most twenty paid attempts per account UTC day, with no replay."""
        self._summary_key(message_id, fingerprint)
        instant = float(self.clock())
        day = instant - instant % 86400
        def claim(db):
            row = db.execute("""SELECT status FROM google_mail_summaries WHERE
                owner_id=? AND generation=? AND message_id=? AND fingerprint=?""",
                (account.owner_id, account.generation, message_id, fingerprint)).fetchone()
            if row is not None:
                return "exists"
            count = db.execute("""SELECT COUNT(*) FROM google_mail_summaries WHERE
                owner_id=? AND claimed_at>=?""", (account.owner_id, day)).fetchone()[0]
            if count >= 20:
                return "limit"
            db.execute("""INSERT INTO google_mail_summaries
                (owner_id,generation,message_id,fingerprint,claimed_at,status)
                VALUES (?,?,?,?,?,'claimed')""",
                (account.owner_id, account.generation, message_id, fingerprint, instant))
            return "claimed"
        return self._run(claim, account=account, write=True)

    def finish_mail_summary(self, account, message_id, fingerprint, *, text=None, model=None):
        self._summary_key(message_id, fingerprint)
        if text is not None:
            _text(text, 1600)
        if model is not None and (text is None or type(model) is not str
                or re.fullmatch(r'[a-z][a-z0-9.-]{1,95}',model) is None):
            raise GoogleStateError('google_summary_model_invalid')
        def finish(db):
            changed = db.execute("""UPDATE google_mail_summaries SET status=?,summary=?,model=?
                WHERE owner_id=? AND generation=? AND message_id=? AND fingerprint=? AND status='claimed'""",
                ("ready" if text is not None else "unknown", text, model, account.owner_id,
                 account.generation, message_id, fingerprint)).rowcount == 1
            # Retain only 100 results, but keep minimal claims to prevent paid
            # retries after a crash, timeout, eviction or process restart.
            db.execute("""UPDATE google_mail_summaries SET summary=NULL,status='expired'
                WHERE owner_id=? AND summary IS NOT NULL AND rowid NOT IN
                (SELECT rowid FROM google_mail_summaries WHERE owner_id=? AND summary IS NOT NULL
                 ORDER BY claimed_at DESC,rowid DESC LIMIT 100)""", (account.owner_id, account.owner_id))
            return changed
        return self._run(finish, account=account, write=True)

    def _expiry(self, expires_at):
        instant = self.clock()
        value = instant + DEFAULT_PROPOSAL_SECONDS if expires_at is None else expires_at
        if (type(value) not in (int, float) or not math.isfinite(value)
                or not instant < value <= instant + 86400):
            raise GoogleStateError("google_calendar_expiry_invalid")
        return float(value)

    @staticmethod
    def _proposal(row):
        if row is None:
            return None
        return CalendarProposal(*(row[name] for name in (
            "proposal_id", "revision", "status", "title", "start", "end", "time_zone", "location",
            "interlocutor_key", "expires_at", "event_id", "payload_fingerprint",
            "confirmation_after_message_id", "notice_state")), duration_proposed=bool(row['duration_proposed']))

    @staticmethod
    def _row(db, account, proposal_id):
        return db.execute("""SELECT * FROM google_calendar_proposals
            WHERE owner_id=? AND generation=? AND proposal_id=?""",
            (account.owner_id, account.generation, proposal_id)).fetchone()

    def prepare_calendar(self, account, *, title, start, end, time_zone, location=None,
                         interlocutor_key=None, expires_at=None, confirmation_after_message_id=0,
                         duration_proposed=False):
        fields = _calendar_fields(title, start, end, time_zone, location, interlocutor_key)
        if (type(duration_proposed) is not bool or (duration_proposed and
                (interlocutor_key is None or datetime.fromisoformat(end).timestamp() - datetime.fromisoformat(start).timestamp() != 1800))):
            raise GoogleStateError('google_calendar_proposed_duration_invalid')
        expiry = self._expiry(expires_at)
        if type(confirmation_after_message_id) is not int or not 0 <= confirmation_after_message_id < 2**63:
            raise GoogleStateError("google_command_invalid")
        proposal_id, event_id = uuid.uuid4().hex, uuid.uuid4().hex
        fingerprint = _fingerprint(event_id, *fields[:5], duration_proposed=duration_proposed)
        def create(db):
            if interlocutor_key is not None:
                # A corrected interlocutor request supersedes only unstarted
                # intent for this exact owner/account/dialogue. A write that may
                # already have reached Google is never cancelled or replayed.
                db.execute("""UPDATE google_calendar_proposals SET status='cancelled',notice_state='blocked'
                    WHERE owner_id=? AND generation=? AND interlocutor_key=?
                    AND status IN ('awaiting','confirmed')""",
                    (account.owner_id, account.generation, interlocutor_key))
            db.execute("""INSERT INTO google_calendar_proposals
                (owner_id,generation,proposal_id,revision,status,title,start,end,time_zone,location,
                interlocutor_key,expires_at,event_id,payload_fingerprint,confirmation_after_message_id,duration_proposed)
                VALUES (?,?,?,1,'awaiting',?,?,?,?,?,?,?,?,?,?,?)""",
                (account.owner_id, account.generation, proposal_id, *fields, expiry, event_id,
                 fingerprint, confirmation_after_message_id, int(duration_proposed)))
            return self._proposal(self._row(db, account, proposal_id))
        return self._run(create, account=account, write=True)

    def get_calendar(self, account, proposal_id):
        _token(proposal_id)
        return self._run(lambda db: self._proposal(self._row(db, account, proposal_id)), account=account)

    def list_calendar(self, identity, account, *, limit=8, statuses=None):
        owner = self._identity(identity)
        if owner != account.owner_id:
            raise GoogleStateError("google_owner_denied")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise GoogleStateError("google_calendar_limit_invalid")
        allowed = ("awaiting", "confirmed", "creating", "created", "unknown", "cancelled")
        statuses = allowed[:-1] if statuses is None else statuses
        if (not isinstance(statuses, (tuple, list)) or not 1 <= len(statuses) <= len(allowed)
                or any(status not in allowed for status in statuses)):
            raise GoogleStateError("google_calendar_status_invalid")
        marks = ",".join("?" for _ in statuses)
        return self._run(lambda db: tuple(self._proposal(row) for row in db.execute(
            f"""SELECT * FROM google_calendar_proposals WHERE owner_id=? AND generation=?
            AND status IN ({marks}) ORDER BY rowid DESC LIMIT ?""",
            (owner, account.generation, *statuses, limit)).fetchall()), account=account)

    @staticmethod
    def _command(db, identity, bot_id, message_id):
        if (not isinstance(identity, OwnerContextIdentity)
                or not _positive(bot_id) or not _positive(message_id)):
            raise GoogleStateError("google_command_invalid")
        key = (identity.user_id, bot_id, identity.chat_id)
        row = db.execute("SELECT message_id FROM google_owner_commands WHERE owner_id=? AND bot_id=? AND chat_id=?", key).fetchone()
        if row is not None and message_id <= row[0]:
            return False
        db.execute("""INSERT INTO google_owner_commands(owner_id,bot_id,chat_id,message_id)
            VALUES (?,?,?,?) ON CONFLICT(owner_id,bot_id,chat_id) DO UPDATE SET message_id=excluded.message_id""",
            (*key, message_id))
        return True

    def confirm_calendar(self, identity, account, proposal_id, revision, *, bot_id, message_id):
        owner = self._identity(identity)
        _token(proposal_id)
        if owner != account.owner_id or not _positive(revision):
            raise GoogleStateError("google_owner_denied")
        def confirm(db):
            if not self._command(db, identity, bot_id, message_id):
                return False
            row = self._row(db, account, proposal_id)
            if (row is None or row["revision"] != revision or row["status"] != "awaiting"
                    or row["expires_at"] <= self.clock()
                    or message_id <= row["confirmation_after_message_id"]):
                return False
            db.execute("""UPDATE google_calendar_proposals SET status='confirmed',confirmed_bot_id=?,
                confirmed_message_id=? WHERE proposal_id=?""", (bot_id, message_id, proposal_id))
            return True
        return self._run(confirm, account=account, write=True)

    def confirm_calendar_web(self, identity, account, proposal_id, revision, request_id):
        """Verified Mini App session and its own replay ledger, never a fake message."""
        if not isinstance(identity, VerifiedMiniAppIdentity):
            raise GoogleStateError("google_owner_denied")
        owner = self._identity(identity)
        _token(proposal_id)
        if owner != account.owner_id or not _positive(revision):
            raise GoogleStateError("google_owner_denied")
        def confirm(db):
            self._identity(identity)
            try:
                if not claim_command(db, MiniAppCommand(identity, request_id)):
                    return False
            except MiniAppError:
                raise GoogleStateError("google_owner_denied") from None
            row = self._row(db, account, proposal_id)
            if (row is None or row["revision"] != revision or row["status"] != "awaiting"
                    or row["expires_at"] <= self.clock()):
                return False
            db.execute("""UPDATE google_calendar_proposals SET status='confirmed',confirmed_bot_id=?,
                confirmed_message_id=NULL WHERE proposal_id=?""", (identity.bot_id, proposal_id))
            self._identity(identity)
            return True
        return self._run(confirm, account=account, write=True)

    def cancel_calendar_web(self, identity, account, proposal_id, revision, request_id):
        if not isinstance(identity, VerifiedMiniAppIdentity):
            raise GoogleStateError("google_owner_denied")
        owner = self._identity(identity)
        _token(proposal_id)
        if owner != account.owner_id or not _positive(revision):
            raise GoogleStateError("google_owner_denied")
        def cancel(db):
            self._identity(identity)
            try:
                if not claim_command(db, MiniAppCommand(identity, request_id)):
                    return False
            except MiniAppError:
                raise GoogleStateError("google_owner_denied") from None
            result = db.execute("""UPDATE google_calendar_proposals SET status='cancelled'
                WHERE owner_id=? AND generation=? AND proposal_id=? AND revision=?
                AND status IN ('awaiting','confirmed') AND expires_at>?""",
                (owner, account.generation, proposal_id, revision, self.clock())).rowcount == 1
            self._identity(identity)
            return result
        return self._run(cancel, account=account, write=True)

    def revise_calendar(self, identity, account, proposal_id, revision, *, bot_id, message_id,
                        title, start, end, time_zone, location=None, interlocutor_key=None,
                        expires_at=None):
        owner = self._identity(identity)
        _token(proposal_id)
        if owner != account.owner_id or not _positive(revision):
            raise GoogleStateError("google_owner_denied")
        fields = _calendar_fields(title, start, end, time_zone, location, interlocutor_key)
        expiry = self._expiry(expires_at)
        def revise(db):
            if not self._command(db, identity, bot_id, message_id):
                return None
            row = self._row(db, account, proposal_id)
            if (row is None or row["revision"] != revision
                    or row["status"] not in ("awaiting", "confirmed") or row["expires_at"] <= self.clock()):
                return None
            fingerprint = _fingerprint(row["event_id"], *fields[:5])
            db.execute("""UPDATE google_calendar_proposals SET revision=revision+1,status='awaiting',
                title=?,start=?,end=?,time_zone=?,location=?,interlocutor_key=?,expires_at=?,
                payload_fingerprint=?,confirmation_after_message_id=?,confirmed_bot_id=NULL,
                confirmed_message_id=NULL,duration_proposed=0 WHERE proposal_id=?""", (*fields, expiry, fingerprint, message_id, proposal_id))
            return self._proposal(self._row(db, account, proposal_id))
        return self._run(revise, account=account, write=True)

    def cancel_calendar(self, identity, account, proposal_id, revision, *, bot_id, message_id):
        owner = self._identity(identity)
        _token(proposal_id)
        if owner != account.owner_id or not _positive(revision):
            raise GoogleStateError("google_owner_denied")
        def cancel(db):
            if not self._command(db, identity, bot_id, message_id):
                return False
            return db.execute("""UPDATE google_calendar_proposals SET status='cancelled'
                WHERE owner_id=? AND generation=? AND proposal_id=? AND revision=?
                AND status IN ('awaiting','confirmed')""",
                (account.owner_id, account.generation, proposal_id, revision)).rowcount == 1
        return self._run(cancel, account=account, write=True)

    def cancel_business_calendar(self, account, interlocutor_key):
        """Cancel local unstarted intent after a fresh trusted Business cancellation.

        This grants no Google write authority and does not delete Google events.
        The caller authenticates the exact dialogue and explicit cancellation.
        """
        _text(interlocutor_key, 256)
        return self._run(lambda db: db.execute("""UPDATE google_calendar_proposals
            SET status='cancelled',notice_state='blocked' WHERE owner_id=? AND generation=?
            AND interlocutor_key=? AND status IN ('awaiting','confirmed')""",
            (account.owner_id, account.generation, interlocutor_key)).rowcount,
            account=account, write=True)

    def claim_calendar_creation(self, account, proposal_id, revision):
        _token(proposal_id)
        if not _positive(revision):
            raise GoogleStateError("google_calendar_revision_invalid")
        def claim(db):
            row = self._row(db, account, proposal_id)
            if (row is None or row["revision"] != revision or row["status"] != "confirmed"
                    or row["expires_at"] <= self.clock()):
                return None
            fingerprint = _fingerprint(*(row[name] for name in
                ("event_id", "title", "start", "end", "time_zone", "location")), duration_proposed=bool(row['duration_proposed']))
            if fingerprint != row["payload_fingerprint"]:
                raise GoogleStateError("google_calendar_payload_changed")
            db.execute("UPDATE google_calendar_proposals SET status='creating' WHERE proposal_id=?", (proposal_id,))
            return self._proposal(self._row(db, account, proposal_id))
        return self._run(claim, account=account, write=True)

    def require_calendar_reconfirmation(self, account, proposal_id, revision):
        """A fresh conflict/unknown availability invalidates the prior approval."""
        _token(proposal_id)
        if not _positive(revision):
            raise GoogleStateError("google_calendar_revision_invalid")
        def invalidate(db):
            changed = db.execute("""UPDATE google_calendar_proposals SET status='awaiting',
                revision=revision+1,confirmation_after_message_id=COALESCE(confirmed_message_id,confirmation_after_message_id),
                confirmed_bot_id=NULL,confirmed_message_id=NULL WHERE owner_id=? AND generation=?
                AND proposal_id=? AND revision=? AND status='confirmed'""",
                (account.owner_id, account.generation, proposal_id, revision)).rowcount == 1
            return self._proposal(self._row(db, account, proposal_id)) if changed else None
        return self._run(invalidate, account=account, write=True)

    def finish_calendar_creation(self, account, proposal_id, *, event_id, outcome):
        _token(proposal_id)
        _token(event_id)
        if outcome not in ("created", "unknown"):
            raise GoogleStateError("google_calendar_outcome_invalid")
        def finish(db):
            row = self._row(db, account, proposal_id)
            if row is None or row["status"] != "creating" or row["event_id"] != event_id:
                return False
            # Expiry blocks starting the external write. It cannot undo a write
            # already started from a live claim and verified after the deadline.
            status = outcome
            db.execute("UPDATE google_calendar_proposals SET status=?,notice_state=? WHERE proposal_id=?",
                       (status, "pending" if status == "created" else "blocked", proposal_id))
            return True
        return self._run(finish, account=account, write=True)

    def calendar_creation_is_current(self, account, proposal):
        """Recheck the frozen claim immediately before issuing its Google write."""
        if not isinstance(proposal, CalendarProposal) or proposal.status != "creating":
            return False
        def check(db):
            current = self._proposal(self._row(db, account, proposal.proposal_id))
            return current == proposal and current.expires_at > self.clock()
        try:
            return self._run(check, account=account)
        except GoogleStateError:
            return False

    def claim_calendar_notice(self, account, proposal_id):
        _token(proposal_id)
        def claim(db):
            row = self._row(db, account, proposal_id)
            if row is None or row["status"] != "created" or row["notice_state"] != "pending":
                return None
            db.execute("UPDATE google_calendar_proposals SET notice_state='claimed' WHERE proposal_id=?", (proposal_id,))
            return self._proposal(self._row(db, account, proposal_id))
        return self._run(claim, account=account, write=True)

    def finish_calendar_notice(self, account, proposal_id, *, outcome):
        _token(proposal_id)
        if outcome not in ("sent", "unknown"):
            raise GoogleStateError("google_notice_outcome_invalid")
        return self._run(lambda db: db.execute("""UPDATE google_calendar_proposals SET notice_state=?
            WHERE owner_id=? AND generation=? AND proposal_id=? AND status='created' AND notice_state='claimed'""",
            (outcome, account.owner_id, account.generation, proposal_id)).rowcount == 1, account=account, write=True)
