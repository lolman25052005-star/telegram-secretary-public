import sqlite3
from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path


DB_PATH = Path("data") / "secretary.db"


def image_archive_sql(db, owner_id):
    """Bounded optional image projection for a caller-authorized messages alias m.

    No schema creation, callbacks or provider calls. Deleted/edited images and
    results belonging to a prior owner or another exact message are excluded.
    The extra character lets complete exports reject corrupted oversized text.
    """
    if (type(owner_id) is not int or not 0 < owner_id < 2**63 or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='image_attempts'").fetchone()):
        return 'NULL', '', ()
    return ('substr(i.derived_text,1,3501)', '''LEFT JOIN image_attempts AS i
        ON i.owner_id=? AND CAST(i.owner_id AS TEXT)=(SELECT value FROM settings WHERE key='owner_user_id')
        AND i.business_connection_id=m.business_connection_id AND i.chat_id=m.chat_id AND i.message_id=m.message_id
        AND i.status='recognized' AND m.deleted=0 AND m.media_type='photo'
        AND m.sender_id IN (i.owner_id,m.chat_id)''', (owner_id,))


def _revoke_image_text(db, chat_id, message_id):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='image_attempts'").fetchone():
        # Retain the attempt tombstone: edit/delete must not permit re-billing or
        # a late worker to recreate a removed derived text.
        db.execute('''UPDATE image_attempts SET derived_text=NULL,recognized_at=NULL,status='revoked'
            WHERE chat_id=? AND message_id=? AND EXISTS(SELECT 1 FROM messages m
                WHERE m.business_connection_id=image_attempts.business_connection_id
                AND m.chat_id=image_attempts.chat_id AND m.message_id=image_attempts.message_id)''',
                   (chat_id, message_id))


def reserve_voice_attempt(connection_id, chat_id, message_id, encoded_seconds, *, limit_seconds, now):
    """Durable one-attempt claim and conservative global UTC-day duration cap.

    Never refund a failed/uncertain attempt: a provider may already have billed it.
    This limits encoded seconds admitted, not a monetary account balance.
    """
    if (not isinstance(connection_id, str) or not connection_id
            or type(chat_id) is not int or chat_id <= 0
            or type(message_id) is not int or message_id <= 0
            or type(encoded_seconds) not in (int, float) or not math.isfinite(encoded_seconds)
            or not 0 < encoded_seconds <= 601
            or type(limit_seconds) is not int or not 1 <= limit_seconds <= 3600):
        raise ValueError("Invalid voice reservation.")
    seconds = math.ceil(encoded_seconds)
    instant = datetime.fromtimestamp(now, timezone.utc)
    day = instant.date().isoformat()
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        used = db.execute("SELECT COALESCE(SUM(reserved_seconds), 0) FROM voice_attempts WHERE utc_day = ?",
                          (day,)).fetchone()[0]
        if used + seconds > limit_seconds:
            return False
        cursor = db.execute("""
            INSERT OR IGNORE INTO voice_attempts
                (business_connection_id, chat_id, message_id, reserved_seconds, utc_day, reserved_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (connection_id, chat_id, message_id, seconds, day, instant.isoformat()))
        return cursor.rowcount == 1


def save_voice_transcript(connection_id, chat_id, message_id, transcript, duration_seconds):
    """Append transcription to the original identity; never replace Telegram text."""
    if not isinstance(transcript, str) or not 0 < len(transcript.strip()) <= 12000:
        raise ValueError("Invalid voice transcript.")
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT deleted FROM messages
            WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?""",
                         (connection_id, chat_id, message_id)).fetchone()
        if row is None or row[0]:
            return False
        cursor = db.execute("""INSERT OR IGNORE INTO voice_transcripts
            (business_connection_id, chat_id, message_id, transcript, duration_seconds, recognized_at)
            VALUES (?, ?, ?, ?, ?, ?)""",
                            (connection_id, chat_id, message_id, transcript.strip(), duration_seconds,
                             datetime.now(timezone.utc).isoformat()))
        if cursor.rowcount != 1:
            return False
        db.execute("""UPDATE messages SET summary = ?, category = 'voice_transcript', importance = 0
            WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?
            AND category IN ('media', 'unanalysed')""",
                   (transcript.strip()[:500], connection_id, chat_id, message_id))
        db.execute("""UPDATE voice_attempts SET status = 'transcribed'
            WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?""",
                   (connection_id, chat_id, message_id))
        # A report may have been sent while ASR was pending. The full transcript
        # is new archive content and must appear in the next successful report.
        db.execute("""UPDATE messages SET summarized=0 WHERE business_connection_id=?
            AND chat_id=? AND message_id=?""", (connection_id, chat_id, message_id))
        return True


def get_voice_transcript(connection_id, chat_id, message_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        row = db.execute("""SELECT transcript FROM voice_transcripts
            WHERE business_connection_id = ? AND chat_id = ? AND message_id = ?""",
                         (connection_id, chat_id, message_id)).fetchone()
        return row[0] if row else None


def initialize_storage(database_path=None):
    path = Path(database_path) if database_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)

    with closing(sqlite3.connect(path)) as db, db:

        db.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        db.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,

                business_connection_id TEXT,

                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,

                sender_id INTEGER,
                sender_name TEXT,
                username TEXT,

                original_text TEXT,
                current_text TEXT,

                media_type TEXT,
                media_path TEXT,

                importance INTEGER DEFAULT 0,
                category TEXT,
                summary TEXT,

                action_required INTEGER DEFAULT 0,
                action TEXT,

                event_detected INTEGER DEFAULT 0,
                event_date TEXT,
                event_time TEXT,
                location TEXT,

                received_at TEXT NOT NULL,

                summarized INTEGER DEFAULT 0,
                deleted INTEGER DEFAULT 0,

                UNIQUE(chat_id, message_id)
            )
            """
        )

        db.execute("""
            CREATE TABLE IF NOT EXISTS business_events (
                event_key TEXT PRIMARY KEY,
                claimed_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS owner_activity (
                business_connection_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                active_until REAL NOT NULL,
                PRIMARY KEY (business_connection_id, chat_id)
            )
        """)
        db.execute('''CREATE TABLE IF NOT EXISTS owner_pause_state (
            owner_id INTEGER NOT NULL, business_connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            started_at REAL NOT NULL, pause_seconds REAL NOT NULL,
            PRIMARY KEY(owner_id,business_connection_id,chat_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS owner_pause_windows (
            owner_id INTEGER NOT NULL, business_connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            started_at REAL NOT NULL, ended_at REAL NOT NULL,
            PRIMARY KEY(owner_id,business_connection_id,chat_id,started_at))''')
        db.execute("""
            CREATE TABLE IF NOT EXISTS voice_attempts (
                business_connection_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                reserved_seconds INTEGER NOT NULL,
                utc_day TEXT NOT NULL,
                reserved_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'reserved',
                PRIMARY KEY (business_connection_id, chat_id, message_id)
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS voice_attempts_day ON voice_attempts(utc_day)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS voice_transcripts (
                business_connection_id TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                transcript TEXT NOT NULL,
                duration_seconds REAL NOT NULL,
                recognized_at TEXT NOT NULL,
                PRIMARY KEY (business_connection_id, chat_id, message_id)
            )
        """)

        db.commit()


def set_setting(key, value):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute(
            """
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key)
            DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )

        db.commit()


def get_setting(key):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        row = db.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,),
        ).fetchone()

        return row[0] if row else None


def save_message(
    business_connection_id,
    chat_id,
    message_id,
    sender_id,
    sender_name,
    username,
    text,
    media_type,
    media_path,
    analysis=None,
):
    importance = analysis.importance if analysis else (0 if text else 3)
    category = analysis.category if analysis else ("unanalysed" if text else "media")

    summary = (
        analysis.summary
        if analysis
        else (text[:500] if text else f"Получено медиа: {media_type or 'unknown'}")
    )

    action_required = (
        int(analysis.action_required)
        if analysis
        else 0
    )

    action = analysis.action if analysis else None

    event_detected = (
        int(analysis.event_detected)
        if analysis
        else 0
    )

    event_date = analysis.event_date if analysis else None
    event_time = analysis.event_time if analysis else None
    location = analysis.location if analysis else None

    with closing(sqlite3.connect(DB_PATH)) as db, db:
        cursor = db.execute(
            """
            INSERT OR IGNORE INTO messages (
                business_connection_id,
                chat_id,
                message_id,
                sender_id,
                sender_name,
                username,
                original_text,
                current_text,
                media_type,
                media_path,
                importance,
                category,
                summary,
                action_required,
                action,
                event_detected,
                event_date,
                event_time,
                location,
                received_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                business_connection_id,
                chat_id,
                message_id,
                sender_id,
                sender_name,
                username,
                text,
                text,
                media_type,
                media_path,
                importance,
                category,
                summary,
                action_required,
                action,
                event_detected,
                event_date,
                event_time,
                location,
                datetime.now().isoformat(
                    timespec="seconds"
                ),
            ),
        )

        db.commit()
        return cursor.rowcount == 1


def get_message(chat_id, message_id):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.row_factory = sqlite3.Row

        return db.execute(
            """
            SELECT *
            FROM messages
            WHERE chat_id = ?
              AND message_id = ?
            """,
            (chat_id, message_id),
        ).fetchone()


def update_message_text(
    chat_id,
    message_id,
    new_text,
):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute(
            """
            UPDATE messages
            SET current_text = ?
            WHERE chat_id = ?
              AND message_id = ?
            """,
            (
                new_text,
                chat_id,
                message_id,
            ),
        )

        _revoke_image_text(db, chat_id, message_id)
        db.commit()


def mark_deleted(
    chat_id,
    message_id,
):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute(
            """
            UPDATE messages
            SET deleted = 1
            WHERE chat_id = ?
              AND message_id = ?
            """,
            (chat_id, message_id),
        )

        _revoke_image_text(db, chat_id, message_id)
        db.commit()


def revoke_paused_source(owner_id, connection_id, chat_id, message_id, *, deleted):
    """Revoke an existing source without collecting an edited replacement.

    This is metadata maintenance during takeover, never a new archive/notice.
    Keep the original private history; an edited attachment becomes unavailable
    rather than being falsely described as deleted from Telegram.
    """
    scope = (owner_id, connection_id, chat_id)
    source = (connection_id, chat_id, message_id)
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if owner is None or owner[0] != str(owner_id):
            return False
        row = db.execute('''SELECT id FROM messages WHERE business_connection_id=?
            AND chat_id=? AND message_id=? AND sender_id IN (?,?)''', (*source, owner_id, chat_id)).fetchone()
        if row is None:
            return False
        if deleted:
            db.execute('UPDATE messages SET deleted=1,summarized=1 WHERE id=?', (row[0],))
        else:
            marker = '[Сообщение изменено во время паузы; новое содержимое не обрабатывалось.]'
            db.execute('UPDATE messages SET current_text=?,summary=?,summarized=1 WHERE id=?',
                       (marker, marker, row[0]))
        _revoke_image_text(db, chat_id, message_id)
        db.execute('DELETE FROM voice_transcripts WHERE business_connection_id=? AND chat_id=? AND message_id=?', source)
        tables = {item[0] for item in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'file_catalog_assets' in tables:
            db.execute('''UPDATE file_catalog_assets SET status='deleted',revision=revision+1,
                source_revision=source_revision+1,extracted_text=NULL,extracted_fold=NULL,
                content_sha256=NULL,truncated=0 WHERE owner_id=? AND source_row_id=?''', (owner_id, row[0]))
        if 'dialog_entries' in tables and 'dialog_memory' in tables:
            db.execute('DELETE FROM dialog_entries WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?',
                       (*scope, message_id))
            db.execute('''UPDATE dialog_memory SET summary='',initial='[]',covered_through=0,revision=revision+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?''', scope)
        if 'personalization_policy' in tables:
            db.execute('''UPDATE personalization_policy SET context_epoch=context_epoch+1
                WHERE owner_id=? AND connection_id=? AND chat_id=?''', scope)
        if 'personalization_drafts' in tables:
            db.execute('''UPDATE personalization_drafts SET state='cancelled',version=version+1
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND state IN ('prepared','ready')''', scope)
        return True


def get_unsummarized_messages():
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.row_factory = sqlite3.Row

        owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        owner_id = int(owner[0]) if owner and owner[0].isascii() and owner[0].isdigit() else None
        image, joined, args = image_archive_sql(db, owner_id)
        return db.execute(
            f"""
            SELECT m.*, v.transcript, v.recognized_at, {image} AS image_text
            FROM messages AS m LEFT JOIN voice_transcripts AS v
                ON v.business_connection_id=m.business_connection_id
                AND v.chat_id=m.chat_id AND v.message_id=m.message_id
            {joined} WHERE m.summarized = 0
            ORDER BY m.id ASC
            """, args
        ).fetchall()


def mark_summarized(ids):
    if not ids:
        return

    with closing(sqlite3.connect(DB_PATH)) as db, db:

        placeholders = ",".join(
            "?"
            for _ in ids
        )

        db.execute(
            f"""
            UPDATE messages
            SET summarized = 1
            WHERE id IN ({placeholders})
            """,
            ids,
        )

        db.commit()


def last_report_at(owner_id):
    """Read the previous acknowledged report boundary; never a selection filter."""
    if type(owner_id) is not int or not 0 < owner_id < 2**63:
        raise ValueError('invalid_report_owner')
    return get_setting(f'last_summary_report_at:{owner_id}')


def complete_summary_report(owner_id, rows, created_at):
    """After successful attachment delivery only: CAS rows and receipt atomically.

    Rows edited/transcribed during delivery remain pending. New rows are not
    touched. Unverified connections never enter `rows` in the calling handler.
    """
    if (type(owner_id) is not int or not 0 < owner_id < 2**63
            or not isinstance(created_at, str)):
        raise ValueError('invalid_report_receipt')
    stamp = datetime.fromisoformat(created_at)
    if stamp.tzinfo is None:
        raise ValueError('invalid_report_receipt')
    fields = ('business_connection_id', 'chat_id', 'message_id', 'sender_id',
              'sender_name', 'username', 'original_text', 'current_text', 'media_type',
              'deleted', 'summary', 'action_required', 'action', 'event_detected',
              'event_date', 'event_time', 'location', 'received_at')
    marked = 0
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        actual = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        recipient = db.execute("SELECT value FROM settings WHERE key='notification_chat_id'").fetchone()
        if not actual or actual[0] != str(owner_id) or not recipient or recipient[0] != str(owner_id):
            raise ValueError('report_owner_changed')
        seen = set()
        image_sql, image_join, image_args = image_archive_sql(db, owner_id)
        for row in rows:
            number = row['id']
            if type(number) is not int or number <= 0 or number in seen:
                raise ValueError('invalid_report_source')
            seen.add(number)
            # IS compares NULL exactly, unlike SQL '='. Joined transcription is
            # also compared so an in-flight ASR result cannot be acknowledged unseen.
            conditions = ' AND '.join(name + ' IS ?' for name in fields)
            transcript = row['transcript'] if 'transcript' in row.keys() else None
            image_text = row['image_text'] if 'image_text' in row.keys() else None
            current_image = db.execute(f'''SELECT {image_sql} FROM messages m
                {image_join} WHERE m.id=?''', (*image_args, number)).fetchone()
            if current_image is None or current_image[0] != image_text:
                continue
            cursor = db.execute(f'''UPDATE messages SET summarized=1 WHERE id=?
                AND {conditions} AND (SELECT transcript FROM voice_transcripts AS v
                    WHERE v.business_connection_id=messages.business_connection_id
                    AND v.chat_id=messages.chat_id AND v.message_id=messages.message_id) IS ?''',
                (number, *(row[field] for field in fields), transcript))
            marked += cursor.rowcount
        if rows:
            db.execute('''INSERT INTO settings(key,value) VALUES(?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                (f'last_summary_report_at:{owner_id}', created_at))
    return marked


BUSINESS_EVENT_RETENTION_SECONDS = 30 * 86400


def _event_claim_time(source_time=None, now=None):
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    if type(now) not in (int,float) or not math.isfinite(now):return None
    if source_time is not None and (type(source_time) not in (int,float)
            or not math.isfinite(source_time) or source_time < 0
            or source_time <= now-BUSINESS_EVENT_RETENTION_SECONDS or source_time > now+300):
        return None
    return now


def _prune_business_claims(db, now):
    db.execute('CREATE INDEX IF NOT EXISTS business_events_claim_time ON business_events(claimed_at)')
    cutoff=datetime.fromtimestamp(max(0,now-BUSINESS_EVENT_RETENTION_SECONDS),timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds')
    db.execute('DELETE FROM business_events WHERE claimed_at<?',(cutoff,))


def claim_business_event(event_key, *, source_time=None, now=None):
    """At-most-once within retention; old Telegram source events cannot reenter."""
    now=_event_claim_time(source_time,now)
    if now is None:return False
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        _prune_business_claims(db,now)
        cursor = db.execute(
            "INSERT OR IGNORE INTO business_events (event_key, claimed_at) VALUES (?, ?)",
            (event_key,datetime.fromtimestamp(now,timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds')))
        return cursor.rowcount == 1


def owner_activity_until(business_connection_id, chat_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        row = db.execute(
            "SELECT active_until FROM owner_activity WHERE business_connection_id = ? AND chat_id = ?",
            (business_connection_id, chat_id),
        ).fetchone()
        return float(row[0]) if row else 0.0


def record_owner_activity(business_connection_id, chat_id, active_until):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("""
            INSERT INTO owner_activity (business_connection_id, chat_id, active_until)
            VALUES (?, ?, ?)
            ON CONFLICT(business_connection_id, chat_id) DO UPDATE SET
                active_until = MAX(active_until, excluded.active_until)
        """, (business_connection_id, chat_id, active_until))


def _pause_window(db, scope, started_at, ended_at):
    if ended_at > started_at:
        db.execute('''INSERT INTO owner_pause_windows VALUES(?,?,?,?,?)
            ON CONFLICT(owner_id,business_connection_id,chat_id,started_at) DO UPDATE SET
            ended_at=MAX(ended_at,excluded.ended_at)''', (*scope, started_at, ended_at))


def _truncate_pause_windows(db, scope, now):
    # Historical suppressed time is immutable. Only the unelapsed portion changes.
    db.execute('''UPDATE owner_pause_windows SET ended_at=MAX(started_at,?)
        WHERE owner_id=? AND business_connection_id=? AND chat_id=? AND ended_at>?''',
        (now, *scope, now))


def configure_owner_pause(owner_id, business_connection_id, chat_id, pause_seconds, now):
    """Adjust an active pause without reopening its already suppressed interval."""
    scope = (owner_id, business_connection_id, chat_id)
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        row = db.execute('''SELECT started_at,pause_seconds FROM owner_pause_state
            WHERE owner_id=? AND business_connection_id=? AND chat_id=?''', scope).fetchone()
        if row is None:
            return False
        if float(row[1]) == pause_seconds:
            return True
        _truncate_pause_windows(db, scope, now)
        _pause_window(db, scope, max(now, float(row[0])), float(row[0]) + pause_seconds)
        db.execute('''UPDATE owner_pause_state SET pause_seconds=?
            WHERE owner_id=? AND business_connection_id=? AND chat_id=?''', (pause_seconds, *scope))
        return True


def seed_owner_pause(owner_id, business_connection_id, chat_id, started_at, pause_seconds):
    """Lazy upgrade from a pre-ledger owner boundary; never replace newer state."""
    scope = (owner_id, business_connection_id, chat_id)
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        cursor = db.execute('INSERT OR IGNORE INTO owner_pause_state VALUES(?,?,?,?,?)',
                            (*scope, started_at, pause_seconds))
        if cursor.rowcount:
            _pause_window(db, scope, started_at, started_at + pause_seconds)


def owner_pause_scopes(owner_id):
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute('''SELECT business_connection_id,chat_id FROM owner_pause_state
            WHERE owner_id=?''', (owner_id,)).fetchall()


def owner_pause_suppresses(owner_id, business_connection_id, chat_id, received_at, sent_at=None):
    """Read only metadata: receipt during a pause or delayed delivery from that time."""
    sent_at = received_at if sent_at is None else sent_at
    with closing(sqlite3.connect(DB_PATH)) as db:
        return db.execute('''SELECT 1 FROM owner_pause_windows
            WHERE owner_id=? AND business_connection_id=? AND chat_id=?
              AND ((started_at<=? AND ended_at>?) OR (started_at<=? AND ended_at>?)) LIMIT 1''',
            (owner_id, business_connection_id, chat_id, received_at, received_at, sent_at, sent_at)).fetchone() is not None


def claim_owner_activity(event_key, business_connection_id, chat_id, active_until, *,
                         owner_id=None, started_at=None, pause_seconds=None, received_at=None, source_time=None):
    """Commit the owner event and pause together; never persist one without the other."""
    now=_event_claim_time(source_time,received_at)
    if now is None:return False
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        _prune_business_claims(db,now)
        cursor = db.execute(
            "INSERT OR IGNORE INTO business_events (event_key, claimed_at) VALUES (?, ?)",
            (event_key, datetime.fromtimestamp(now,timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")),
        )
        if cursor.rowcount != 1:
            return False
        db.execute("""
            INSERT INTO owner_activity (business_connection_id, chat_id, active_until)
            VALUES (?, ?, ?)
            ON CONFLICT(business_connection_id, chat_id) DO UPDATE SET
                active_until = MAX(active_until, excluded.active_until)
        """, (business_connection_id, chat_id, active_until))
        if owner_id is not None:
            scope = (owner_id, business_connection_id, chat_id)
            previous = db.execute('''SELECT started_at FROM owner_pause_state
                WHERE owner_id=? AND business_connection_id=? AND chat_id=?''', scope).fetchone()
            # An out-of-order old manual message still cancels pending replies,
            # but cannot replace the most recent pause or reopen a stopped one.
            if previous is None or started_at >= float(previous[0]):
                _truncate_pause_windows(db, scope, received_at)
                _pause_window(db, scope, started_at, started_at + pause_seconds)
                db.execute('''INSERT INTO owner_pause_state VALUES(?,?,?,?,?)
                    ON CONFLICT(owner_id,business_connection_id,chat_id) DO UPDATE SET
                    started_at=excluded.started_at,pause_seconds=excluded.pause_seconds''',
                    (*scope, started_at, pause_seconds))
        return True


def update_message_analysis(chat_id, message_id, analysis):
    """Enrich the archive without replacing original text, edits or deletion state."""
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("""
            UPDATE messages SET importance=?, category=?, summary=?, action_required=?,
                action=?, event_detected=?, event_date=?, event_time=?, location=?
            WHERE chat_id=? AND message_id=?
        """, (analysis.importance, analysis.category, analysis.summary,
              int(analysis.action_required), analysis.action, int(analysis.event_detected),
              analysis.event_date, analysis.event_time, analysis.location, chat_id, message_id))


def attach_message_media(chat_id, message_id, media_type, media_path):
    with closing(sqlite3.connect(DB_PATH)) as db, db:
        db.execute("""
            UPDATE messages SET media_type=?, media_path=?,
                summary=CASE WHEN category='media' AND current_text IS NULL
                             THEN ? ELSE summary END
            WHERE chat_id=? AND message_id=?
        """, (media_type, media_path, f"Получено медиа: {media_type}", chat_id, message_id))
