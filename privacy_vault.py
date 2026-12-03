"""Explicit owner-approved disclosure; never infer trust from messages or names.

The vault shares the bot's existing protected SQLite database. It is an access
control boundary, not encryption-at-rest. Callers must authenticate the owner at
the UI boundary and revalidate a lease immediately before external delivery.
"""
from contextlib import closing
from dataclasses import dataclass, field
import re
import sqlite3
import uuid

import storage
from dialog_memory import DialogKey

LEVELS = frozenset(('public', 'trusted', 'selected'))
TRUSTED_GROUPS = frozenset(('none', 'friend', 'classmate', 'my_students',
                            'other_students', 'personal', 'selected'))
MAX_FACT_CHARS = 800
MAX_STYLE_CHARS = 1000
MAX_DISCLOSURE_CHARS = 2400
MAX_FACTS = 40


class PrivacyError(ValueError):
    """Fixed, content-free error code safe for logs and UI classification."""


@dataclass(frozen=True)
class PermittedFact:
    fact_id: str
    label: str = field(repr=False)
    text: str = field(repr=False)


@dataclass(frozen=True)
class PrivacyLease:
    key: DialogKey
    global_revision: int
    recipient_revision: int
    stealth: bool = False
    trusted_group: str = 'none'
    managed: bool = False
    history_after_sequence: int = 0
    custom_style: str = field(default='', repr=False)
    facts: tuple[PermittedFact, ...] = field(default=(), repr=False)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _scope(owner_id, connection_id):
    if (not _positive(owner_id) or not isinstance(connection_id, str)
            or not 0 < len(connection_id) <= 256
            or any(not 33 <= ord(char) <= 126 for char in connection_id)):
        raise PrivacyError('privacy_invalid_scope')
    return owner_id, connection_id


def _key(key):
    if not isinstance(key, DialogKey) or not _positive(key.chat_id):
        raise PrivacyError('privacy_invalid_recipient')
    return (*_scope(key.owner_id, key.connection_id), key.chat_id)


def _text(value, limit, *, empty=False):
    if (not isinstance(value, str) or len(value) > limit or '\x00' in value
            or (not empty and not value.strip())):
        raise PrivacyError('privacy_invalid_text')
    try:
        value.encode('utf-8')
    except UnicodeError:
        raise PrivacyError('privacy_invalid_text') from None
    return value


def _fact_id(value):
    if not isinstance(value, str) or re.fullmatch(r'[a-f0-9]{32}', value) is None:
        raise PrivacyError('privacy_invalid_fact')
    return value


class PrivacyVault:
    """No I/O on import/construction; no network, usernames, or inferred grants."""

    @staticmethod
    def _authorize(db, owner_id):
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if not _positive(owner_id) or row is None or row[0] != str(owner_id):
            raise PrivacyError('privacy_owner_denied')

    @staticmethod
    def _schema(db):
        db.execute('''CREATE TABLE IF NOT EXISTS privacy_policy (
            owner_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0)''')
        db.execute('''CREATE TABLE IF NOT EXISTS privacy_recipients (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0, stealth INTEGER NOT NULL DEFAULT 0,
            trusted_group TEXT NOT NULL DEFAULT 'none', custom_style TEXT NOT NULL DEFAULT '',
            history_after_sequence INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(owner_id,connection_id,chat_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS privacy_facts (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, fact_id TEXT NOT NULL,
            label TEXT NOT NULL, text TEXT NOT NULL, level TEXT NOT NULL,
            PRIMARY KEY(owner_id,connection_id,fact_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS privacy_grants (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, fact_id TEXT NOT NULL,
            chat_id INTEGER NOT NULL, PRIMARY KEY(owner_id,connection_id,fact_id,chat_id))''')

    def initialize(self, owner_id):
        """Prepare optional tables at trusted startup, never as a screen read."""
        return self._run(owner_id,lambda db:self._revision(db,owner_id))

    def _run(self, owner_id, action):
        # BEGIN IMMEDIATE gives every read/write a consistent policy revision;
        # exceptions never include stored text, SQL parameters or DB paths.
        try:
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN IMMEDIATE')
                try:
                    self._authorize(db, owner_id)
                    self._schema(db)
                    result = action(db)
                    self._authorize(db, owner_id)
                    db.commit()
                    return result
                except BaseException:
                    db.rollback()
                    raise
        except PrivacyError:
            raise
        except Exception:
            raise PrivacyError('privacy_unavailable') from None

    @staticmethod
    def _revision(db, owner_id):
        row = db.execute('SELECT revision FROM privacy_policy WHERE owner_id=?', (owner_id,)).fetchone()
        return row[0] if row else 0

    @classmethod
    def _expect(cls, db, owner_id, expected_revision):
        if type(expected_revision) is not int or expected_revision < 0:
            raise PrivacyError('privacy_invalid_revision')
        if cls._revision(db, owner_id) != expected_revision:
            raise PrivacyError('privacy_stale_view')

    @staticmethod
    def _known(db, key, *, allow_selected=False):
        row = db.execute('''SELECT last_sequence FROM dialog_memory
            WHERE owner_id=? AND connection_id=? AND chat_id=?''', _key(key)).fetchone()
        if row is None:
            # Only authenticated owner writes may preconfigure a person whom
            # the owner explicitly selected with Telegram's human-user picker.
            # Reads/delivery stay live-dialogue-only; no synthetic memory row.
            if allow_selected:
                from contact_directory import ContactDirectory
                if ContactDirectory.selected_in_connection(db,key.owner_id,key.connection_id,key.chat_id):
                    return 0
            raise PrivacyError('privacy_unknown_recipient')
        return row['last_sequence']

    @staticmethod
    def _bump(db, owner_id):
        db.execute('''INSERT INTO privacy_policy(owner_id,revision) VALUES(?,1)
            ON CONFLICT(owner_id) DO UPDATE SET revision=revision+1''', (owner_id,))

    @staticmethod
    def _fence(db, owner_id, connection_id):
        # Old model replies can contain formerly granted facts. Stop using all
        # prior records after *any* access/fact mutation, not just their summary.
        # Facts are never backfilled from another chat's archive.
        db.execute('''INSERT INTO privacy_recipients
            (owner_id,connection_id,chat_id,history_after_sequence)
            SELECT owner_id,connection_id,chat_id,last_sequence FROM dialog_memory
            WHERE owner_id=? AND connection_id=?
            ON CONFLICT(owner_id,connection_id,chat_id) DO UPDATE
            SET history_after_sequence=MAX(history_after_sequence,excluded.history_after_sequence),
                revision=revision+1''', (owner_id, connection_id))
        # A prepared reply may contain formerly granted facts. Its text must
        # become unsendable in THIS transaction, including across a restart
        # before any optional UI/runtime invalidation callback executes.
        from dialog_memory import DialogStore
        DialogStore._control_fence(db, owner_id, connection_id=connection_id)

    def set_recipient(self, key, *, expected_revision, stealth=False,
                      trusted_group='none', custom_style='', allowed_fact_ids=None):
        """Owner UI only. A group label NEVER grants access to any private fact."""
        values = _key(key)
        if (type(stealth) is not bool or not isinstance(trusted_group, str)
                or trusted_group not in TRUSTED_GROUPS):
            raise PrivacyError('privacy_invalid_recipient')
        _text(custom_style, MAX_STYLE_CHARS, empty=True)
        if allowed_fact_ids is not None:
            if not isinstance(allowed_fact_ids, (list, tuple)) or len(allowed_fact_ids) > MAX_FACTS:
                raise PrivacyError('privacy_invalid_grant')
            allowed_fact_ids = tuple(set(_fact_id(value) for value in allowed_fact_ids))
        def change(db):
            self._expect(db, key.owner_id, expected_revision)
            sequence = self._known(db, key, allow_selected=True)
            if allowed_fact_ids is not None:
                # IDs resolve only inside this owner and Business connection.
                # Category labels never imply any grant; [] explicitly revokes.
                eligible = {row[0] for row in db.execute('''SELECT fact_id FROM privacy_facts
                    WHERE owner_id=? AND connection_id=? AND level IN ('trusted','selected')''',
                    (key.owner_id, key.connection_id))}
                if not set(allowed_fact_ids) <= eligible:
                    raise PrivacyError('privacy_invalid_grant')
                db.execute('DELETE FROM privacy_grants WHERE owner_id=? AND connection_id=? AND chat_id=?', values)
                db.executemany('INSERT INTO privacy_grants(owner_id,connection_id,fact_id,chat_id) VALUES(?,?,?,?)',
                    ((key.owner_id, key.connection_id, fact_id, key.chat_id) for fact_id in allowed_fact_ids))
            db.execute('''INSERT OR IGNORE INTO privacy_recipients
                (owner_id,connection_id,chat_id,history_after_sequence) VALUES(?,?,?,?)''',(*values,sequence))
            self._fence(db, key.owner_id, key.connection_id)
            db.execute('''UPDATE privacy_recipients SET stealth=?,trusted_group=?,custom_style=?,
                revision=revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=?''',
                       (int(stealth), trusted_group, custom_style, *values))
            self._bump(db, key.owner_id)
            return self._revision(db, key.owner_id)
        return self._run(key.owner_id, change)

    def put_fact(self, owner_id, connection_id, *, label, text, level,
                 expected_revision, allowed_chat_ids=(), fact_id=None):
        """Return (fact_id, new_revision); both private levels require exact IDs."""
        _scope(owner_id, connection_id)
        _text(label, 80)
        _text(text, MAX_FACT_CHARS)
        if not isinstance(level, str) or level not in LEVELS or not isinstance(allowed_chat_ids, (list, tuple)):
            raise PrivacyError('privacy_invalid_grant')
        if len(allowed_chat_ids) > 100 or any(not _positive(value) for value in allowed_chat_ids):
            raise PrivacyError('privacy_invalid_grant')
        ids = tuple(sorted(set(allowed_chat_ids)))
        if level == 'public' and ids:
            raise PrivacyError('privacy_invalid_grant')
        # Empty private grants are allowed and disclose to nobody.
        creating = fact_id is None
        identifier = uuid.uuid4().hex if creating else _fact_id(fact_id)
        def change(db):
            self._expect(db, owner_id, expected_revision)
            for chat_id in ids:
                self._known(db, DialogKey(owner_id, connection_id, chat_id), allow_selected=True)
            found = db.execute('SELECT 1 FROM privacy_facts WHERE owner_id=? AND connection_id=? AND fact_id=?',
                               (owner_id, connection_id, identifier)).fetchone()
            if not creating and found is None:
                raise PrivacyError('privacy_unknown_fact')
            count = db.execute('SELECT COUNT(*) FROM privacy_facts WHERE owner_id=? AND connection_id=?',
                               (owner_id, connection_id)).fetchone()[0]
            if creating and count >= MAX_FACTS:
                raise PrivacyError('privacy_fact_limit')
            db.execute('''INSERT INTO privacy_facts(owner_id,connection_id,fact_id,label,text,level)
                VALUES(?,?,?,?,?,?) ON CONFLICT(owner_id,connection_id,fact_id)
                DO UPDATE SET label=excluded.label,text=excluded.text,level=excluded.level''',
                       (owner_id, connection_id, identifier, label, text, level))
            db.execute('DELETE FROM privacy_grants WHERE owner_id=? AND connection_id=? AND fact_id=?',
                       (owner_id, connection_id, identifier))
            db.executemany('INSERT INTO privacy_grants(owner_id,connection_id,fact_id,chat_id) VALUES(?,?,?,?)',
                           ((owner_id, connection_id, identifier, value) for value in ids))
            self._fence(db, owner_id, connection_id)
            self._bump(db, owner_id)
            return identifier, self._revision(db, owner_id)
        return self._run(owner_id, change)

    def delete_fact(self, owner_id, connection_id, fact_id, *, expected_revision):
        _scope(owner_id, connection_id)
        _fact_id(fact_id)
        def change(db):
            self._expect(db, owner_id, expected_revision)
            changed = db.execute('DELETE FROM privacy_facts WHERE owner_id=? AND connection_id=? AND fact_id=?',
                                (owner_id, connection_id, fact_id)).rowcount
            if changed != 1:
                raise PrivacyError('privacy_unknown_fact')
            db.execute('DELETE FROM privacy_grants WHERE owner_id=? AND connection_id=? AND fact_id=?',
                       (owner_id, connection_id, fact_id))
            self._fence(db, owner_id, connection_id)
            self._bump(db, owner_id)
            return self._revision(db, owner_id)
        return self._run(owner_id, change)

    def snapshot(self, key):
        values = _key(key)
        def read(db):
            self._known(db, key)
            revision = self._revision(db, key.owner_id)
            row = db.execute('SELECT * FROM privacy_recipients WHERE owner_id=? AND connection_id=? AND chat_id=?',
                             values).fetchone()
            stealth = bool(row['stealth']) if row else False
            group = row['trusted_group'] if row else 'none'
            if (row and row['stealth'] not in (0, 1)) or group not in TRUSTED_GROUPS:
                raise PrivacyError('privacy_invalid_policy')
            style = _text(row['custom_style'], MAX_STYLE_CHARS, empty=True) if row else ''
            # Excluded texts never even leave the SELECT. No denied labels or
            # list of restricted facts is exposed to a model to "keep secret".
            rows = db.execute('''SELECT f.fact_id,f.label,f.text FROM privacy_facts f
                WHERE f.owner_id=? AND f.connection_id=? AND
                (f.level='public' OR (?=1 AND f.level IN ('trusted','selected') AND EXISTS(
                    SELECT 1 FROM privacy_grants g WHERE g.owner_id=f.owner_id
                    AND g.connection_id=f.connection_id AND g.fact_id=f.fact_id AND g.chat_id=?)))
                ORDER BY f.fact_id''', (key.owner_id, key.connection_id, int(stealth), key.chat_id)).fetchall()
            facts = tuple(PermittedFact(_fact_id(f['fact_id']), _text(f['label'], 80),
                                       _text(f['text'], MAX_FACT_CHARS)) for f in rows)
            if sum(len(f.label) + len(f.text) for f in facts) > MAX_DISCLOSURE_CHARS:
                raise PrivacyError('privacy_disclosure_too_large')
            return PrivacyLease(key, revision, row['revision'] if row else 0, stealth, group,
                                revision > 0, row['history_after_sequence'] if row else 0,
                                style if stealth else '', facts)
        with closing(sqlite3.connect(storage.DB_PATH,timeout=2)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN');self._authorize(db,key.owner_id)
            self._known(db,key)
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_policy'").fetchone():
                return PrivacyLease(key,0,0)
            return read(db)

    def is_current(self, lease):
        if not isinstance(lease, PrivacyLease):
            return False
        try:
            # Full equality also rejects forged/mutated facts or styles in a
            # caller-created lease even when it carries a current revision.
            return self.snapshot(lease.key) == lease
        except PrivacyError:
            return False

    def overview(self, owner_id, connection_id):
        """Owner-only JSON DTO. Contains fact text: never log or send to a peer."""
        _scope(owner_id, connection_id)
        def read(db):
            facts = []
            for row in db.execute('SELECT fact_id,label,text,level FROM privacy_facts WHERE owner_id=? AND connection_id=? ORDER BY fact_id',
                                  (owner_id, connection_id)):
                item = dict(row)
                item['allowed_chat_ids'] = [r[0] for r in db.execute(
                    'SELECT chat_id FROM privacy_grants WHERE owner_id=? AND connection_id=? AND fact_id=? ORDER BY chat_id',
                    (owner_id, connection_id, row['fact_id']))]
                facts.append(item)
            recipients = [dict(r) for r in db.execute('''SELECT chat_id,stealth,trusted_group,custom_style
                FROM privacy_recipients WHERE owner_id=? AND connection_id=? ORDER BY chat_id''',
                                                    (owner_id, connection_id))]
            return {'revision': self._revision(db, owner_id), 'facts': facts, 'recipients': recipients}
        with closing(sqlite3.connect(storage.DB_PATH,timeout=2)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON');db.execute('BEGIN');self._authorize(db,owner_id)
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_policy'").fetchone():
                return {'revision':0,'facts':[],'recipients':[]}
            return read(db)
