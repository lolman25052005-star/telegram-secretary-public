"""Explicit text exports and conservative retention of newly archived voice files.

No imports of application config, credentials, Telegram or provider clients.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import io
import math
import os
from pathlib import Path
import sqlite3
import stat
import re
import threading
import uuid


MAX_EXPORT_BYTES = 1024 * 1024
VOICE_RETENTION_SECONDS = 24 * 60 * 60
MAX_PRUNE_FILES = 8
MAX_VOICE_BYTES = 8 * 1024 * 1024
MAX_EXPORT_ROWS = 2000
MAX_EXPORT_FILES = 64
_export_lock = threading.Lock()


class TextArchiveRejected(ValueError):
    """Fixed diagnostic, never an input path or transcript."""


def require(condition):
    if not condition:
        raise TextArchiveRejected('text_archive_unavailable')


def _identity(connection_id, chat_id, message_id):
    require(type(connection_id) is str and 0 < len(connection_id) <= 512
            and type(chat_id) is int and 0 < chat_id < 2**63
            and type(message_id) is int and 0 < message_id < 2**63)
    return connection_id, chat_id, message_id


def _instant(now):
    require(type(now) in (int, float) and math.isfinite(now) and now >= 0)
    return float(now)


def _regular(info, *, maximum):
    require(stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not getattr(info, 'st_file_attributes', 0) & 0x400
            and info.st_nlink == 1 and 0 < info.st_size <= maximum)
    if hasattr(os, 'getuid'):
        require(info.st_uid == os.getuid() and not stat.S_IMODE(info.st_mode) & 0o077)


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _directory(value, *, create=False, private=True):
    path = Path(value).absolute()
    require('..' not in path.parts)
    for part in reversed((path, *path.parents)):
        try:
            info = part.lstat()
        except FileNotFoundError:
            require(create and part == path)
            path.mkdir(mode=0o700)
            info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                and not getattr(info, 'st_file_attributes', 0) & 0x400)
    if hasattr(os, 'getuid'):
        info = path.lstat()
        require(info.st_uid == os.getuid()
                and not stat.S_IMODE(info.st_mode) & (0o077 if private else 0o022))
    return path


def _voice_file(raw, chat_id, message_id, media_dir, kind='voice'):
    require(type(raw) is str and len(raw) <= 4096)
    path = Path(raw)
    require(kind in ('voice', 'video_note', 'video'))
    extension = '.ogg' if kind == 'voice' else '.mp4'
    require('..' not in path.parts and path.name == f'{chat_id}_{message_id}{extension}')
    path = path.absolute()
    base = _directory(media_dir)
    # samefile permits Windows 8.3 aliases without resolving away reparse points.
    parent = _directory(path.parent)
    require(parent.samefile(base))
    info = path.lstat()
    _regular(info, maximum=MAX_VOICE_BYTES)
    return path, _signature(info)


def _schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS voice_archive_retention (
        business_connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL, message_row_id INTEGER NOT NULL,
        media_path TEXT NOT NULL, file_dev TEXT NOT NULL, file_ino TEXT NOT NULL,
        file_size INTEGER NOT NULL, file_mtime_ns INTEGER NOT NULL,
        created_at REAL NOT NULL, last_checked REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (business_connection_id, chat_id, message_id))''')
    db.execute('CREATE INDEX IF NOT EXISTS voice_archive_retention_created ON voice_archive_retention(created_at)')


@contextmanager
def _transaction(connect):
    with closing(connect()) as db:
        require(isinstance(db, sqlite3.Connection) and not db.in_transaction
                and getattr(db, 'autocommit', sqlite3.LEGACY_TRANSACTION_CONTROL)
                == sqlite3.LEGACY_TRANSACTION_CONTROL)
        db.row_factory = sqlite3.Row
        db.execute('BEGIN IMMEDIATE')
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise


def register_new_voice_archive(connection_id, chat_id, message_id, *, connect, media_dir, now):
    """Call only after this process attached a NEW archive; never scan old rows."""
    try:
        key = _identity(connection_id, chat_id, message_id)
        now = _instant(now)
        with _transaction(connect) as db:
            row = db.execute('''SELECT id, media_type, media_path FROM messages
                WHERE business_connection_id=? AND chat_id=? AND message_id=?''', key).fetchone()
            require(row is not None and row['media_type'] in ('voice', 'video_note', 'video'))
            _, signature = _voice_file(row['media_path'], chat_id, message_id, media_dir, row['media_type'])
            _schema(db)
            cursor = db.execute('''INSERT OR IGNORE INTO voice_archive_retention
                (business_connection_id,chat_id,message_id,message_row_id,media_path,
                 file_dev,file_ino,file_size,file_mtime_ns,created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                (*key, row['id'], row['media_path'], hex(signature[0]), hex(signature[1]),
                 signature[2], signature[3], now))
            return 'registered' if cursor.rowcount == 1 else 'already_registered'
    except Exception:
        return 'retention_unavailable'


def _unlink_verified(path, signature, media_dir):
    """Linux descriptor-relative unlink. Unsupported hosts keep the raw archive."""
    require(os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd
            and os.unlink in os.supports_dir_fd and hasattr(os, 'O_NOFOLLOW')
            and hasattr(os, 'O_DIRECTORY'))
    base = _directory(media_dir)
    require(_directory(path.parent).samefile(base))
    directory = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        require(_signature(os.fstat(directory))[:2] == _signature(base.lstat())[:2])
        info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        _regular(info, maximum=MAX_VOICE_BYTES)
        require(_signature(info) == signature)
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        try:
            require(_signature(os.fstat(descriptor)) == signature)
            info = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            _regular(info, maximum=MAX_VOICE_BYTES)
            require(_signature(info) == signature)
            # The directory is owned/private. No user-supplied subpath or follow.
            os.unlink(path.name, dir_fd=directory)
        finally:
            os.close(descriptor)
    finally:
        os.close(directory)


def _discard(key, *, connect, media_dir, require_transcript, expired_before=None):
    with _transaction(connect) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_archive_retention'").fetchone()
        if not table:
            return 'not_tracked'
        marker = db.execute('''SELECT * FROM voice_archive_retention
            WHERE business_connection_id=? AND chat_id=? AND message_id=?''', key).fetchone()
        if marker is None:
            return 'not_tracked'
        if expired_before is not None:
            require(marker['created_at'] <= expired_before)
        row = db.execute('''SELECT id, media_type, media_path FROM messages
            WHERE business_connection_id=? AND chat_id=? AND message_id=?''', key).fetchone()
        require(row is not None and row['id'] == marker['message_row_id']
                and row['media_type'] in ('voice', 'video_note', 'video') and row['media_path'] == marker['media_path'])
        if require_transcript:
            transcript = db.execute('''SELECT transcript FROM voice_transcripts
                WHERE business_connection_id=? AND chat_id=? AND message_id=?''', key).fetchone()
            require(transcript is not None and type(transcript[0]) is str
                    and 0 < len(transcript[0].strip()) <= 12000)
            transcript[0].encode('utf-8', errors='strict')
        path, signature = _voice_file(row['media_path'], key[1], key[2], media_dir, row['media_type'])
        expected = (int(marker['file_dev'], 16), int(marker['file_ino'], 16),
                    marker['file_size'], marker['file_mtime_ns'])
        require(signature == expected)
        _unlink_verified(path, signature, media_dir)
        cursor = db.execute('''UPDATE messages SET media_path=NULL WHERE id=?
            AND business_connection_id=? AND chat_id=? AND message_id=?
            AND media_type IN ('voice','video_note','video') AND media_path=?''', (row['id'], *key, marker['media_path']))
        require(cursor.rowcount == 1)
        db.execute('''DELETE FROM voice_archive_retention
            WHERE business_connection_id=? AND chat_id=? AND message_id=?''', key)
        return 'discarded'


def discard_transcribed_voice(connection_id, chat_id, message_id, *, connect, media_dir):
    try:
        key = _identity(connection_id, chat_id, message_id)
        return _discard(key, connect=connect, media_dir=media_dir, require_transcript=True)
    except Exception:
        return 'retention_unavailable'


def discard_failed_speech_archive(connection_id, chat_id, message_id, *, connect, media_dir):
    """After a processing worker has *finished* with failure, discard its raw.

    The caller must never invoke this while a download/decoder/ASR task remains
    active. Same exact tracked-file checks as successful cleanup apply; no path,
    historical sweep, attempt refund or false successful transcript is created.
    """
    try:
        key = _identity(connection_id, chat_id, message_id)
        return _discard(key, connect=connect, media_dir=media_dir, require_transcript=False)
    except Exception:
        return 'retention_unavailable'


def prune_expired_voice_archives(*, connect, media_dir, now, limit=MAX_PRUNE_FILES):
    """At most eight marked, exact files; no glob or historical archive sweep."""
    discarded = 0
    try:
        now = _instant(now)
        require(type(limit) is int and 1 <= limit <= MAX_PRUNE_FILES)
        with closing(connect()) as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='voice_archive_retention'").fetchone()
            if not table:
                return {'status': 'complete', 'discarded': 0, 'unavailable': 0}
            rows = db.execute('''SELECT business_connection_id, chat_id, message_id
                FROM voice_archive_retention WHERE created_at <= ? ORDER BY last_checked, created_at,
                business_connection_id, chat_id, message_id LIMIT ?''',
                (now - VOICE_RETENTION_SECONDS, limit)).fetchall()
        unavailable = 0
        for row in rows:
            try:
                with _transaction(connect) as db:
                    db.execute('''UPDATE voice_archive_retention SET last_checked=?
                        WHERE business_connection_id=? AND chat_id=? AND message_id=?''', (now, *row))
                result = _discard(_identity(*row), connect=connect, media_dir=media_dir,
                                  require_transcript=False, expired_before=now - VOICE_RETENTION_SECONDS)
                discarded += result == 'discarded'
                unavailable += result not in ('discarded', 'not_tracked')
            except Exception:
                unavailable += 1
        return {'status': 'complete' if not unavailable else 'retention_unavailable',
                'discarded': discarded, 'unavailable': unavailable}
    except Exception:
        return {'status': 'retention_unavailable', 'discarded': discarded, 'unavailable': 1}


def _text(value, maximum=32000):
    require(type(value) is str and len(value) <= maximum and '\x00' not in value)
    value.encode('utf-8', errors='strict')
    return value


class _TextBuffer:
    def __init__(self):
        self.parts = []
        self.size = 0

    def add(self, value):
        data = _text(value, MAX_EXPORT_BYTES).encode('utf-8')
        if self.size + len(data) > MAX_EXPORT_BYTES:
            raise TextArchiveRejected('text_export_too_large')
        self.parts.append(data)
        self.size += len(data)

    def bytes(self):
        return b''.join(self.parts)


def _snapshot_text(snapshot, target):
    key = snapshot.key
    require(type(key.owner_id) is int and 0 < key.owner_id < 2**63)
    _identity(key.connection_id, key.chat_id, 1)
    require(type(snapshot.revision) is int and snapshot.revision >= 0
            and type(snapshot.global_revision) is int and snapshot.global_revision >= 0)
    target.add('Telegram Secretary — сохранённый текст диалога\n'
               'Экспорт локального архива; это не полная история Telegram.\n\n')
    target.add('Диалог: ' + _text(snapshot.label, 200) + '\n')
    target.add('Снимок памяти: ' + str(snapshot.revision) + '\n\n')
    target.add('Краткая память (сжатое описание, не дословный архив):\n'
               + (_text(snapshot.summary, 12000) or '(пока отсутствует)') + '\n\n')
    for label, entries, maximum in (('Начальная сохранённая история', snapshot.initial, 200),
                                    ('Последние записи памяти', snapshot.recent, 100)):
        require(type(entries) in (tuple, list) and len(entries) <= maximum)
        target.add(label + ':\n')
        for entry in entries:
            require(type(entry.sequence) is int and entry.sequence >= 0
                    and type(entry.message_id) is int and entry.message_id > 0
                    and entry.role in ('human', 'owner', 'assistant') and type(entry.voice) is bool)
            role = {'human': 'Собеседник', 'owner': 'Владелец', 'assistant': 'Бот'}[entry.role]
            origin = ' · голосовое, расшифровка' if entry.voice else ''
            target.add(f'[{entry.message_id}] {role}{origin}\n' + _text(entry.text, 12000) + '\n\n')


def _archive_text(snapshot, target, connect, guard):
    target.add('Сохранённые сообщения и полные расшифровки этого диалога:\n')
    with closing(connect()) as db:
        require(isinstance(db, sqlite3.Connection) and not db.in_transaction)
        # This connection is disposable and used solely for a coherent SELECT snapshot.
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        from storage import image_archive_sql
        image, joined, args = image_archive_sql(db, snapshot.key.owner_id)
        cursor = db.execute(f'''SELECT m.message_id, m.sender_id, m.received_at,
            m.deleted, m.media_type,
            length(CAST(COALESCE(m.original_text,'') AS BLOB)),
            length(CAST(COALESCE(m.current_text,'') AS BLOB)),
            length(CAST(COALESCE(v.transcript,'') AS BLOB)),
            CASE WHEN length(CAST(COALESCE(m.original_text,'') AS BLOB)) <= 65536
                THEN COALESCE(m.original_text,'') ELSE NULL END,
            CASE WHEN length(CAST(COALESCE(m.current_text,'') AS BLOB)) <= 65536
                THEN COALESCE(m.current_text,'') ELSE NULL END,
            CASE WHEN length(CAST(COALESCE(v.transcript,'') AS BLOB)) <= 65536
                THEN COALESCE(v.transcript,'') ELSE NULL END,
            {image} AS image_text
            FROM messages AS m LEFT JOIN voice_transcripts AS v
              ON v.business_connection_id=m.business_connection_id
                AND v.chat_id=m.chat_id AND v.message_id=m.message_id
            {joined} WHERE m.business_connection_id=? AND m.chat_id=?
            ORDER BY m.message_id, m.id LIMIT ?''',
            (*args, snapshot.key.connection_id, snapshot.key.chat_id, MAX_EXPORT_ROWS + 1))
        count = 0
        for row in cursor:
            require(guard() is True)
            count += 1
            if count > MAX_EXPORT_ROWS or any(size > 65536 for size in row[5:8]):
                raise TextArchiveRejected('text_export_too_large')
            message_id, sender, received, deleted, kind = row[:5]
            original, current, transcript, image_text = row[8:]
            if image_text is not None and (type(image_text) is not str or len(image_text) > 3500):
                raise TextArchiveRejected('text_export_too_large')
            require(type(message_id) is int and message_id > 0 and deleted in (0, 1)
                    and (kind is None or type(kind) is str))
            role = 'Владелец' if sender == snapshot.key.owner_id else 'Собеседник'
            origin = {'voice': ' · голосовое', 'video_note': ' · видеокружок', 'video': ' · видео, аудиодорожка', 'photo': ' · фотография'}.get(kind, '')
            deletion = ' · удалено в Telegram' if deleted else ''
            target.add(f'[{message_id}] {role}{origin}{deletion} · ' + _text(received, 64) + '\n')
            if original != current:
                target.add('Первоначальный текст:\n' + _text(original) + '\nТекущий текст:\n')
            target.add((_text(current) or '(нет текстового сообщения)') + '\n')
            if transcript:
                source_label = {'video_note':'Видеокружок','video':'Видео, аудиодорожка'}.get(kind,'Голосовое')
                target.add(source_label + ' — полная сохранённая расшифровка:\n' + _text(transcript, 12000) + '\n')
            elif kind in ('voice', 'video_note', 'video'):
                source_label = {'video_note':'Видеокружок','video':'Видео, аудиодорожка'}.get(kind,'Голосовое')
                target.add(source_label + ' — расшифровка не сохранена.\n')
            if image_text:
                target.add('Фотография — автоматическое описание и распознанный текст:\n' + _text(image_text, 3500) + '\n')
            elif kind == 'photo':
                target.add('Фотография — актуальное описание не сохранено.\n')
            target.add('\n')
        db.rollback()
    if not count:
        target.add('(сохранённых сообщений нет)\n')


@dataclass(frozen=True)
class TextExport:
    path: Path
    byte_count: int
    sha256: str
    _file_identity: tuple
    _directory_identity: tuple

    @contextmanager
    def open_verified(self):
        """Yield an immutable, bounded in-memory file; never expose a sender path."""
        try:
            require(re.fullmatch(r'dialog-[0-9a-f]{32}\.txt', self.path.name) is not None)
            directory = _directory(self.path.parent)
            require(_signature(directory.lstat())[:2] == self._directory_identity)
            info = self.path.lstat()
            _regular(info, maximum=MAX_EXPORT_BYTES)
            require(_signature(info) == self._file_identity and info.st_size == self.byte_count)
            fd = os.open(self.path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)
                         | getattr(os, 'O_BINARY', 0))
            with os.fdopen(fd, 'rb') as source:
                require(_signature(os.fstat(source.fileno())) == self._file_identity)
                info = self.path.lstat()
                _regular(info, maximum=MAX_EXPORT_BYTES)
                require(_signature(info) == self._file_identity)
                data = source.read(MAX_EXPORT_BYTES + 1)
                require(len(data) == self.byte_count and hashlib.sha256(data).hexdigest() == self.sha256)
        except Exception:
            raise TextArchiveRejected('text_archive_unavailable') from None
        with io.BytesIO(data) as content:
            yield content


def _build_dialog_export(snapshot, *, data_dir, owner_guard, connect=None):
    """A caller-authorized snapshot, optionally plus exact SQLite archive rows.

    Run in one bounded worker. owner_guard must be a thread-safe cancellation
    flag; the async caller rechecks real owner/connection/revisions before send.
    Successful published exports remain on the server. Only partials are removed.
    """
    temporary = None
    signature = None
    try:
        require(owner_guard() is True)
        buffer = _TextBuffer()
        _snapshot_text(snapshot, buffer)
        if connect is not None:
            _archive_text(snapshot, buffer, connect, owner_guard)
        else:
            buffer.add('SQL-архив в эту выгрузку не включён.\n')
        data = buffer.bytes()
        require(owner_guard() is True)
        # Existing DATA_DIR only. Never create parent folders or accept a filename.
        data_root = _directory(data_dir, private=False)
        directory = _directory(data_root / 'text_exports', create=True)
        directory_identity = _signature(directory.lstat())[:2]
        count = 0
        for entry in directory.iterdir():
            count += 1
            require(count < MAX_EXPORT_FILES)
            require(re.fullmatch(r'(?:dialog-[0-9a-f]{32}\.txt|\.dialog-[0-9a-f]{32}\.part)', entry.name) is not None)
            _regular(entry.lstat(), maximum=MAX_EXPORT_BYTES)
        stem = 'dialog-' + uuid.uuid4().hex
        temporary = directory / ('.' + stem + '.part')
        final = directory / (stem + '.txt')
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                     | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0), 0o600)
        signature = _signature(os.fstat(fd))
        try:
            file = os.fdopen(fd, 'wb')
        except BaseException:
            os.close(fd)
            raise
        with file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            signature = _signature(os.fstat(file.fileno()))
        require(owner_guard() is True)
        require(_signature(_directory(directory).lstat())[:2] == directory_identity)
        info = temporary.lstat()
        _regular(info, maximum=MAX_EXPORT_BYTES)
        require(_signature(info) == signature)
        os.link(temporary, final)
        temporary.unlink()
        temporary = None
        result = TextExport(final, len(data), hashlib.sha256(data).hexdigest(), signature,
                            directory_identity)
        require(owner_guard() is True)
        return result
    except TextArchiveRejected:
        raise
    except Exception:
        raise TextArchiveRejected('text_archive_unavailable') from None
    finally:
        if temporary is not None:
            try:
                info = temporary.lstat()
                if signature is not None and _signature(info)[:2] == signature[:2]:
                    temporary.unlink()
            except OSError:
                pass


def build_dialog_export(snapshot, *, data_dir, owner_guard, connect=None):
    """One export per process, no queue; the caller supplies fresh authorization."""
    require(_export_lock.acquire(blocking=False))
    try:
        return _build_dialog_export(snapshot, data_dir=data_dir, owner_guard=owner_guard,
                                    connect=connect)
    finally:
        _export_lock.release()
