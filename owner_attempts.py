"""Small opt-in SQLite ledger; only an injected connection factory is used."""
from contextlib import closing
import time


TERMINAL = frozenset({"stale", "cancelled", "storage_failed", "provider_timeout", "provider_failed",
                      "invalid_answer", "delivery_unknown", "delivered", "context_rejected", "context_unavailable",
                      "provider_refused", "processing_limit", "claude_budget", "claude_accounting"})


class OwnerAttemptLedger:
    def __init__(self, connect, *, clock=time.time):
        self.connect = connect
        self.clock = clock

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS owner_task_attempts (
                bot_id INTEGER NOT NULL, owner_id INTEGER NOT NULL,
                chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                model TEXT NOT NULL, input_chars INTEGER NOT NULL,
                max_output_tokens INTEGER NOT NULL, status TEXT NOT NULL,
                reserved_at REAL NOT NULL, started_at REAL, finished_at REAL,
                PRIMARY KEY(bot_id, owner_id, chat_id, message_id)
            )""")

    def reserve(self, request, selection):
        with closing(self.connect()) as db, db:
            cursor = db.execute("""INSERT OR IGNORE INTO owner_task_attempts
                (bot_id,owner_id,chat_id,message_id,model,input_chars,max_output_tokens,status,reserved_at)
                VALUES (?,?,?,?,?,?,?,'queued',?)""",
                (*request.key, selection.model, len(request.text), selection.max_output_tokens, self.clock()))
            changed = cursor.rowcount == 1
        return changed

    def start(self, request):
        with closing(self.connect()) as db, db:
            cursor = db.execute("""UPDATE owner_task_attempts SET status='started', started_at=?
                WHERE bot_id=? AND owner_id=? AND chat_id=? AND message_id=? AND status='queued'""",
                (self.clock(), *request.key))
            changed = cursor.rowcount == 1
        return changed

    def finish(self, request, status):
        if status not in TERMINAL:
            raise ValueError("invalid_owner_attempt_status")
        with closing(self.connect()) as db, db:
            cursor = db.execute("""UPDATE owner_task_attempts SET status=?, finished_at=?
                WHERE bot_id=? AND owner_id=? AND chat_id=? AND message_id=?
                AND status IN ('queued','started','routed')""", (status, self.clock(), *request.key))
            changed = cursor.rowcount == 1
        return changed

    def route(self, request, selection):
        # The queue computes the final route after its authorized context read.
        # No schema change: status is unrestricted TEXT in the existing table.
        if (selection.model not in ('gpt-5.6-luna', 'gpt-5.6-sol')
                or type(selection.max_output_tokens) is not int
                or not 256 <= selection.max_output_tokens <= 4096):
            raise ValueError('invalid_owner_attempt_route')
        with closing(self.connect()) as db, db:
            cursor = db.execute("""UPDATE owner_task_attempts
                SET model=?, max_output_tokens=?, status='routed'
                WHERE bot_id=? AND owner_id=? AND chat_id=? AND message_id=? AND status='started'""",
                (selection.model, selection.max_output_tokens, *request.key))
            changed = cursor.rowcount == 1
        return changed
