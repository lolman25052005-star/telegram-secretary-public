"""Explicit owner-written context only. Import and construction perform no I/O."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import re
import sqlite3

from miniapp_auth import MiniAppCommand, VerifiedMiniAppIdentity, claim_command


MAX_CONTEXT_CHARS = 12000
MAX_CONTEXT_BYTES = MAX_CONTEXT_CHARS * 4


class OwnerContextRejected(ValueError):
    """Only fixed reason codes may be exposed; never interpolate stored text."""


@dataclass(frozen=True)
class OwnerContextIdentity:
    # Construct from the authenticated update, never from command arguments.
    user_id: int
    chat_id: int
    chat_type: str = "private"
    user_is_bot: bool = False
    update_kind: str = "message"
    business_connection_id: str | None = None
    sender_business_bot_id: int | None = None


def validate_context(text):
    if not isinstance(text, str) or not 0 < len(text) <= MAX_CONTEXT_CHARS or not text.strip():
        raise OwnerContextRejected("invalid_owner_context")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise OwnerContextRejected("invalid_owner_context") from None
    return text  # Preserve the owner's exact text, including whitespace.


class OwnerContextStore:
    """Fresh SQLite connection factory + fresh owner lookup, both injected.

    Each method authorizes before opening the context DB and again within the
    transaction. The caller must also recheck owner authority immediately before
    using returned text in a provider request or delivery. No external route is
    permitted to read this store on behalf of a correspondent.
    """
    def __init__(self, connect, registered_owner):
        self.connect = connect
        self.registered_owner = registered_owner

    def _authorize(self, identity):
        try:
            owner = self.registered_owner()
            allowed = (isinstance(identity, VerifiedMiniAppIdentity) and identity.valid(owner)) or (
                       isinstance(identity, OwnerContextIdentity)
                       and type(owner) is int and 0 < owner < 2**63
                       and type(identity.user_id) is int and type(identity.chat_id) is int
                       and identity.user_id == identity.chat_id == owner
                       and identity.chat_type == "private" and identity.user_is_bot is False
                       and identity.update_kind == "message"
                       and identity.business_connection_id is None
                       and identity.sender_business_bot_id is None)
        except Exception:
            allowed = False
        if not allowed:
            raise OwnerContextRejected("owner_context_denied")

    def _transaction(self, identity, operation, *, write):
        self._authorize(identity)
        try:
            with closing(self.connect()) as db:
                # Python's autocommit=True makes commit()/rollback() no-ops,
                # even after explicit BEGIN; it could falsely report a save.
                if (not isinstance(db, sqlite3.Connection) or db.in_transaction
                        or getattr(db, "autocommit", None) is True):
                    raise OwnerContextRejected("owner_context_connection_invalid")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                try:
                    self._authorize(identity)
                    result = operation(db)
                    self._authorize(identity)
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            # Do not return private text if authority changed while committing.
            self._authorize(identity)
            return result
        except OwnerContextRejected:
            raise
        except Exception:
            raise OwnerContextRejected("owner_context_unavailable") from None

    def initialize(self, identity):
        def create(db):
            db.execute("""CREATE TABLE IF NOT EXISTS owner_context (
                owner_id INTEGER PRIMARY KEY CHECK(owner_id > 0),
                context_text TEXT NOT NULL CHECK(typeof(context_text) = 'text')
                    CHECK(length(context_text) BETWEEN 1 AND 12000)
                    CHECK(length(CAST(context_text AS BLOB)) <= 48000)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS owner_context_commands (
                owner_id INTEGER NOT NULL CHECK(owner_id > 0),
                bot_id INTEGER NOT NULL CHECK(bot_id > 0),
                chat_id INTEGER NOT NULL CHECK(chat_id > 0),
                message_id INTEGER NOT NULL CHECK(message_id > 0),
                PRIMARY KEY(owner_id, bot_id, chat_id)
            )""")
        self._transaction(identity, create, write=True)

    def _command(self, identity, *, bot_id, message_id, text, clear):
        self._authorize(identity)
        if not all(type(value) is int and 0 < value < 2**63 for value in (bot_id, message_id)):
            raise OwnerContextRejected("invalid_context_command_identity")
        if not clear:
            validate_context(text)
        def mutate(db):
            key = (identity.user_id, bot_id, identity.chat_id)
            row = db.execute("""SELECT message_id FROM owner_context_commands
                WHERE owner_id=? AND bot_id=? AND chat_id=?""", key).fetchone()
            if row is not None and message_id <= row[0]:
                return False
            if clear:
                db.execute("DELETE FROM owner_context WHERE owner_id=?", (identity.user_id,))
            else:
                db.execute("""INSERT INTO owner_context(owner_id, context_text) VALUES (?, ?)
                    ON CONFLICT(owner_id) DO UPDATE SET context_text=excluded.context_text""",
                           (identity.user_id, text))
            # Keep this watermark after clear. Both changes commit or roll back
            # together, so a delayed old command cannot resurrect cleared text.
            db.execute("""INSERT INTO owner_context_commands(owner_id, bot_id, chat_id, message_id)
                VALUES (?, ?, ?, ?) ON CONFLICT(owner_id, bot_id, chat_id)
                DO UPDATE SET message_id=excluded.message_id""", (*key, message_id))
            return True
        return self._transaction(identity, mutate, write=True)

    def set_command(self, identity, text, *, bot_id, message_id):
        return self._command(identity, bot_id=bot_id, message_id=message_id, text=text, clear=False)

    def clear_command(self, identity, *, bot_id, message_id):
        return self._command(identity, bot_id=bot_id, message_id=message_id, text=None, clear=True)

    def web_change(self, identity, text, *, expected_digest, request_id):
        """CAS an explicitly opened Mini App draft without inventing a chat command."""
        self._authorize(identity)
        command = MiniAppCommand(identity, request_id)
        if (not isinstance(identity, VerifiedMiniAppIdentity) or not command.valid()
                or not isinstance(expected_digest, str)
                or re.fullmatch(r'[0-9a-f]{64}', expected_digest) is None):
            raise OwnerContextRejected('invalid_web_context_command')
        if text is not None:
            validate_context(text)
            if len(text) > 3000:
                raise OwnerContextRejected('invalid_owner_context')
        # Schema setup has no user text and does not claim or advance commands.
        self.initialize(identity)
        def mutate(db):
            if not claim_command(db, command):
                return False
            row = db.execute('''SELECT CASE WHEN length(CAST(context_text AS BLOB)) <= ?
                THEN context_text ELSE NULL END FROM owner_context WHERE owner_id=?''',
                (MAX_CONTEXT_BYTES, identity.user_id)).fetchone()
            current = '' if row is None else validate_context(row[0])
            digest = hashlib.sha256(current.encode('utf-8')).hexdigest()
            if not hmac.compare_digest(digest, expected_digest):
                return False
            if text is None:
                db.execute('DELETE FROM owner_context WHERE owner_id=?', (identity.user_id,))
            else:
                db.execute('''INSERT INTO owner_context(owner_id,context_text) VALUES (?,?)
                    ON CONFLICT(owner_id) DO UPDATE SET context_text=excluded.context_text''',
                    (identity.user_id, text))
            return True
        return self._transaction(identity, mutate, write=True)

    def set(self, identity, text):
        self._authorize(identity)  # Invalid content is not an authorization bypass.
        validate_context(text)
        def replace(db):
            db.execute("""INSERT INTO owner_context(owner_id, context_text) VALUES (?, ?)
                ON CONFLICT(owner_id) DO UPDATE SET context_text=excluded.context_text""",
                       (identity.user_id, text))
            return len(text)
        return self._transaction(identity, replace, write=True)

    def get(self, identity):
        def read(db):
            # A bot with no explicit context yet needs only a read transaction;
            # do not acquire the writer lock just to initialize optional schema.
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='owner_context'").fetchone() is None:
                return None
            # Keep the Python allocation bounded even for a corrupt legacy table.
            row = db.execute("""SELECT CASE
                WHEN length(CAST(context_text AS BLOB)) <= ? THEN context_text ELSE NULL END
                FROM owner_context WHERE owner_id = ?""",
                             (MAX_CONTEXT_BYTES, identity.user_id)).fetchone()
            return None if row is None else validate_context(row[0])
        return self._transaction(identity, read, write=False)

    def clear(self, identity):
        def delete(db):
            return db.execute("DELETE FROM owner_context WHERE owner_id = ?",
                              (identity.user_id,)).rowcount == 1
        return self._transaction(identity, delete, write=True)
