"""Bounded, owner-scoped Business memory. Import/construction perform no I/O."""
from contextlib import closing
from dataclasses import dataclass, field
import json
import math
import re
import sqlite3
import time

import storage
from contact_directory import ContactDirectory, _display_name
from dialog_request import RECENT_MESSAGE_LIMIT


MAX_RECENT = 100
MAX_INITIAL = 200
MAX_HISTORY_CHARS = 12000
MAX_SUMMARY_CHARS = 2500
MAX_CONTEXT_CHARS = 800
_USERNAME_UNSET = object()
MODES = frozenset(("auto", "luna", "sol"))
GROK_STYLES = frozenset(("mock", "aggressive", "aggressive_mock"))
STYLES = frozenset(("normal", *GROK_STYLES))
GROK_DURATION_SECONDS = 1200.0
MIN_OWNER_PAUSE_SECONDS = 900.0


class DialogMemoryError(ValueError):
    """Only fixed reason codes; callers must not expose DB exceptions."""


@dataclass(frozen=True)
class DialogKey:
    owner_id: int
    connection_id: str = field(repr=False)
    chat_id: int


@dataclass(frozen=True)
class OwnerCommand:
    # The ordinary-private-owner handler constructs this from the real update.
    bot_id: int
    owner_id: int
    chat_id: int
    message_id: int


@dataclass(frozen=True)
class DialogListView:
    revision: int
    through: int
    hidden_through: int
    can_undo: bool
    visible_count: int


@dataclass(frozen=True)
class MemoryEntry:
    sequence: int
    message_id: int
    role: str
    text: str = field(repr=False)
    voice: bool = False


@dataclass(frozen=True)
class GlobalOptions:
    owner_id: int
    revision: int = 0
    mode: str = "auto"
    style: str = "normal"
    delay_seconds: float = 6.0
    owner_pause_seconds: float = MIN_OWNER_PAUSE_SECONDS
    general_context: str = field(default="", repr=False)


@dataclass(frozen=True)
class DialogSnapshot:
    key: DialogKey
    revision: int
    global_revision: int
    summary: str = field(repr=False)
    covered_through: int
    coverage_end: int
    recent: tuple[MemoryEntry, ...] = field(repr=False)
    initial: tuple[MemoryEntry, ...] = field(repr=False)
    mode: str
    excluded: bool
    label: str = field(repr=False)
    global_mode: str
    style: str
    delay_seconds: float
    owner_pause_seconds: float
    grok_expires_at: float = 0.0
    retained: tuple[MemoryEntry, ...] = field(default=(), repr=False)
    control_revision: int = 0
    dialog_context: str = field(default="", repr=False)
    general_context: str = field(default="", repr=False)
    username: str | None = field(default=None, repr=False)
    confirmed_name: str = field(default="", repr=False)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _key(key):
    if (not isinstance(key, DialogKey) or not _positive(key.owner_id)
            or not _positive(key.chat_id) or not isinstance(key.connection_id, str)
            or not 0 < len(key.connection_id) <= 256
            or any(not 33 <= ord(char) <= 126 for char in key.connection_id)):
        raise DialogMemoryError("invalid_dialog_key")
    return key.owner_id, key.connection_id, key.chat_id


def _text(value, maximum, *, empty=False):
    if (not isinstance(value, str) or len(value) > maximum or "\x00" in value
            or (not empty and not value.strip())):
        raise DialogMemoryError("invalid_memory_text")
    try:
        value.encode("utf-8")
    except UnicodeError:
        raise DialogMemoryError("invalid_memory_text") from None
    return value


def _bounded(entries):
    """Select complete newest entries; do not present truncated text as complete."""
    result, used = [], 0
    for entry in reversed(entries):
        if used + len(entry.text) > MAX_HISTORY_CHARS:
            break
        result.append(entry)
        used += len(entry.text)
    return tuple(reversed(result))


def normalize_username(value):
    """A current Telegram username only, never a URL or a numeric chat lookup."""
    if not isinstance(value, str):
        raise DialogMemoryError("invalid_dialog_username")
    name = value[1:] if value.startswith("@") else value
    if re.fullmatch(r"[A-Za-z0-9_]{1,32}", name) is None:
        raise DialogMemoryError("invalid_dialog_username")
    return name.lower()


def observed_username(value):
    """Optional sender metadata must not prevent archiving the actual message."""
    try:
        return normalize_username(value)
    except DialogMemoryError:
        return None


class DialogStore:
    """Local state only; ensure/remember require the caller's fresh human gate.

    A single DB belongs to one bot/environment. Owner IDs are rechecked against
    that same storage module before access, in the transaction and on return.
    No method fetches Telegram data or creates a provider request.
    """
    def __init__(self, clock=None):
        self._ready_path = None
        self.clock = time.time if clock is None else clock
        if not callable(self.clock):
            raise DialogMemoryError("invalid_dialog_clock")

    def _now(self):
        try:
            value = self.clock()
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError
            return float(value)
        except Exception:
            raise DialogMemoryError("invalid_dialog_clock") from None

    def _effective_style(self, row):
        """Expiry is checked on every snapshot/CAS; reads never extend the lease."""
        style, expires = row["style"], row["grok_expires_at"]
        if (style not in GROK_STYLES or type(expires) not in (int, float)
                or not math.isfinite(expires) or expires <= 0):
            return "normal", 0.0
        now = self._now()
        # A timestamp farther than a full lease ahead is corrupt or the wall
        # clock moved backwards. It must not authorize an extended active mode.
        active = expires - GROK_DURATION_SECONDS <= now < expires
        return (style if active else "normal"), float(expires)

    @staticmethod
    def _authorize(owner_id, db=None):
        if not _positive(owner_id):
            raise DialogMemoryError("dialog_owner_denied")
        try:
            if db is None:
                value = storage.get_setting("owner_user_id")
            else:
                row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                value = row[0] if row else None
            if not isinstance(value, str) or value != str(owner_id):
                raise DialogMemoryError("dialog_owner_denied")
        except DialogMemoryError:
            raise
        except Exception:
            raise DialogMemoryError("dialog_memory_unavailable") from None

    @staticmethod
    def _schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_options (
            owner_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
            mode TEXT NOT NULL DEFAULT 'auto', style TEXT NOT NULL DEFAULT 'normal',
            delay_seconds REAL NOT NULL DEFAULT 6.0,
            owner_pause_seconds REAL NOT NULL DEFAULT 900,
            general_context TEXT NOT NULL DEFAULT ''
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_memory (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0, last_sequence INTEGER NOT NULL DEFAULT 0,
            covered_through INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '',
            initial TEXT NOT NULL DEFAULT '[]', label TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'auto', style TEXT NOT NULL DEFAULT 'normal',
            excluded INTEGER NOT NULL DEFAULT 0, grok_expires_at REAL NOT NULL DEFAULT 0,
            control_revision INTEGER NOT NULL DEFAULT 0,
            dialog_context TEXT NOT NULL DEFAULT '', username TEXT,
            PRIMARY KEY(owner_id, connection_id, chat_id)
        )""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(dialog_memory)")}
        if "grok_expires_at" not in columns:
            db.execute("ALTER TABLE dialog_memory ADD COLUMN grok_expires_at REAL NOT NULL DEFAULT 0")
            # Legacy harsh was unbounded. An upgrade is not permission to start
            # a new timed mode; only a new, authenticated command may do that.
            db.execute("""UPDATE dialog_memory SET style='normal',grok_expires_at=0,
                revision=revision+1 WHERE style='harsh'""")
        if "control_revision" not in columns:
            db.execute("ALTER TABLE dialog_memory ADD COLUMN control_revision INTEGER NOT NULL DEFAULT 0")
            # Preserve a monotonic starting point for previously stored controls.
            db.execute("UPDATE dialog_memory SET control_revision=revision")
        if "dialog_context" not in columns:
            db.execute("ALTER TABLE dialog_memory ADD COLUMN dialog_context TEXT NOT NULL DEFAULT ''")
        if "username" not in columns:
            db.execute("ALTER TABLE dialog_memory ADD COLUMN username TEXT")
        option_columns = {row[1] for row in db.execute("PRAGMA table_info(dialog_options)")}
        if "general_context" not in option_columns:
            db.execute("ALTER TABLE dialog_options ADD COLUMN general_context TEXT NOT NULL DEFAULT ''")
        db.execute("""CREATE INDEX IF NOT EXISTS dialog_username_lookup
            ON dialog_memory(owner_id,username,chat_id)""")
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_entries (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            sequence INTEGER NOT NULL, message_id INTEGER NOT NULL, role TEXT NOT NULL,
            text TEXT NOT NULL, voice INTEGER NOT NULL,
            PRIMARY KEY(owner_id, connection_id, chat_id, message_id, role),
            UNIQUE(owner_id, connection_id, chat_id, sequence)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_commands (
            owner_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL, PRIMARY KEY(owner_id,bot_id,chat_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS memory_archive_fences (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            live_rowid INTEGER NOT NULL, ledger_rowid INTEGER NOT NULL,
            PRIMARY KEY(owner_id,connection_id,chat_id)
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_list_view (
            owner_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
            activity INTEGER NOT NULL DEFAULT 0, hidden_through INTEGER NOT NULL DEFAULT -1,
            previous_through INTEGER
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS dialog_list_activity (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            activity INTEGER NOT NULL, PRIMARY KEY(owner_id,connection_id,chat_id)
        )""")
        db.execute("""CREATE INDEX IF NOT EXISTS dialog_archive_lookup
            ON messages(business_connection_id,chat_id,message_id)""")

    def initialize(self, owner_id):
        self._authorize(owner_id)
        path = str(storage.DB_PATH)
        if self._ready_path == path:
            return
        try:
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._authorize(owner_id, db)
                self._schema(db)
                self._authorize(owner_id, db)
            self._authorize(owner_id)
            self._ready_path = path
        except DialogMemoryError:
            raise
        except Exception:
            raise DialogMemoryError("dialog_memory_unavailable") from None

    def _run(self, owner_id, operation, *, write=False):
        self.initialize(owner_id)
        try:
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    self._authorize(owner_id, db)
                    result = operation(db)
                    self._authorize(owner_id, db)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            self._authorize(owner_id)
            return result
        except DialogMemoryError:
            raise
        except Exception:
            raise DialogMemoryError("dialog_memory_unavailable") from None

    @staticmethod
    def _options(db, owner_id):
        row = db.execute("SELECT * FROM dialog_options WHERE owner_id=?", (owner_id,)).fetchone()
        if row is not None:
            pause = row["owner_pause_seconds"]
            if (type(pause) not in (int, float) or not math.isfinite(pause)
                    or pause < 0 or pause > 3600):
                raise DialogMemoryError("invalid_dialog_options")
        return GlobalOptions(owner_id) if row is None else GlobalOptions(
            owner_id, row["revision"], row["mode"], "normal",
            row["delay_seconds"], max(MIN_OWNER_PAUSE_SECONDS, float(pause)),
            _text(row["general_context"], MAX_CONTEXT_CHARS, empty=True))

    def get_options(self, owner_id):
        return self._run(owner_id, lambda db: self._options(db, owner_id))

    @staticmethod
    def _bootstrap(db, key):
        # Only the already archived counterpart of this freshly verified human
        # dialog. No owner reference context, foreign senders or Telegram backfill.
        rows = db.execute("""SELECT m.message_id,
            substr(CASE WHEN v.transcript IS NOT NULL
                THEN CASE WHEN COALESCE(m.current_text,'')=''
                    THEN v.transcript ELSE m.current_text || char(10) || char(10) || v.transcript END
                ELSE COALESCE(m.current_text,'') END,1,12001) AS text,
            CASE WHEN v.transcript IS NOT NULL THEN 1 ELSE 0 END AS voice
            FROM messages m LEFT JOIN voice_transcripts v
              ON v.business_connection_id=m.business_connection_id
             AND v.chat_id=m.chat_id AND v.message_id=m.message_id
            WHERE m.business_connection_id=? AND m.chat_id=? AND m.sender_id=?
              AND m.deleted=0 ORDER BY m.message_id DESC LIMIT 200""",
                          (key.connection_id, key.chat_id, key.chat_id)).fetchall()
        entries = []
        for row in reversed(rows):
            try:
                text = _text(row["text"], MAX_HISTORY_CHARS)
            except DialogMemoryError:
                continue
            if _positive(row["message_id"]):
                entries.append(MemoryEntry(0, row["message_id"], "human", text, bool(row["voice"])))
        return _bounded(entries)

    def ensure_dialog(self, key, label="", username=_USERNAME_UNSET):
        """Register only AFTER a fresh event verifies this exact human dialog.

        Omitted username preserves legacy callers; explicit None clears a name
        absent from that verified human event. Never resolve names via Telegram.
        """
        values = _key(key)
        label = _display_name(label, fallback="")[:100]
        if username is not _USERNAME_UNSET:
            username = observed_username(username)
        def ensure(db):
            # This entry point is called only for a freshly verified human
            # message. View activity never changes memory/control revisions.
            self._touch_list(db, key)
            if username is not _USERNAME_UNSET:
                if username is not None:
                    # Fresh account identity also invalidates an alias that has
                    # moved to another account. No stored chat key is rewritten.
                    db.execute("""UPDATE dialog_memory SET username=NULL
                        WHERE owner_id=? AND username=? AND chat_id<>?""",
                               (key.owner_id, username, key.chat_id))
                db.execute("""UPDATE dialog_memory SET username=?
                    WHERE owner_id=? AND chat_id=?""", (username, key.owner_id, key.chat_id))
            if db.execute("SELECT 1 FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?",
                          values).fetchone() is not None:
                if label:
                    db.execute("""UPDATE dialog_memory SET label=?
                        WHERE owner_id=? AND connection_id=? AND chat_id=?""", (label, *values))
                observed=self._row(db,key)
                ContactDirectory.observe_dialog(db,key.owner_id,key.connection_id,key.chat_id,observed["label"],observed["username"])
                return False
            entries = self._bootstrap(db, key)
            initial = json.dumps([[e.message_id, e.text, e.voice] for e in entries], ensure_ascii=False)
            db.execute("""INSERT INTO dialog_memory(owner_id,connection_id,chat_id,label,initial,username)
                VALUES(?,?,?,?,?,?)""", (*values, label, initial,
                                        None if username is _USERNAME_UNSET else username))
            ContactDirectory.observe_dialog(db,key.owner_id,key.connection_id,key.chat_id,label,None if username is _USERNAME_UNSET else username)
            return True
        return self._run(key.owner_id, ensure, write=True)

    @staticmethod
    def _row(db, key):
        return db.execute("SELECT * FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?",
                          _key(key)).fetchone()

    def remember(self, key, message_id, role, text, voice=False):
        values = _key(key)
        if not _positive(message_id) or role not in ("human", "owner", "assistant") or type(voice) is not bool:
            raise DialogMemoryError("invalid_memory_entry")
        _text(text, MAX_HISTORY_CHARS)
        def remember(db):
            row = self._row(db, key)
            if row is None or row["excluded"]:
                return False
            sequence = row["last_sequence"] + 1
            cursor = db.execute("""INSERT OR IGNORE INTO dialog_entries
                (owner_id,connection_id,chat_id,sequence,message_id,role,text,voice)
                VALUES(?,?,?,?,?,?,?,?)""", (*values, sequence, message_id, role, text, int(voice)))
            if cursor.rowcount != 1:
                return False
            self._touch_list(db, key)
            db.execute("""UPDATE dialog_memory SET last_sequence=?,revision=revision+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?""", (sequence, *values))
            db.execute("""DELETE FROM dialog_entries WHERE owner_id=? AND connection_id=? AND chat_id=?
                AND sequence NOT IN (SELECT sequence FROM dialog_entries
                    WHERE owner_id=? AND connection_id=? AND chat_id=?
                    ORDER BY message_id DESC,sequence DESC LIMIT 100)""", (*values, *values))
            return True
        return self._run(key.owner_id, remember, write=True)

    def _snapshot(self, db, key, *, export=False):
        row = self._row(db, key)
        if row is None:
            return None
        options = self._options(db, key.owner_id)
        entries = db.execute("""SELECT sequence,message_id,role,text,voice FROM dialog_entries
            WHERE owner_id=? AND connection_id=? AND chat_id=?
            ORDER BY sequence DESC LIMIT 100""", _key(key)).fetchall()
        retained = _bounded([MemoryEntry(e["sequence"], e["message_id"], e["role"], e["text"], bool(e["voice"]))
                             for e in reversed(entries)])
        recent = retained if export else tuple(e for e in retained if e.sequence > row['covered_through'])
        recent_ids = {(e.message_id, e.role) for e in retained}
        initial = tuple(MemoryEntry(0, item[0], "human", item[1], item[2])
                        for item in json.loads(row["initial"])
                        if (item[0], "human") not in recent_ids)
        style, grok_expires_at = self._effective_style(row)
        return DialogSnapshot(key, row["revision"], options.revision, row["summary"],
                              row["covered_through"], row["last_sequence"], recent, initial,
                              row["mode"], bool(row["excluded"]), _display_name(row["label"], fallback=""), options.mode,
                              style, options.delay_seconds, options.owner_pause_seconds,
                              grok_expires_at, retained, row["control_revision"],
                              _text(row["dialog_context"], MAX_CONTEXT_CHARS, empty=True),
                              options.general_context, observed_username(row["username"]),
                              ContactDirectory.confirmed_name(db,key.owner_id,key.chat_id))

    def snapshot(self, key):
        _key(key)
        return self._run(key.owner_id, lambda db: self._snapshot(db, key))

    def export_snapshot(self, key):
        """Export only the bounded retained memory, never promise a full chat."""
        _key(key)
        return self._run(key.owner_id, lambda db: self._snapshot(db, key, export=True))

    def has_document_source(self, snapshot, message_id, *, after_sequence=0):
        """A quoted attachment may use only a retained turn above its privacy fence."""
        if (not isinstance(snapshot,DialogSnapshot) or not _positive(message_id)
                or type(after_sequence) is not int or after_sequence < 0):
            return False
        def read(db):
            if not self._current(db,snapshot):
                return False
            return db.execute("""SELECT 1 FROM dialog_entries WHERE owner_id=? AND connection_id=?
                AND chat_id=? AND message_id=? AND role IN ('human','owner') AND sequence>?""",
                (*_key(snapshot.key),message_id,after_sequence)).fetchone() is not None
        return self._run(snapshot.key.owner_id,read)

    def short_memory_entries(self, snapshot, *, exclude_ids=(), after_sequence=None, before_message_id=None):
        """Read full prior turns in Telegram order after applying disclosure fences.

        The ordinary snapshot is character-bounded and cannot prove it contains
        every full message. This separate read preserves source text and applies
        the privacy fence before choosing the window. Initial archive rows have
        sequence zero and never cross an active privacy fence.
        """
        if (not isinstance(snapshot, DialogSnapshot) or not isinstance(exclude_ids, (set,tuple,list))
                or len(exclude_ids) > 100 or any(not _positive(value) for value in exclude_ids)
                or (after_sequence is not None and (type(after_sequence) is not int or after_sequence < 0))
                or (before_message_id is not None and not _positive(before_message_id))):
            raise DialogMemoryError('invalid_short_memory_window')
        excluded = frozenset(exclude_ids)
        def read(db):
            if not self._current(db, snapshot):
                raise DialogMemoryError('stale_short_memory_window')
            params = list(_key(snapshot.key))
            where = 'owner_id=? AND connection_id=? AND chat_id=?'
            if excluded:
                where += ' AND message_id NOT IN (' + ','.join('?' for _ in excluded) + ')'
                params.extend(sorted(excluded))
            if after_sequence is not None:
                where += ' AND sequence>?'
                params.append(after_sequence)
            if before_message_id is not None:
                where += ' AND message_id<?'
                params.append(before_message_id)
            rows = db.execute('SELECT sequence,message_id,role,text,voice FROM dialog_entries WHERE '
                + where + ' ORDER BY message_id DESC,sequence DESC LIMIT ?', (*params, RECENT_MESSAGE_LIMIT)).fetchall()
            retained = tuple(MemoryEntry(row['sequence'],row['message_id'],row['role'],
                _text(row['text'],MAX_HISTORY_CHARS),bool(row['voice'])) for row in reversed(rows))
            if any(entry.role not in ('owner','human','assistant') for entry in retained):
                raise DialogMemoryError('invalid_short_memory_window')
            seen = {(entry.message_id,entry.role) for entry in retained}
            initial = (() if after_sequence is not None else tuple(entry for entry in snapshot.initial
                if entry.message_id not in excluded and (entry.message_id,entry.role) not in seen
                and (before_message_id is None or entry.message_id < before_message_id)))
            if not self._current(db,snapshot):
                raise DialogMemoryError('stale_short_memory_window')
            return tuple(sorted(initial + retained, key=lambda e: (e.message_id, e.sequence))[-RECENT_MESSAGE_LIMIT:])
        return self._run(snapshot.key.owner_id, read)

    def _current(self, db, snapshot, *, allow_excluded=False):
        row = DialogStore._row(db, snapshot.key)
        if row is None:
            return False
        style, expires = self._effective_style(row)
        return bool(row is not None and (allow_excluded or not row["excluded"])
                    and row["revision"] == snapshot.revision
                    and style == snapshot.style and expires == snapshot.grok_expires_at
                    and DialogStore._options(db, snapshot.key.owner_id).revision == snapshot.global_revision)

    def is_current(self, snapshot, *, allow_excluded=False):
        if not isinstance(snapshot, DialogSnapshot) or type(allow_excluded) is not bool:
            return False
        try:
            return self._run(snapshot.key.owner_id,
                             lambda db: self._current(db, snapshot, allow_excluded=allow_excluded))
        except DialogMemoryError:
            return False

    current = is_current

    def commit_summary(self, snapshot, text):
        if not isinstance(snapshot, DialogSnapshot):
            raise DialogMemoryError("invalid_memory_snapshot")
        _text(text, MAX_SUMMARY_CHARS)
        def commit(db):
            if not self._current(db, snapshot):
                return False
            db.execute("""UPDATE dialog_memory SET summary=?,covered_through=last_sequence,initial='[]',revision=revision+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?""",
                       (text, *_key(snapshot.key)))
            return True
        return self._run(snapshot.key.owner_id, commit, write=True)

    def edit_owner_turn(self, key, message_id, text):
        """Correct the retained manual turn in place, without reviving cleared history."""
        if not _positive(message_id):
            raise DialogMemoryError("invalid_memory_entry")
        _text(text, MAX_HISTORY_CHARS)
        scope = _key(key)
        def edit(db):
            row = self._row(db, key)
            if row is None or row["excluded"]:
                return False
            changed = db.execute("""UPDATE dialog_entries SET text=?,voice=0
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=? AND role='owner'""",
                (text, *scope, message_id)).rowcount
            if changed:
                db.execute("""UPDATE dialog_memory SET summary='',initial='[]',covered_through=0,revision=revision+1
                    WHERE owner_id=? AND connection_id=? AND chat_id=?""", scope)
            return bool(changed)
        return self._run(key.owner_id, edit, write=True)

    def invalidate_message(self, key, message_id, deleted=False):
        values = _key(key)
        if not _positive(message_id) or type(deleted) is not bool:
            raise DialogMemoryError("invalid_memory_entry")
        def invalidate(db):
            if self._row(db, key) is None:
                return False
            db.execute("DELETE FROM dialog_entries WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?",
                       (*values, message_id))
            # A summary cannot reliably subtract one old sentence. Clear derived
            # history even when that message has already left the retained tail.
            db.execute("""UPDATE dialog_memory SET summary='',initial='[]',covered_through=0,revision=revision+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?""", values)
            return True
        return self._run(key.owner_id, invalidate, write=True)

    @staticmethod
    def _touch_list(db, key):
        db.execute("INSERT OR IGNORE INTO dialog_list_view(owner_id) VALUES(?)", (key.owner_id,))
        db.execute("UPDATE dialog_list_view SET activity=activity+1 WHERE owner_id=?", (key.owner_id,))
        activity = db.execute("SELECT activity FROM dialog_list_view WHERE owner_id=?", (key.owner_id,)).fetchone()[0]
        db.execute("""INSERT INTO dialog_list_activity VALUES(?,?,?,?)
            ON CONFLICT(owner_id,connection_id,chat_id) DO UPDATE SET activity=excluded.activity""",
                   (*_key(key), activity))

    @staticmethod
    def _list_view(db, owner_id):
        row = db.execute("SELECT * FROM dialog_list_view WHERE owner_id=?", (owner_id,)).fetchone()
        revision, activity, hidden, previous = ((0, 0, -1, None) if row is None else
            (row['revision'], row['activity'], row['hidden_through'], row['previous_through']))
        count = db.execute("""SELECT COUNT(*) FROM dialog_memory m LEFT JOIN dialog_list_activity a
            USING(owner_id,connection_id,chat_id) WHERE m.owner_id=? AND COALESCE(a.activity,0)>?""",
                           (owner_id, hidden)).fetchone()[0]
        return DialogListView(revision, activity, hidden, previous is not None, count)

    def dialog_list_page(self, owner_id, limit=20, offset=0, *, include_hidden=False):
        if type(limit) is not int or not 1 <= limit <= 20 or type(offset) is not int or not 0 <= offset <= 10000:
            raise DialogMemoryError("invalid_dialog_page")
        if type(include_hidden) is not bool:
            raise DialogMemoryError("invalid_dialog_page")
        def listing(db):
            view = self._list_view(db, owner_id)
            keys = db.execute("""SELECT m.connection_id,m.chat_id FROM dialog_memory m
                LEFT JOIN dialog_list_activity a USING(owner_id,connection_id,chat_id)
                WHERE m.owner_id=? AND (? OR COALESCE(a.activity,0)>?)
                ORDER BY m.chat_id DESC,m.connection_id ASC LIMIT ? OFFSET ?""",
                              (owner_id, include_hidden, view.hidden_through, limit, offset)).fetchall()
            return view, tuple(self._snapshot(db, DialogKey(owner_id, row[0], row[1])) for row in keys)
        return self._run(owner_id, listing)

    def list_dialogs(self, owner_id, limit=20, offset=0):
        return self.dialog_list_page(owner_id, limit, offset)[1]

    def search_dialogs(self, owner_id, text, *, limit=20, offset=0, active=False, include_hidden=False):
        """Search all visible known people, not only the current UI page.

        Unicode casefold supports Cyrillic contact labels. User input is a
        literal substring, never a SQL pattern or a Telegram lookup. Hidden
        dialogs stay hidden; the separate exact-username lookup is unchanged.
        """
        if (not isinstance(text, str) or len(text) > 100
                or type(limit) is not int or not 1 <= limit <= 20
                or type(offset) is not int or not 0 <= offset <= 10000
                or type(active) is not bool or type(include_hidden) is not bool):
            raise DialogMemoryError('invalid_dialog_page')
        needle = text.strip().lstrip('@').casefold()
        def search(db):
            view = self._list_view(db, owner_id)
            db.create_function('dialog_casefold', 1, lambda value: str(value or '').casefold(), deterministic=True)
            now = self._now()
            conditions = """m.owner_id=? AND (? OR COALESCE(a.activity,0)>?)
                AND (?='' OR instr(dialog_casefold(m.label),?)>0
                           OR instr(dialog_casefold(m.username),?)>0)
                AND (?=0 OR (m.style IN ('mock','aggressive','aggressive_mock')
                    AND m.grok_expires_at>? AND m.grok_expires_at<=?))"""
            params = [owner_id, include_hidden, view.hidden_through, needle, needle, needle,
                      active, now, now + GROK_DURATION_SECONDS]
            if ContactDirectory._exists(db,'contact_confirmed_names'):
                conditions=conditions.replace('OR instr(dialog_casefold(m.username),?)>0)', '''OR instr(dialog_casefold(m.username),?)>0
                    OR EXISTS(SELECT 1 FROM contact_directory c LEFT JOIN contact_confirmed_names n
                        ON n.owner_id=c.owner_id AND n.contact_id=c.contact_id
                        WHERE c.owner_id=m.owner_id AND c.telegram_user_id=m.chat_id
                        AND (instr(coalesce(n.name_fold,''),?)>0 OR instr(c.name_fold,?)>0
                            OR EXISTS(SELECT 1 FROM contact_directory_sources s WHERE s.owner_id=c.owner_id
                                AND s.contact_id=c.contact_id AND instr(s.name_fold,?)>0))))''')
                params[6:6]=[needle,needle,needle]
            source = ' FROM dialog_memory m LEFT JOIN dialog_list_activity a USING(owner_id,connection_id,chat_id) WHERE '
            total = db.execute('SELECT COUNT(*)' + source + conditions, params).fetchone()[0]
            keys = db.execute('SELECT m.connection_id,m.chat_id' + source + conditions
                + ' ORDER BY m.chat_id DESC,m.connection_id ASC LIMIT ? OFFSET ?', (*params, limit, offset)).fetchall()
            return view, tuple(self._snapshot(db, DialogKey(owner_id, row[0], row[1])) for row in keys), total
        return self._run(owner_id, search)

    def find_dialogs_by_username(self, owner_id, username, limit=9):
        """Known exact identities only; explicit name lookup may include hidden rows."""
        name = normalize_username(username)
        if type(limit) is not int or not 1 <= limit <= 9:
            raise DialogMemoryError("invalid_dialog_page")
        def lookup(db):
            keys = db.execute("""SELECT connection_id,chat_id FROM dialog_memory
                WHERE owner_id=? AND username=? AND excluded=0
                ORDER BY chat_id DESC,connection_id ASC LIMIT ?""",
                              (owner_id, name, limit)).fetchall()
            return tuple(self._snapshot(db, DialogKey(owner_id, row[0], row[1])) for row in keys)
        return self._run(owner_id, lookup)

    def active_grok_page(self, owner_id, limit=20, offset=0):
        """Stop access for live leases, independent of list visibility/exclusion.

        Browsing never touches activity, controls or expiry. Hidden people are
        available only through the separate stop-only page, not the selector.
        """
        if type(limit) is not int or not 1 <= limit <= 20 or type(offset) is not int or not 0 <= offset <= 10000:
            raise DialogMemoryError('invalid_dialog_page')
        def listing(db):
            now = self._now()
            keys = db.execute("""SELECT connection_id,chat_id FROM dialog_memory
                WHERE owner_id=? AND style IN ('mock','aggressive','aggressive_mock')
                  AND grok_expires_at>? AND grok_expires_at<=?
                ORDER BY chat_id DESC,connection_id ASC LIMIT ? OFFSET ?""",
                              (owner_id, now, now + GROK_DURATION_SECONDS, limit, offset)).fetchall()
            snapshots = (self._snapshot(db, DialogKey(owner_id, row[0], row[1])) for row in keys)
            # Expiry can pass after the SQL lookup; never label a late snapshot active.
            return tuple(item for item in snapshots if item is not None and item.style in GROK_STYLES)
        return self._run(owner_id, listing)

    def change_list_view(self, command, *, expected_revision, through=None, undo=False):
        """Hide only activity present in the shown snapshot; preserve all data.

        One undo restores the preceding watermark, even after a restart. The
        view revision and durable owner-command order reject stale callbacks.
        """
        self._command(command)
        if (type(expected_revision) is not int or expected_revision < 0 or type(undo) is not bool
                or (not undo and (type(through) is not int or through < 0))
                or (undo and through is not None)):
            raise DialogMemoryError('invalid_dialog_list_command')
        def mutate(db):
            if not self._claim_command(db, command):
                return False
            view = self._list_view(db, command.owner_id)
            if view.revision != expected_revision:
                return False
            if undo:
                if not view.can_undo:
                    return False
                db.execute("""UPDATE dialog_list_view SET hidden_through=previous_through,
                    previous_through=NULL,revision=revision+1 WHERE owner_id=?""", (command.owner_id,))
            else:
                if not view.hidden_through < through <= view.through:
                    return False
                db.execute("INSERT OR IGNORE INTO dialog_list_view(owner_id) VALUES(?)", (command.owner_id,))
                db.execute("""UPDATE dialog_list_view SET previous_through=hidden_through,
                    hidden_through=?,revision=revision+1 WHERE owner_id=?""", (through, command.owner_id))
            return True
        return self._run(command.owner_id, mutate, write=True)

    @staticmethod
    def _command(command):
        from miniapp_auth import MiniAppCommand
        if isinstance(command, MiniAppCommand):
            if not command.valid():
                raise DialogMemoryError('invalid_dialog_command')
            return
        if (not isinstance(command, OwnerCommand)
                or not all(_positive(v) for v in (command.owner_id, command.bot_id, command.chat_id, command.message_id))
                or command.chat_id != command.owner_id):
            raise DialogMemoryError("invalid_dialog_command")

    @staticmethod
    def _claim_command(db, command):
        from miniapp_auth import MiniAppCommand, claim_command
        if isinstance(command, MiniAppCommand):
            return claim_command(db, command)
        identity = command.owner_id, command.bot_id, command.chat_id
        row = db.execute("SELECT message_id FROM dialog_commands WHERE owner_id=? AND bot_id=? AND chat_id=?",
                         identity).fetchone()
        if row is not None and command.message_id <= row[0]:
            return False
        db.execute("""INSERT INTO dialog_commands(owner_id,bot_id,chat_id,message_id) VALUES(?,?,?,?)
            ON CONFLICT(owner_id,bot_id,chat_id) DO UPDATE SET message_id=excluded.message_id""",
                   (*identity, command.message_id))
        return True

    def mutate_dialog(self, key, command, *, expected_revision=None, expected_global_revision,
                      expected_control_revision=None, mode=None, style=None, excluded=None,
                      clear_memory=False, context_text=None):
        _key(key)
        self._command(command)
        if style == "harsh":
            style = "aggressive_mock"
        if (command.owner_id != key.owner_id
                or (expected_revision is None and expected_control_revision is None)
                or any(value is not None and (type(value) is not int or value < 0)
                       for value in (expected_revision, expected_control_revision))
                or type(expected_global_revision) is not int or expected_global_revision < 0
                or (mode is not None and (not isinstance(mode, str) or mode not in MODES))
                or (style is not None and (not isinstance(style, str) or style not in STYLES))
                or (excluded is not None and type(excluded) is not bool) or type(clear_memory) is not bool
                or (mode is None and style is None and excluded is None and not clear_memory and context_text is None)):
            raise DialogMemoryError("invalid_dialog_options")
        if context_text is not None:
            _text(context_text, MAX_CONTEXT_CHARS, empty=True)
        def mutate(db):
            if not self._claim_command(db, command):
                return False
            row = self._row(db, key)
            if (row is None
                    or (expected_revision is not None and row["revision"] != expected_revision)
                    or (expected_control_revision is not None and row["control_revision"] != expected_control_revision)
                    or self._options(db, key.owner_id).revision != expected_global_revision):
                return False
            expires = row["grok_expires_at"]
            if style is not None:
                expires = self._now() + GROK_DURATION_SECONDS if style in GROK_STYLES else 0.0
                if not math.isfinite(expires):
                    raise DialogMemoryError("invalid_dialog_clock")
            db.execute("""UPDATE dialog_memory SET mode=?,style=?,excluded=?,grok_expires_at=?,
                dialog_context=?,revision=revision+1,control_revision=control_revision+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?""",
                       (row["mode"] if mode is None else mode,
                        row["style"] if style is None else style,
                        row["excluded"] if excluded is None else int(excluded), expires,
                        row["dialog_context"] if context_text is None else context_text, *_key(key)))
            self._control_fence(db, key.owner_id, connection_id=key.connection_id, chat_id=key.chat_id)
            if clear_memory:
                from style_adaptation import clear_history
                clear_history(db,key)
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owner_speech_observations'").fetchone():
                    db.execute('DELETE FROM owner_speech_observations WHERE owner_id=? AND connection_id=? AND chat_id=?', _key(key))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personalization_examples'").fetchone():
                    db.execute("DELETE FROM personalization_examples WHERE owner_id=? AND connection_id=? AND chat_id=? AND source_id LIKE 'manual_owner_event:%'", _key(key))
                # Fence archival retrieval in the same authorized transaction as
                # the short-memory clear. Keep the owner's full archive intact.
                # Row identities, not message dates/IDs, distinguish new intake;
                # edits and later ASR of old rows cannot resurrect old memory.
                live_rowid = db.execute("""SELECT COALESCE(MAX(id),0) FROM messages
                    WHERE business_connection_id=? AND chat_id=?""",
                    (key.connection_id, key.chat_id)).fetchone()[0]
                ledger_rowid = 0
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_ledger'").fetchone():
                    ledger_rowid = db.execute("""SELECT COALESCE(MAX(rowid),0) FROM conversation_ledger
                        WHERE owner_id=? AND connection_id=? AND chat_id=?""", _key(key)).fetchone()[0]
                db.execute("""INSERT INTO memory_archive_fences VALUES(?,?,?,?,?)
                    ON CONFLICT(owner_id,connection_id,chat_id) DO UPDATE SET
                    live_rowid=MAX(live_rowid,excluded.live_rowid),
                    ledger_rowid=MAX(ledger_rowid,excluded.ledger_rowid)""",
                    (*_key(key), live_rowid, ledger_rowid))
                db.execute("DELETE FROM dialog_entries WHERE owner_id=? AND connection_id=? AND chat_id=?", _key(key))
                db.execute("""UPDATE dialog_memory SET summary='',initial='[]',covered_through=last_sequence
                    WHERE owner_id=? AND connection_id=? AND chat_id=?""", _key(key))
            elif context_text is not None and context_text != row["dialog_context"]:
                # A derived summary may contain the previous reference. Forget
                # that derivative while making the retained raw text usable again.
                db.execute("""UPDATE dialog_memory SET summary='',initial='[]',covered_through=0
                    WHERE owner_id=? AND connection_id=? AND chat_id=?""", _key(key))
            return True
        return self._run(key.owner_id, mutate, write=True)

    def invalidate_academic_memory(self, key, *, expected_revision, expected_global_revision, owner_guard):
        """Internal source-revocation fence; preserve the owner's raw archive.

        Invoked only for a durable pending invalidation in the separate academic
        store. A revision mismatch leaves that invalidation pending and sending
        blocked. No synthetic Telegram command or owner message is fabricated.
        """
        _key(key)
        if (not callable(owner_guard) or owner_guard() is not True
                or type(expected_revision) is not int or expected_revision < 0
                or type(expected_global_revision) is not int or expected_global_revision < 0):
            raise DialogMemoryError('academic_memory_owner_denied')
        def invalidate(db):
            if owner_guard() is not True:
                raise DialogMemoryError('academic_memory_owner_denied')
            row=self._row(db,key)
            if (row is None or row['revision']!=expected_revision
                    or self._options(db,key.owner_id).revision!=expected_global_revision):
                return False
            live_rowid=db.execute('SELECT COALESCE(MAX(id),0) FROM messages WHERE business_connection_id=? AND chat_id=?',
                                 (key.connection_id,key.chat_id)).fetchone()[0]
            ledger_rowid=0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_ledger'").fetchone():
                ledger_rowid=db.execute('SELECT COALESCE(MAX(rowid),0) FROM conversation_ledger WHERE owner_id=? AND connection_id=? AND chat_id=?',_key(key)).fetchone()[0]
            db.execute('''INSERT INTO memory_archive_fences VALUES(?,?,?,?,?)
                ON CONFLICT(owner_id,connection_id,chat_id) DO UPDATE SET
                live_rowid=MAX(live_rowid,excluded.live_rowid),ledger_rowid=MAX(ledger_rowid,excluded.ledger_rowid)''',
                (*_key(key),live_rowid,ledger_rowid))
            db.execute('DELETE FROM dialog_entries WHERE owner_id=? AND connection_id=? AND chat_id=?',_key(key))
            db.execute("UPDATE dialog_memory SET summary='',initial='[]',covered_through=last_sequence,revision=revision+1,control_revision=control_revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=?",_key(key))
            self._control_fence(db,key.owner_id,connection_id=key.connection_id,chat_id=key.chat_id)
            if owner_guard() is not True:
                raise DialogMemoryError('academic_memory_owner_denied')
            return True
        return self._run(key.owner_id,invalidate,write=True)

    @staticmethod
    def _control_fence(db, owner_id, *, connection_id=None, chat_id=None):
        """Cancel unsent drafts atomically with the control/access mutation.

        The caller already owns an authorized write transaction. Do not depend
        on a later UI/runtime callback surviving a restart. A sending claim is
        irreversible and remains available for delivery-result bookkeeping.
        """
        if not db.in_transaction:
            raise DialogMemoryError("dialog_control_transaction_required")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personalization_drafts'").fetchone():
            return
        conditions, arguments = ["owner_id=?", "state IN ('prepared','ready')"], [owner_id]
        if connection_id is not None:
            conditions.append("connection_id=?")
            arguments.append(connection_id)
        if chat_id is not None:
            conditions.append("chat_id=?")
            arguments.append(chat_id)
        db.execute("UPDATE personalization_drafts SET state='cancelled',version=version+1,updated_at=? WHERE "
                   + " AND ".join(conditions), (time.time(), *arguments))

    def mutate_options(self, command, *, expected_revision, mode=None, style=None,
                       delay_seconds=None, owner_pause_seconds=None, context_text=None):
        self._command(command)
        if (type(expected_revision) is not int or expected_revision < 0
                or (mode is not None and (not isinstance(mode, str) or mode not in MODES))
                or style is not None
                or all(value is None for value in (mode, style, delay_seconds, owner_pause_seconds, context_text))):
            raise DialogMemoryError("invalid_dialog_options")
        if context_text is not None:
            _text(context_text, MAX_CONTEXT_CHARS, empty=True)
        for value, low, high in ((delay_seconds, 0.1, 60), (owner_pause_seconds, MIN_OWNER_PAUSE_SECONDS, 3600)):
            if value is not None and (type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high):
                raise DialogMemoryError("invalid_dialog_options")
        def mutate(db):
            if not self._claim_command(db, command):
                return False
            old = self._options(db, command.owner_id)
            if old.revision != expected_revision:
                return False
            db.execute("""INSERT INTO dialog_options(owner_id,revision,mode,style,delay_seconds,owner_pause_seconds,general_context)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner_id) DO UPDATE SET revision=excluded.revision,
                mode=excluded.mode,style=excluded.style,delay_seconds=excluded.delay_seconds,
                owner_pause_seconds=excluded.owner_pause_seconds,general_context=excluded.general_context""",
                       (command.owner_id, old.revision + 1, old.mode if mode is None else mode,
                        old.style if style is None else style,
                        old.delay_seconds if delay_seconds is None else delay_seconds,
                        old.owner_pause_seconds if owner_pause_seconds is None else owner_pause_seconds,
                        old.general_context if context_text is None else context_text))
            self._control_fence(db, command.owner_id)
            if context_text is not None and context_text != old.general_context:
                db.execute("""UPDATE dialog_memory SET summary='',initial='[]',covered_through=0,
                    revision=revision+1 WHERE owner_id=?""", (command.owner_id,))
            return True
        return self._run(command.owner_id, mutate, write=True)
