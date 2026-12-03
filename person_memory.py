"""Extractive memory from this person's permitted local direct-chat text only.

There is no personality inference, training, cross-chat lookup or Telegram I/O.
The complete eligible local archive is streamed; an interrupted scan returns no
profile. A small set of dated quotations is selected from it, not a claim that
all facts were understood or that Telegram history was completely collected.
"""
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import heapq
import json
import re
import sqlite3
import time

from archive_history import HumanChatMapping, _check_mapping, _memory_fence, _owner

MAX_PROFILE_CHARS = 3000
MAX_TEXT_CHARS = 32000


@dataclass(frozen=True, repr=False)
class PersonEvidence:
    rendered: str = field(default='', repr=False)
    current: object = field(default=None, repr=False)


def _table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def _scope(db, mapping, guard):
    _owner(db, mapping.owner_id, guard)
    row = db.execute('''SELECT excluded FROM dialog_memory
        WHERE owner_id=? AND connection_id=? AND chat_id=?''',
        (mapping.owner_id, mapping.connection_id, mapping.chat_id)).fetchone()
    if row is None or row[0] != 0:
        raise ValueError('person_memory_unavailable')
    return _memory_fence(db, mapping)


def _digest(row):
    return hashlib.sha256(json.dumps(tuple(row), ensure_ascii=False,
        separators=(',', ':')).encode('utf-8')).hexdigest()


def _queries(db, mapping, fence):
    """The live current/deleted version always shadows an imported version."""
    live_after = fence[0] if fence is not None else 0
    yield 'live_text', '''SELECT message_id,sender_id,received_at,current_text
        FROM messages WHERE business_connection_id=? AND chat_id=? AND sender_id=?
        AND deleted=0 AND id>? AND length(current_text)>0 ORDER BY id''', (
        mapping.connection_id, mapping.chat_id, mapping.chat_id, live_after)
    if fence is None and _table(db, 'imported_chat_text'):
        yield 'imported_text', '''SELECT message_id,sender_id,sent_at,text
            FROM imported_chat_text a WHERE owner_id=? AND connection_id=? AND chat_id=?
            AND sender_id=? AND source='text' AND length(text)>0
            AND NOT EXISTS(SELECT 1 FROM messages m WHERE m.business_connection_id=a.connection_id
                AND m.chat_id=a.chat_id AND m.message_id=a.message_id)
            ORDER BY message_id''', (mapping.owner_id, mapping.connection_id,
                                     mapping.chat_id, mapping.chat_id)


def _selected_row(db, mapping, fence, source, message):
    if source == 'live_text':
        return db.execute('''SELECT message_id,sender_id,received_at,current_text
            FROM messages WHERE business_connection_id=? AND chat_id=? AND message_id=?
            AND sender_id=? AND deleted=0 AND id>?''', (mapping.connection_id,
                mapping.chat_id, message, mapping.chat_id, fence[0] if fence else 0)).fetchone()
    if source != 'imported_text' or fence is not None or not _table(db, 'imported_chat_text'):
        return None
    return db.execute('''SELECT message_id,sender_id,sent_at,text FROM imported_chat_text a
        WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=? AND sender_id=?
        AND source='text' AND NOT EXISTS(SELECT 1 FROM messages m
            WHERE m.business_connection_id=a.connection_id AND m.chat_id=a.chat_id
            AND m.message_id=a.message_id)''', (mapping.owner_id, mapping.connection_id,
                mapping.chat_id, message, mapping.chat_id)).fetchone()


def _fragment(text, terms):
    positions = [text.casefold().find(term) for term in terms if term in text.casefold()]
    start = max(0, min(positions) - 60) if positions else 0
    end = min(len(text), start + 320)
    return text[start:end], start, end


def build_person_memory(snapshot, query, *, connect, owner_guard, source_guard=lambda: True,
                        seconds=0.4, monotonic=time.monotonic):
    """Return bounded quotations plus a revocable lease, or empty when unavailable.

    source_guard is a server-side permission hook, checked both when reading and
    on every lease check. It must never be derived from a category's label.
    Only already approved/imported text is read; export files are not opened.
    Missing schemas, excessive scan time and unavailable dependencies are an
    optional-memory miss, never a reason to stop the existing bot.
    """
    empty = PersonEvidence()
    try:
        key = snapshot.key
        if snapshot.excluded or not callable(source_guard) or source_guard() is not True:
            return empty
        mapping = HumanChatMapping(key.owner_id, key.chat_id, key.connection_id, True)
        _check_mapping(mapping, key.owner_id)
        if (key.owner_id == key.chat_id or not isinstance(query, str)
                or len(query) > MAX_TEXT_CHARS or not 0 < seconds <= 1):
            return empty
        terms = set(re.findall(r'\w{4,40}', query.casefold())) - {
            'когда', 'тебя', 'меня', 'этого', 'можешь', 'пожалуйста', 'подскажи', 'that', 'this'}
        terms = tuple(sorted(terms)[:20])
        selected = []
        scanned = 0
        earliest = latest = ''
        deadline = monotonic() + seconds
        with closing(connect()) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            fence = _scope(db, mapping, owner_guard)
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            for source, sql, args in _queries(db, mapping, fence):
                # A cursor has constant archive-sized memory; no LIMIT/latest-N
                # shortcut can falsely label a partial scan as complete.
                for row in db.execute(sql, args):
                    if monotonic() >= deadline:
                        return empty
                    message, sender, stamp, text = row
                    if (sender != key.chat_id or type(message) is not int or message <= 0
                            or not isinstance(text, str) or len(text) > MAX_TEXT_CHARS
                            or '\x00' in text or not isinstance(stamp, str) or len(stamp) > 64):
                        return empty
                    datetime.fromisoformat(stamp)
                    scanned += 1
                    earliest = min(earliest, stamp) if earliest else stamp
                    latest = max(latest, stamp)
                    rank = (sum(term in text.casefold() for term in terms), stamp, message, source)
                    candidate = (rank, tuple(row), source)
                    if len(selected) < 4:
                        heapq.heappush(selected, candidate)
                    elif rank > selected[0][0]:
                        heapq.heapreplace(selected, candidate)
            db.set_progress_handler(None, 0)
            db.rollback()
            if _scope(db, mapping, owner_guard) != fence or source_guard() is not True:
                return empty
        if not selected:
            return empty
        quotes, proofs = [], []
        for _rank, row, source in sorted(selected, reverse=True):
            message, _sender, stamp, text = row
            fragment, start, end = _fragment(text, terms)
            digest = _digest(row)
            quotes.append({'source': source, 'message_id': message, 'date': stamp,
                'quote': fragment, 'quote_start': start, 'quote_end': end,
                'source_sha256': digest})
            proofs.append((source, message, digest))
        payload = {'kind': 'extractive_direct_history',
            'scope': 'this_person_own_direct_messages_only',
            'scan': 'all_eligible_locally_stored_text', 'scanned_records': scanned,
            'first_record_date': earliest, 'last_record_date': latest,
            'historical_unverified': True, 'quotes': quotes}
        rendered = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        # Drop complete quotations only; no truncation may turn source metadata
        # or JSON into a misleading fragment. The complete selected payload is
        # then required/countable by DialogRequest's prompt-budget policy.
        while len(rendered) > MAX_PROFILE_CHARS and quotes:
            quotes.pop(); proofs.pop()
            rendered = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
        if not quotes:
            return empty

        def current():
            try:
                if source_guard() is not True:
                    return False
                with closing(connect()) as db:
                    db.execute('PRAGMA query_only=ON')
                    db.execute('BEGIN')
                    if _scope(db, mapping, owner_guard) != fence:
                        return False
                    for source, message, digest in proofs:
                        row = _selected_row(db, mapping, fence, source, message)
                        if row is None or _digest(row) != digest:
                            return False
                    db.rollback()
                    return _scope(db, mapping, owner_guard) == fence and source_guard() is True
            except (sqlite3.Error, ValueError, TypeError, AttributeError, OSError):
                return False

        return PersonEvidence(rendered, current) if current() else empty
    except (sqlite3.Error, ValueError, TypeError, AttributeError, OSError):
        return empty
