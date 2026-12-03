"""Source-bound historical style examples; no import job, network or manual counts.

Only a trusted owner-side promotion supplies an ArchiveRecord and export lineage.
Its actual text must already exist in the same approved direct-chat import. Raw
examples never cross chats or categories; category style rules remain independent.
"""
from dataclasses import asdict
from datetime import datetime, timedelta
import hashlib
import json
import re
import uuid

PREFIX = 'history_source:'
RECORD_SCHEMA = 'ArchiveRecord-v1'
MAX_SOURCES = 120


def require(value):
    if not value:
        from personalization import PersonalizationError
        raise PersonalizationError('personalization_history_source_invalid')


def identity(key):
    return key.owner_id, key.connection_id, key.chat_id


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def record_hash(record):
    return digest(json.dumps(asdict(record), ensure_ascii=False, sort_keys=True, separators=(',', ':')))


def table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def schema(db):
    import style_adaptation
    style_adaptation.schema(db)
    db.execute('''CREATE TABLE IF NOT EXISTS historical_style_sources (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        source_id TEXT NOT NULL, export_sha256 TEXT NOT NULL, record_schema TEXT NOT NULL,
        record_fingerprint TEXT NOT NULL, message_id INTEGER NOT NULL, sent_at TEXT NOT NULL,
        date_basis TEXT NOT NULL, imported_fingerprint TEXT NOT NULL, text_sha256 TEXT NOT NULL,
        provenance TEXT NOT NULL, revision INTEGER NOT NULL, status TEXT NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,source_id),
        UNIQUE(owner_id,connection_id,chat_id,export_sha256,message_id))''')
    db.execute('''CREATE INDEX IF NOT EXISTS historical_style_message
        ON historical_style_sources(connection_id,chat_id,message_id,status)''')
    # Revocation is durable in the same transaction as a source change. Retain
    # lineage, remove approval and cancel prepared work; never refund API holds.
    db.execute('''CREATE TRIGGER IF NOT EXISTS historical_style_revoke
        AFTER UPDATE OF status,revision ON historical_style_sources
        WHEN NEW.status!='active' AND (OLD.status='active' OR NEW.revision!=OLD.revision)
        BEGIN
          UPDATE personalization_examples SET approved=0 WHERE owner_id=NEW.owner_id
            AND connection_id=NEW.connection_id AND chat_id=NEW.chat_id
            AND source='history' AND source_id=NEW.source_id;
          UPDATE personalization_policy SET revision=revision+1,context_epoch=context_epoch+1
            WHERE owner_id=NEW.owner_id AND connection_id=NEW.connection_id AND chat_id=NEW.chat_id;
          UPDATE personalization_drafts SET state='cancelled',version=version+1
            WHERE owner_id=NEW.owner_id AND connection_id=NEW.connection_id AND chat_id=NEW.chat_id
            AND state IN ('prepared','ready');
        END''')
    scoped = 'owner_id={r}.owner_id AND connection_id={r}.connection_id AND chat_id={r}.chat_id'
    message = 'connection_id={r}.business_connection_id AND chat_id={r}.chat_id AND message_id={r}.message_id'
    triggers = [
        ('imported_chat_text', 'UPDATE', 'OLD', scoped + ' AND message_id={r}.message_id', ''),
        ('imported_chat_text', 'DELETE', 'OLD', scoped + ' AND message_id={r}.message_id', ''),
        ('messages', 'INSERT', 'NEW', message, ''),
        ('messages', 'UPDATE OF current_text,deleted,sender_id,chat_id,business_connection_id,message_id', 'OLD', message, ''),
        ('messages', 'DELETE', 'OLD', message, ''),
        ('conversation_ledger', 'INSERT', 'NEW', scoped + ' AND message_id={r}.message_id', ''),
        ('conversation_ledger', 'UPDATE', 'NEW', scoped + ' AND message_id={r}.message_id', ''),
        ('memory_archive_fences', 'INSERT', 'NEW', scoped, ''),
        ('memory_archive_fences', 'UPDATE', 'NEW', scoped, ''),
        ('dialog_memory', 'UPDATE OF excluded', 'NEW', scoped, 'WHEN NEW.excluded!=0'),
        ('dialog_memory', 'DELETE', 'OLD', scoped, ''),
        ('style_adaptation_state', 'UPDATE OF enabled', 'NEW', scoped, 'WHEN NEW.enabled=0'),
        ('style_adaptation_exclusions', 'INSERT', 'NEW', scoped, ''),
        ('privacy_policy', 'INSERT', 'NEW', 'owner_id={r}.owner_id', 'WHEN NEW.revision>0'),
        ('privacy_policy', 'UPDATE OF revision', 'NEW', 'owner_id={r}.owner_id', 'WHEN NEW.revision!=OLD.revision'),
        ('privacy_recipients', 'INSERT', 'NEW', scoped, 'WHEN NEW.history_after_sequence>0'),
        ('privacy_recipients', 'UPDATE OF history_after_sequence', 'NEW', scoped, 'WHEN NEW.history_after_sequence!=OLD.history_after_sequence'),
        ('messages', 'UPDATE OF current_text,deleted,sender_id,chat_id,business_connection_id,message_id', 'NEW', message, ''),
        ('imported_chat_text', 'UPDATE', 'NEW', scoped + ' AND message_id={r}.message_id', ''),
        ('conversation_ledger', 'UPDATE', 'OLD', scoped + ' AND message_id={r}.message_id', ''),
    ]
    for index, (name, event, row, where, condition) in enumerate(triggers):
        if table(db, name):
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS historical_style_source_{index}
                AFTER {event} ON {name} {condition} BEGIN
                UPDATE historical_style_sources SET status='revoked',revision=revision+1
                WHERE status='active' AND {where.format(r=row)}; END''')
    import historical_traits
    historical_traits.schema(db)


def scope_allowed(db, key):
    owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
    if not owner or owner[0] != str(key.owner_id):
        return False
    row = db.execute('SELECT excluded FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key)).fetchone()
    if not row or row[0] != 0:
        return False
    # An older exclusion may not carry an archive message identity. Do not
    # reinterpret an unresolvable excluded source as permission to reuse it.
    if db.execute('SELECT 1 FROM style_adaptation_exclusions WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone():
        return False
    if table(db, 'memory_archive_fences') and db.execute('SELECT 1 FROM memory_archive_fences WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key)).fetchone():
        return False
    if table(db, 'privacy_policy'):
        row = db.execute('SELECT revision FROM privacy_policy WHERE owner_id=?', (key.owner_id,)).fetchone()
        if row and row[0] > 0:
            return False  # Same existing managed-history boundary as runtime.
    if table(db, 'privacy_recipients'):
        row = db.execute('SELECT history_after_sequence FROM privacy_recipients WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key)).fetchone()
        if row and row[0] > 0:
            return False
    if table(db, 'style_adaptation_state'):
        row = db.execute('SELECT enabled FROM style_adaptation_state WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key)).fetchone()
        if row and row[0] != 1:
            return False
    return True


def current_text(db, key, row):
    """Return exact permitted text, or None. Never reads a different chat."""
    if row['status'] != 'active' or not scope_allowed(db, key):
        return None
    if not table(db, 'imported_chat_text') or not table(db, 'conversation_ledger'):
        return None  # Missing provenance inventory is not a verified empty one.
    if db.execute('SELECT 1 FROM style_adaptation_exclusions WHERE owner_id=? AND connection_id=? AND chat_id=? AND source_id IN (?,?)',
            (*identity(key), row['source_id'], 'history_message:' + str(row['message_id']))).fetchone():
        return None
    if db.execute('SELECT 1 FROM messages WHERE business_connection_id=? AND chat_id=? AND message_id=?',
            (key.connection_id, key.chat_id, row['message_id'])).fetchone():
        return None  # Live edit/delete/version always shadows an old import.
    if db.execute('SELECT 1 FROM conversation_ledger WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?',
            (*identity(key), row['message_id'])).fetchone():
        return None
    imported = db.execute('''SELECT sender_id,sent_at,source,text,fingerprint FROM imported_chat_text
        WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?''', (*identity(key), row['message_id'])).fetchone()
    if not imported:
        return None
    sender, stamp, source, text, fingerprint = imported
    computed = digest(json.dumps([sender, stamp, source, text], ensure_ascii=False))
    if (sender != key.owner_id or source != 'text' or stamp != row['sent_at']
            or fingerprint != row['imported_fingerprint'] or computed != fingerprint
            or digest(text) != row['text_sha256']):
        return None
    return text


def valid_example(db, key, source_id, text):
    if not table(db, 'historical_style_sources'):
        return False
    row = db.execute('SELECT * FROM historical_style_sources WHERE owner_id=? AND connection_id=? AND chat_id=? AND source_id=?',
                     (*identity(key), source_id)).fetchone()
    original = current_text(db, key, row) if row else None
    return original is not None and bool(text.strip()) and text.strip() in original


def tokens(db, key):
    """Bounded immutable source/revision set travels in the existing policy lease."""
    if not table(db, 'historical_style_sources'):
        return ()
    result = []
    rows = db.execute('''SELECT s.* FROM historical_style_sources s WHERE s.owner_id=?
        AND s.connection_id=? AND s.chat_id=? AND s.status='active'
        AND EXISTS(SELECT 1 FROM personalization_examples e WHERE e.owner_id=s.owner_id
          AND e.connection_id=s.connection_id AND e.chat_id=s.chat_id AND e.source='history'
          AND e.source_id=s.source_id AND e.approved=1 AND e.category='desired')
        ORDER BY s.source_id LIMIT 120''', identity(key)).fetchall()
    readonly = db.execute('PRAGMA query_only').fetchone()[0]
    for row in rows:
        if current_text(db, key, row) is not None:
            result.append((row['source_id'], row['revision'], row['export_sha256'], row['record_fingerprint'], row['imported_fingerprint']))
        elif not readonly:
            revoke(db, key, source_id=row['source_id'])
    return tuple(result)


def validate_record(key, record, record_fingerprint):
    from archive_profiles import ArchiveRecord
    require(isinstance(record, ArchiveRecord))
    require(isinstance(record_fingerprint,str) and re.fullmatch('[a-f0-9]{64}',record_fingerprint))
    require(record.owner_id == key.owner_id == record.sender_id and record.chat_id == key.chat_id
            and type(record.message_id) is int and 0 < record.message_id < 2**63
            and record.role in {'owner_unknown', 'owner_manual'} and record.source == 'text'
            and record.date_basis == 'unix_utc' and record.transcript_state == 'not_applicable'
            and not (record.forwarded or record.quote or record.has_quoted_entities or record.via_bot)
            and isinstance(record.text, str) and 0 < len(record.text) <= 32000
            and '\x00' not in record.text and record_hash(record) == record_fingerprint)
    stamp = datetime.fromisoformat(record.sent_at)
    require(stamp.utcoffset() == timedelta(0))
    require(not re.search(r'(?:^|\n)\s*[—–-]\s*(?:AI|ИИ)\s*[-–—]?\s*помощник\s+Виктора\s*$',record.text,re.I))


def register(db, key, *, record, export_sha256, record_fingerprint, imported_fingerprint):
    require(all(isinstance(value,str) and re.fullmatch('[a-f0-9]{64}',value)
                for value in (export_sha256,imported_fingerprint)))
    validate_record(key,record,record_fingerprint)
    require(scope_allowed(db,key))
    prior = db.execute('SELECT * FROM historical_style_sources WHERE owner_id=? AND connection_id=? AND chat_id=? AND export_sha256=? AND message_id=?',
                       (*identity(key), export_sha256, record.message_id)).fetchone()
    source_id = prior['source_id'] if prior else PREFIX + uuid.uuid4().hex
    values = dict(owner_id=key.owner_id, connection_id=key.connection_id, chat_id=key.chat_id,
        source_id=source_id, export_sha256=export_sha256, record_schema=RECORD_SCHEMA,
        record_fingerprint=record_fingerprint, message_id=record.message_id, sent_at=record.sent_at,
        date_basis=record.date_basis, imported_fingerprint=imported_fingerprint,
        text_sha256=digest(record.text), provenance='history/' + record.role, revision=1, status='active')
    require(current_text(db, key, values) == record.text)
    if prior:
        require(dict(prior) == values)  # Revoked or edited sources cannot be revived.
        return source_id
    count = db.execute('SELECT count(*) FROM historical_style_sources WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key)).fetchone()[0]
    require(count < MAX_SOURCES)
    db.execute('INSERT INTO historical_style_sources VALUES(' + ','.join('?' for _ in values) + ')', tuple(values.values()))
    return source_id


def revoke(db, key, *, source_id=None, message_ids=()):
    if not table(db, 'historical_style_sources'):
        return
    if source_id is not None:
        db.execute("UPDATE historical_style_sources SET status='revoked',revision=revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=? AND source_id=? AND status='active'",
                   (*identity(key), source_id))
    for message in message_ids:
        db.execute("UPDATE historical_style_sources SET status='revoked',revision=revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=? AND status='active'",
                   (*identity(key), message))
    if message_ids:
        import historical_traits
        historical_traits.revoke_messages(db,key,message_ids)
