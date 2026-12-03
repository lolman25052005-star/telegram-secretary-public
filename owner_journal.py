"""Bounded private copies of already requested summaries and notifications.

No network, replay or AI work. Critical notice admission fails closed; a failure
to store an auxiliary text copy does not suppress an already admitted delivery.
The original owner is bound inside every transaction; rows never move owners.
"""
from contextlib import closing
import hashlib
from html.parser import HTMLParser
from pathlib import Path
import secrets
import sqlite3
import time

import storage

MAX_ITEMS = 100
MAX_TEXT = 60000
RETENTION = 30 * 86400
KINDS = {'summary', 'important', 'edit', 'delete'}


class JournalDenied(Exception):
    pass


def _guard(db, owner, guard):
    row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
    if (type(owner) is not int or owner <= 0 or not row or row[0] != str(owner)
            or (guard is not None and (not callable(guard) or guard() is not True))):
        raise JournalDenied


def _preflight(guard):
    if not callable(guard) or guard() is not True:
        raise JournalDenied


def _begin_write(db, owner, guard):
    # Runtime guards may consult stores whose snapshot opens a write transaction.
    # Evaluate them BEFORE taking this database's writer lock. Owner identity is
    # still checked under the lock on both sides of the synchronous mutation;
    # there is no await before commit, and every network send checks its guard
    # again. Calling external guards while holding BEGIN IMMEDIATE self-deadlocks.
    _guard(db,owner,guard)
    db.execute('BEGIN IMMEDIATE')
    _guard(db,owner,None)


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS owner_journal (
        owner_id INTEGER NOT NULL, entry_id TEXT NOT NULL, kind TEXT NOT NULL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        status TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', truncated INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(owner_id, entry_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS owner_notification_attempts (
        owner_id INTEGER NOT NULL, event_sha TEXT NOT NULL, entry_id TEXT NOT NULL,
        created_at REAL NOT NULL, status TEXT NOT NULL,
        PRIMARY KEY(owner_id,event_sha))''')


def begin_notice(owner, event_identity, *, guard):
    """Atomic source-event dedup, independent of the bounded journal text list.

    A tombstone has only an owner and irreversible identity hash. Pruning journal
    text must not permit another send for an already attempted Telegram event.
    """
    if (not isinstance(event_identity,str) or not 1<=len(event_identity)<=1024
            or '\x00' in event_identity):
        raise ValueError('invalid_notification_identity')
    _preflight(guard)
    digest=hashlib.sha256(event_identity.encode('utf-8')).hexdigest()
    now,key=time.time(),secrets.token_urlsafe(24)
    with closing(sqlite3.connect(storage.DB_PATH,timeout=2)) as db,db:
        _begin_write(db,owner,guard); _schema(db)
        if db.execute('SELECT 1 FROM owner_notification_attempts WHERE owner_id=? AND event_sha=?',
                      (owner,digest)).fetchone():
            return None
        db.execute('INSERT INTO owner_notification_attempts VALUES(?,?,?,?,?)',
                   (owner,digest,key,now,'preparing'))
        db.execute('INSERT INTO owner_journal VALUES(?,?,?,?,?,?,?,?)',
                   (owner,key,'important',now,now,'preparing','',0))
        _prune(db,owner,now); _guard(db,owner,None)
    return key


def _prune(db, owner, now):
    db.execute('DELETE FROM owner_journal WHERE created_at < ?', (now - RETENTION,))
    db.execute('''DELETE FROM owner_journal WHERE owner_id=? AND entry_id NOT IN
        (SELECT entry_id FROM owner_journal WHERE owner_id=?
         ORDER BY created_at DESC, entry_id DESC LIMIT ?)''', (owner, owner, MAX_ITEMS))


def admit_delivery(owner, entry, peer_identity, *, guard):
    """Bound per-peer notifications, while keeping every request privately.

    Reserve before network I/O: ambiguous delivery consumes the same slot and
    can never trigger a retry. Identity hashes contain no message text.
    """
    if not isinstance(peer_identity, str) or not 1 <= len(peer_identity) <= 300:
        raise ValueError('invalid_notification_peer')
    _preflight(guard)
    digest = hashlib.sha256(peer_identity.encode()).hexdigest()
    now = time.time()
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        _begin_write(db, owner, guard)
        db.execute('''CREATE TABLE IF NOT EXISTS owner_notice_delivery_slots (
            owner_id INTEGER NOT NULL, peer_sha TEXT NOT NULL, entry_id TEXT NOT NULL,
            created_at REAL NOT NULL, PRIMARY KEY(owner_id,entry_id))''')
        db.execute('DELETE FROM owner_notice_delivery_slots WHERE created_at<=?', (now-3600,))
        if not db.execute("SELECT 1 FROM owner_journal WHERE owner_id=? AND entry_id=? AND status='ready'",
                          (owner,entry)).fetchone():
            return False
        rows = db.execute('SELECT created_at FROM owner_notice_delivery_slots WHERE owner_id=? AND peer_sha=?',
                          (owner,digest)).fetchall()
        if len(rows) >= 10 or sum(row[0] > now-60 for row in rows) >= 3:
            return False
        db.execute('INSERT INTO owner_notice_delivery_slots VALUES(?,?,?,?)', (owner,digest,entry,now))
        _guard(db,owner,None)
    return True


def begin(owner, kind, *, guard):
    if kind not in KINDS:
        raise ValueError('Unsupported journal entry')
    _preflight(guard)
    now, key = time.time(), secrets.token_urlsafe(24)
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        _begin_write(db,owner,guard)
        _schema(db)
        db.execute('INSERT INTO owner_journal VALUES(?,?,?,?,?,?,?,?)',
                   (owner, key, kind, now, now, 'preparing', '', 0))
        _prune(db, owner, now)
        _guard(db, owner, None)
    return key


class _Text(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.length, self.truncated = [], 0, False

    def handle_data(self, data):
        remaining = MAX_TEXT - self.length
        if len(data) > remaining:
            self.truncated = True
        value = data[:remaining]
        self.parts.append(value)
        self.length += len(value)


def plain_parts(parts):
    parser = _Text()
    for number, part in enumerate(parts):
        if not isinstance(part, str):
            raise ValueError('Expected notification text')
        if number:
            parser.handle_data('\n\n')
        parser.feed(part)
    parser.close()
    return ''.join(parser.parts), parser.truncated


def ready(owner, key, parts, *, guard):
    _preflight(guard)
    text, truncated = plain_parts(parts)
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        _begin_write(db,owner,guard)
        db.execute("""UPDATE owner_journal SET text=?, truncated=?, status='ready', updated_at=?
            WHERE owner_id=? AND entry_id=? AND status='preparing'""",
                   (text, int(truncated), time.time(), owner, key))
        db.execute("UPDATE owner_notification_attempts SET status='ready' WHERE owner_id=? AND entry_id=? AND status='preparing'",
                   (owner,key))
        _guard(db, owner, None)


def finish(owner, key, status, *, guard):
    if status not in {'delivered', 'uncertain', 'unavailable', 'error'}:
        raise ValueError('Unsupported journal status')
    _preflight(guard)
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        _begin_write(db,owner,guard)
        # Completion is terminal. An uncertain send never becomes a new attempt.
        db.execute('''UPDATE owner_journal SET status=?, updated_at=?
            WHERE owner_id=? AND entry_id=? AND status IN ('preparing','ready')''',
                   (status, time.time(), owner, key))
        db.execute("UPDATE owner_notification_attempts SET status=? WHERE owner_id=? AND entry_id=? AND status IN ('preparing','ready')",
                   (status,owner,key))
        _guard(db, owner, None)


def recover(owner, *, guard):
    """Only at process startup, before a new job may begin; never resend."""
    _preflight(guard)
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        _begin_write(db,owner,guard)
        _schema(db)
        db.execute("""UPDATE owner_journal SET status='uncertain', updated_at=?
            WHERE owner_id=? AND status IN ('preparing','ready')""", (time.time(), owner))
        db.execute("UPDATE owner_notification_attempts SET status='uncertain' WHERE owner_id=? AND status IN ('preparing','ready')",(owner,))
        _prune(db, owner, time.time())
        _guard(db, owner, None)


def read(owner, *, guard, summaries=False, entry_id=None):
    """Read only; a refresh creates no tables, ledger rows or provider calls."""
    _preflight(guard)
    uri = Path(storage.DB_PATH).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        _guard(db, owner, guard)
        db.execute('BEGIN')
        _guard(db, owner, None)
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owner_journal'").fetchone()
        if not exists:
            return []
        params = [owner, time.time() - RETENTION]
        where = 'owner_id=? AND created_at>=?'
        if summaries:
            where += " AND kind='summary'"
        else:
            where += " AND kind!='summary'"
        if entry_id is not None:
            where += ' AND entry_id=?'
            params.append(entry_id)
        content = 'substr(text,1,300) AS preview' if entry_id is None else 'text'
        rows = db.execute('SELECT entry_id,kind,created_at,updated_at,status,' + content + ',truncated '
                          'FROM owner_journal WHERE ' + where +
                          ' ORDER BY created_at DESC,entry_id DESC LIMIT 100', params).fetchall()
        _guard(db, owner, None)
        return [dict(row) for row in rows]


def best_effort(function, *args, **kwargs):
    try:
        return function(*args, **kwargs)
    except Exception:
        # No exception details: they may include private text or DB paths.
        print('Private journal update unavailable; chat delivery remains independent.')
        return None
