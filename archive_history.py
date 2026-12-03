"""Owner-scoped Telegram Desktop text imports and bounded archival retrieval.

Only an explicit mapping of known human chats authorizes import. Export names,
usernames and relationship guesses never create or move a mapping. No exported
file paths, media URLs or external resources are opened by this module.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import sqlite3
import time


MAX_IMPORT_BYTES = 16 * 1024 * 1024
MAX_IMPORT_RECORDS = 5000
MAX_TEXT_CHARS = 32000
MAX_CONTEXT_CHARS = 4000
MAX_CANDIDATES = 800


class ArchiveRejected(ValueError):
    pass


@dataclass(frozen=True)
class HumanChatMapping:
    owner_id: int
    chat_id: int
    connection_id: str
    confirmed_human: bool = False


def _require(value):
    if not value:
        raise ArchiveRejected('archive_invalid_or_unauthorized')


def _check_mapping(mapping, owner_id):
    _require(isinstance(mapping, HumanChatMapping) and mapping.confirmed_human is True
             and type(owner_id) is int and 0 < owner_id < 2**63
             and mapping.owner_id == owner_id and type(mapping.chat_id) is int
             and 0 < mapping.chat_id < 2**63 and isinstance(mapping.connection_id, str)
             and 0 < len(mapping.connection_id) <= 512)


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS imported_chat_text (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL, sender_id INTEGER NOT NULL, sender_name TEXT NOT NULL,
        sent_at TEXT NOT NULL, source TEXT NOT NULL, text TEXT NOT NULL, fingerprint TEXT NOT NULL,
        imported_at TEXT NOT NULL, PRIMARY KEY(owner_id,chat_id,message_id))''')
    db.execute('''CREATE INDEX IF NOT EXISTS imported_chat_text_identity
        ON imported_chat_text(owner_id,connection_id,chat_id,message_id)''')


def _owner(db, owner_id, guard):
    _require(guard() is True)
    row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
    _require(row is not None and row[0] == str(owner_id))


def _plain(value):
    if isinstance(value, str):
        text = value
    elif isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get('text'), str):
                parts.append(item['text'])
            else:
                raise ArchiveRejected('archive_invalid_text')
        text = ''.join(parts)
    else:
        raise ArchiveRejected('archive_invalid_text')
    _require(len(text) <= MAX_TEXT_CHARS and '\x00' not in text)
    text.encode('utf-8', errors='strict')
    return text


def _bot_marked(value):
    return any(bool(value.get(key)) for key in ('is_bot', 'bot', 'via_bot', 'via_bot_id'))


def _excerpt(text, terms, maximum):
    folded = text.casefold()
    positions = [folded.find(term) for term in terms if term in folded]
    start = max(0, min(positions) - 100) if positions else 0
    fragment = text[start:start + maximum]
    if start and fragment:
        fragment = '…' + fragment[1:]
    if start + len(fragment) < len(text) and fragment:
        fragment = fragment[:-1] + '…'
    return fragment


def _load(raw):
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_IMPORT_BYTES)
    try:
        data = json.loads(raw.decode('utf-8-sig'))
    except (ValueError, UnicodeError, RecursionError):
        raise ArchiveRejected('archive_invalid_json') from None
    _require(isinstance(data, dict))
    if data.get('type') == 'personal_chat':
        chats = [data]
    else:
        _require(isinstance(data.get('chats'), dict))
        chats = data['chats'].get('list')
    _require(isinstance(chats, list) and len(chats) <= MAX_IMPORT_RECORDS)
    total = 0
    for chat in chats:
        _require(isinstance(chat, dict) and isinstance(chat.get('messages'), list))
        total += len(chat['messages'])
        _require(total <= MAX_IMPORT_RECORDS)
    return chats


def import_telegram_desktop(raw, *, owner_id, mappings, connect, owner_guard, on_imported=None):
    """Atomic import of <=5000 records with explicit human-ID allowlist.

    Telegram exports omit a reliable bot flag in some versions. Thus a chat with
    no bot flag is still refused unless the caller supplies a confirmed mapping.
    Empty media records retain their source and are never called transcriptions.
    """
    _require(owner_guard() is True and isinstance(mappings, (list, tuple))
             and (on_imported is None or callable(on_imported)))
    known = {}
    for mapping in mappings:
        _check_mapping(mapping, owner_id)
        _require(mapping.chat_id not in known)
        known[mapping.chat_id] = mapping
    chats = _load(raw)
    accepted, skipped_chats, skipped_messages, media_without_text = [], 0, 0, 0
    now = datetime.now(timezone.utc).isoformat(timespec='seconds')
    for chat in chats:
        _require(owner_guard() is True)
        number = chat.get('id')
        if (chat.get('type') != 'personal_chat' or _bot_marked(chat)
                or type(number) is not int or number not in known):
            skipped_chats += 1
            skipped_messages += len(chat['messages'])
            continue
        mapping = known[number]
        for message in chat['messages']:
            _require(isinstance(message, dict))
            sender = message.get('from_id', '')
            if (message.get('type') != 'message' or _bot_marked(message)
                    or not isinstance(sender, str) or not re.fullmatch(r'user[1-9][0-9]{0,18}', sender)):
                skipped_messages += 1
                continue
            sender_id = int(sender[4:])
            if sender_id not in (owner_id, number):
                skipped_messages += 1
                continue
            message_id = message.get('id')
            _require(type(message_id) is int and 0 < message_id < 2**63)
            text = _plain(message.get('text', ''))
            name = _plain(message.get('from', '') or '')
            _require(len(name) <= 300)
            sent_at = message.get('date', '')
            _require(isinstance(sent_at, str) and 0 < len(sent_at) <= 64)
            # Preserve the export timestamp literally; naive timestamps do not
            # prove the sender's timezone and must not be silently converted.
            try:
                datetime.fromisoformat(sent_at)
            except ValueError:
                raise ArchiveRejected('archive_invalid_timestamp') from None
            media = message.get('media_type')
            source = {'voice_message': 'voice_caption', 'video_message': 'video_note_caption',
                      'audio_file': 'audio_caption'}.get(media, 'text')
            if source != 'text' and not text:
                media_without_text += 1
            fingerprint = hashlib.sha256(json.dumps([sender_id, sent_at, source, text], ensure_ascii=False).encode('utf-8')).hexdigest()
            accepted.append((owner_id, mapping.connection_id, number, message_id, sender_id,
                             name, sent_at, source, text, fingerprint, now))
    inserted = duplicates = conflicts = 0
    changed_chats = set()
    with closing(connect()) as db, db:
        _require(isinstance(db, sqlite3.Connection) and not db.in_transaction)
        db.execute('BEGIN IMMEDIATE')
        _owner(db, owner_id, owner_guard)
        _schema(db)
        for record in accepted:
            cursor = db.execute('INSERT OR IGNORE INTO imported_chat_text VALUES (?,?,?,?,?,?,?,?,?,?,?)', record)
            if cursor.rowcount == 1:
                inserted += 1
                changed_chats.add(record[2])
            else:
                previous = db.execute('''SELECT connection_id,fingerprint FROM imported_chat_text
                    WHERE owner_id=? AND chat_id=? AND message_id=?''', (record[0], record[2], record[3])).fetchone()
                if previous == (record[1], record[9]):
                    duplicates += 1
                else:
                    conflicts += 1
        _owner(db, owner_id, owner_guard)
        if on_imported is not None and changed_chats:
            # Exact successful INSERT mappings, while rollback still covers both
            # history and any revoked draft leases. Duplicates/conflicts do not
            # change context; selected-but-empty or unrelated chats stay intact.
            on_imported(db, tuple(known[chat] for chat in sorted(changed_chats)))
            _owner(db, owner_id, owner_guard)
    return {'imported': inserted, 'duplicates': duplicates, 'conflicts': conflicts,
            'skipped_chats': skipped_chats, 'skipped_messages': skipped_messages,
            'media_without_transcript': media_without_text}


def _memory_fence(db, mapping):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_archive_fences'").fetchone():
        return None
    row = db.execute('''SELECT live_rowid,ledger_rowid FROM memory_archive_fences
        WHERE owner_id=? AND connection_id=? AND chat_id=?''',
        (mapping.owner_id, mapping.connection_id, mapping.chat_id)).fetchone()
    if row is None:
        return None
    _require(all(type(value) is int and value >= 0 for value in row))
    return tuple(row)


def archived_context(*, mapping, query, connect, owner_guard, max_chars=1800, max_records=6,
                     before_message_id=None):
    """Read only this exact authorized chat, at most 1000 candidates and 6 excerpts.

    Output is untrusted quoted background for the model. The caller must still
    apply its whole-prompt token/price budget and current ownership/revision guard.
    Complete history remains stored; bounded retrieval does not delete it.
    Matching searches the full stored text archive under a half-second database
    budget; an exhausted search returns no background rather than blocking replies.
    """
    _check_mapping(mapping, mapping.owner_id)
    _require(type(max_chars) is int and 1 <= max_chars <= MAX_CONTEXT_CHARS
             and type(max_records) is int and 1 <= max_records <= 6
             and (before_message_id is None or type(before_message_id) is int and 0 < before_message_id < 2**63)
             and isinstance(query, str) and len(query) <= MAX_TEXT_CHARS)
    # SQLite INTEGER's inclusive maximum preserves the unbounded archive-reader path.
    last_archive_id = 2**63 - 1 if before_message_id is None else before_message_id - 1
    terms = set(re.findall(r'[\w]{3,40}', query.casefold()))
    terms -= {'это', 'как', 'что', 'где', 'когда', 'для', 'или', 'про', 'мне', 'его', 'она', 'они', 'the', 'and', 'that', 'you'}
    terms = set(sorted(terms)[:20])
    records = []
    with closing(connect()) as db:
        _owner(db, mapping.owner_id, owner_guard)
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        fence = _memory_fence(db, mapping)
        live_after, ledger_after = fence if fence is not None else (0, 0)
        deadline = time.monotonic() + 0.5
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.create_function('archive_matches', 1,
            lambda value: int(any(term in (value or '')[:MAX_TEXT_CHARS].casefold() for term in terms)),
            deterministic=True)
        db.create_function('archive_excerpt', 1,
            lambda value: _excerpt((value or '')[:MAX_TEXT_CHARS], terms, 12000), deterministic=True)
        from storage import image_archive_sql
        image_sql, image_join, image_args = image_archive_sql(db, mapping.owner_id)
        live_query = f'''SELECT m.message_id,m.sender_id,m.received_at,m.media_type,
            archive_excerpt(m.current_text),archive_excerpt(v.transcript),archive_excerpt({image_sql})
            FROM messages AS m LEFT JOIN voice_transcripts AS v
            ON v.business_connection_id=m.business_connection_id AND v.chat_id=m.chat_id AND v.message_id=m.message_id
            {image_join} WHERE m.business_connection_id=? AND m.chat_id=? AND m.deleted=0
              AND m.sender_id IN (?,?) AND m.id>? AND m.message_id<=? {{filter}} ORDER BY m.id DESC LIMIT ?'''
        arguments = (*image_args, mapping.connection_id, mapping.chat_id, mapping.owner_id, mapping.chat_id,
                     live_after, last_archive_id, MAX_CANDIDATES // 2)
        try:
            live = db.execute(live_query.format(filter=f'AND (archive_matches(m.current_text) OR archive_matches(v.transcript) OR archive_matches({image_sql}))' if terms else ''), arguments).fetchall()
            if not live and terms:
                live = db.execute(live_query.format(filter=''), arguments).fetchall()
        except sqlite3.OperationalError:
            db.rollback()
            return ''
        for message, sender, stamp, kind, text, transcript, image_text in live:
            content = '\n'.join(part for part in (text, transcript, image_text) if part)
            if content:
                source = {'voice': 'голосовое, расшифровка', 'video_note': 'видеокружок, расшифровка',
                          'video':'видео, расшифровка аудиодорожки', 'photo':'фотография, автоматическое описание'}.get(kind, 'текст')
                records.append((message, sender, stamp, source, content))
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imported_chat_text'").fetchone()
        # A new/repeated import is not permission to restore forgotten memory.
        # Clearing keeps all imported text available to the owner, but excludes
        # it from automatic AI background until a future explicit opt-in exists.
        if table and fence is None:
            imported_query = '''SELECT message_id,sender_id,sent_at,source,archive_excerpt(text)
                FROM imported_chat_text AS a WHERE owner_id=? AND connection_id=? AND chat_id=?
                AND a.message_id<=? AND length(text)>0 AND NOT EXISTS(SELECT 1 FROM messages AS m
                    WHERE m.business_connection_id=a.connection_id AND m.chat_id=a.chat_id
                    AND m.message_id=a.message_id) {filter} ORDER BY message_id DESC LIMIT ?'''
            arguments = (mapping.owner_id, mapping.connection_id, mapping.chat_id, last_archive_id, MAX_CANDIDATES // 2)
            try:
                imported = db.execute(imported_query.format(filter='AND archive_matches(text)' if terms else ''), arguments).fetchall()
                if not imported and terms:
                    imported = db.execute(imported_query.format(filter=''), arguments).fetchall()
            except sqlite3.OperationalError:
                db.rollback()
                return ''
            records.extend(imported)
        ledger = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='conversation_ledger'").fetchone()
        if ledger:
            # A confirmed assistant origin overrides an owner-labelled Telegram
            # echo/import. Deleted live rows fence the ledger too. A current
            # edited live body wins while retaining its assistant provenance.
            ledger_query = '''SELECT l.message_id,NULL,l.sent_at,l.origin,
                archive_excerpt(COALESCE(m.current_text,l.text))
                FROM conversation_ledger l LEFT JOIN messages m
                ON m.business_connection_id=l.connection_id AND m.chat_id=l.chat_id
                  AND m.message_id=l.message_id
                WHERE l.owner_id=? AND l.connection_id=? AND l.chat_id=?
                  AND l.rowid>? AND l.message_id<=?
                  AND l.origin IN ('assistant_auto','assistant_owner_approved')
                  AND (m.deleted IS NULL OR m.deleted=0) {filter}
                ORDER BY l.message_id DESC LIMIT 200'''
            arguments = (mapping.owner_id, mapping.connection_id, mapping.chat_id, ledger_after, last_archive_id)
            try:
                assistant = db.execute(ledger_query.format(filter='AND archive_matches(COALESCE(m.current_text,l.text))' if terms else ''), arguments).fetchall()
                if not assistant and terms:
                    assistant = db.execute(ledger_query.format(filter=''), arguments).fetchall()
                records = list(assistant) + records
            except sqlite3.OperationalError:
                db.rollback()
                return ''
        db.set_progress_handler(None, 0)
        _owner(db, mapping.owner_id, owner_guard)
        db.rollback()
        # Re-read outside the old SQLite snapshot. If an owner clear completed
        # while we read, discard this result. The caller's revision CAS still
        # fences a subsequent clear before generation or delivery.
        if _memory_fence(db, mapping) != fence:
            return ''
    # A live row wins over an imported version of the same Telegram message.
    unique = {}
    for row in records:
        unique.setdefault(row[0], row)
    ranked = sorted(unique.values(), key=lambda row: (sum(term in row[4].casefold() for term in terms), row[0]), reverse=True)
    chosen, used = [], 0
    for message, sender, stamp, source, content in ranked[:max_records]:
        if owner_guard() is not True:
            raise ArchiveRejected('archive_invalid_or_unauthorized')
        role = ('ИИ-помощник; не согласие владельца и не образец его речи' if sender is None
                else 'Владелец' if sender == mapping.owner_id else 'Собеседник')
        prefix = f'[{message}; {stamp}; {role}; {source}]\n'
        available = min(700, max_chars - used - len(prefix) - 2)
        if available <= 0:
            break
        fragment = _excerpt(content, terms, available)
        value = prefix + fragment
        used += len(value) + 2
        chosen.append((message, value))
    return '\n\n'.join(value for _, value in sorted(chosen))
