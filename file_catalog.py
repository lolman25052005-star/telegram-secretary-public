"""Scoped Business attachment metadata; no files, network, AI or Telegram I/O.

Callers must first verify the current Business connection belongs to the owner.
The database enforces configured-owner identity and the exact live source row;
it cannot establish live Telegram connection rights. Never expose this trusted
adapter directly to a model or accept a connection inferred from message text.
Private owner uploads require their own future lane, not invented connections.
"""
from contextlib import closing
import re
import sqlite3
import unicodedata

MAX_FILE_BYTES = 20_000_000
MAX_FILENAME_CHARS = 160
MAX_EXTRACTED_CHARS = 12_000
MEDIA_TYPES = frozenset(('document', 'photo', 'voice', 'audio', 'video', 'video_note'))
_INITIALIZE = object()


class FileCatalogError(ValueError):
    """Fixed diagnostic codes, without source text, filenames, paths or SQL."""


def _require(condition, code='file_catalog_invalid'):
    if not condition:
        raise FileCatalogError(code)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _connection(value):
    _require(isinstance(value, str) and 0 < len(value) <= 512
             and value.isascii() and all(32 < ord(char) < 127 for char in value))
    return value


def _filename(value):
    if value is None:
        return 'Файл'
    _require(isinstance(value, str) and len(value) <= 1024)
    # Display metadata only; even this sanitized name is NEVER a filesystem path.
    value = unicodedata.normalize('NFC', value).replace('\\', '/').rsplit('/', 1)[-1]
    value = ''.join(char for char in value if unicodedata.category(char) not in {'Cc', 'Cf', 'Cs'})
    return (' '.join(value.split()).strip(' .')[:MAX_FILENAME_CHARS] or 'Файл')


def normalize_exact_filename(value):
    """Validate a literal filename without silently changing its identity.

    Unlike display sanitization, exact lookup may not strip a path, controls,
    whitespace, or a truncated suffix and accidentally select another file.
    Case folding is left to callers; NFC is the only spelling normalization.
    """
    _require(isinstance(value, str) and 0 < len(value) <= MAX_FILENAME_CHARS)
    value = unicodedata.normalize('NFC', value)
    _require(0 < len(value) <= MAX_FILENAME_CHARS and value not in {'.', '..'}
        and '/' not in value and '\\' not in value
        and all(unicodedata.category(char) not in {'Cc', 'Cf', 'Cs'} for char in value)
        and value == ' '.join(value.split()).strip(' .'))
    return value


def _mime(value):
    if value is None:
        return 'application/octet-stream'
    _require(isinstance(value, str) and len(value) <= 127)
    value = value.lower().strip()
    _require(re.fullmatch(r'[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*', value) is not None)
    return value


def _plain(value, maximum, *, empty=False):
    _require(isinstance(value, str) and len(value) <= maximum
        and all(unicodedata.category(char) != 'Cs'
                and (ord(char) >= 32 or char in '\n\t\r') for char in value))
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    _require(bool(value) or empty)
    return value


def _like(value):
    return '%' + value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


class FileCatalog:
    """One connection per transaction, supplied by the existing storage adapter.

    register returns asset_id. search returns metadata only. get returns detail
    including source_revision; pass that captured revision in set_extraction's
    result={'text': ..., 'source_revision': ..., 'truncated': bool(optional)}.
    Source edits permanently mark this attachment stale; a fresh Telegram
    message is required for re-reading until explicit revalidation is added.
    Duplicate registration cannot revive an edited/deleted source.
    """
    def __init__(self, connect):
        _require(callable(connect))
        self.connect = connect

    @staticmethod
    def _schema(db):
        db.execute('''CREATE TABLE IF NOT EXISTS file_catalog_assets (
            asset_id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL,
            chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            source_row_id INTEGER NOT NULL, source_sender_id INTEGER NOT NULL,
            filename TEXT NOT NULL, filename_fold TEXT NOT NULL,
            mime_type TEXT NOT NULL, declared_bytes INTEGER NOT NULL,
            media_type TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'registered'
                CHECK(status IN ('registered','extracted','stale','deleted')),
            revision INTEGER NOT NULL DEFAULT 0, source_revision INTEGER NOT NULL DEFAULT 0,
            extracted_text TEXT, extracted_fold TEXT, content_sha256 TEXT,
            truncated INTEGER NOT NULL DEFAULT 0,
            UNIQUE(owner_id,connection_id,chat_id,message_id))''')
        db.execute('''CREATE INDEX IF NOT EXISTS file_catalog_scope
            ON file_catalog_assets(owner_id,connection_id,chat_id,asset_id)''')
        db.execute('''CREATE INDEX IF NOT EXISTS file_catalog_exact_name
            ON file_catalog_assets(owner_id,filename_fold,asset_id)''')
        # A content hash misses edit-to-same-value and edit/restore (ABA). These
        # triggers invalidate inside the source write's transaction, even when an
        # older runtime performs it. They never modify the messages themselves.
        db.execute('''CREATE TRIGGER IF NOT EXISTS file_catalog_caption_changed
            AFTER UPDATE OF original_text,current_text ON messages BEGIN
                UPDATE file_catalog_assets SET status='stale', revision=revision+1,
                    source_revision=source_revision+1, extracted_text=NULL,
                    extracted_fold=NULL,content_sha256=NULL,truncated=0
                WHERE source_row_id=OLD.id;
            END''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS file_catalog_source_changed
            AFTER UPDATE OF id,business_connection_id,chat_id,message_id,sender_id,
                media_type,media_path,received_at,deleted ON messages
            WHEN NEW.id IS NOT OLD.id OR NEW.business_connection_id IS NOT OLD.business_connection_id
                OR NEW.chat_id IS NOT OLD.chat_id OR NEW.message_id IS NOT OLD.message_id
                OR NEW.sender_id IS NOT OLD.sender_id OR NEW.media_type IS NOT OLD.media_type
                OR NEW.received_at IS NOT OLD.received_at OR NEW.deleted IS NOT OLD.deleted
                OR (NEW.media_path IS NOT OLD.media_path AND NOT (
                    OLD.media_path IS NULL AND NEW.media_path IS NOT NULL))
            BEGIN
                UPDATE file_catalog_assets SET status=CASE WHEN NEW.deleted=0 THEN 'stale' ELSE 'deleted' END,
                    revision=revision+1,source_revision=source_revision+1,
                    extracted_text=NULL,extracted_fold=NULL,content_sha256=NULL,truncated=0
                WHERE source_row_id=OLD.id;
            END''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS file_catalog_source_deleted
            AFTER DELETE ON messages BEGIN
                UPDATE file_catalog_assets SET status='deleted',revision=revision+1,
                    source_revision=source_revision+1,extracted_text=NULL,
                    extracted_fold=NULL,content_sha256=NULL,truncated=0
                WHERE source_row_id=OLD.id;
            END''')

    @staticmethod
    def _authorize(db, owner_id):
        _require(_positive(owner_id), 'file_catalog_owner_denied')
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        _require(row is not None and row[0] == str(owner_id), 'file_catalog_owner_denied')

    def _run(self, owner_id, callback, *, write=False):
        try:
            with closing(self.connect()) as db:
                db.row_factory = sqlite3.Row
                db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
                try:
                    if owner_id is not _INITIALIZE:
                        self._authorize(db, owner_id)
                    result = callback(db)
                    if owner_id is not _INITIALIZE:
                        self._authorize(db, owner_id)
                    db.commit()
                    return result
                except BaseException:
                    db.rollback()
                    raise
        except FileCatalogError:
            raise
        except Exception:
            raise FileCatalogError('file_catalog_unavailable') from None

    def initialize(self):
        """Add tables/triggers after existing storage initialization; no data import."""
        self._run(_INITIALIZE, self._schema, write=True)

    # All visibility predicates are applied in SQL, before LIMIT or text search.
    _LIVE = '''FROM file_catalog_assets a JOIN messages m ON m.id=a.source_row_id
        AND m.business_connection_id=a.connection_id AND m.chat_id=a.chat_id
        AND m.message_id=a.message_id AND m.media_type=a.media_type
        AND m.sender_id=a.source_sender_id AND m.sender_id IN (a.owner_id,a.chat_id)
        WHERE a.owner_id=? AND m.deleted=0 AND a.status!='deleted' '''

    @staticmethod
    def _metadata(row, *, detail=False):
        result = {key: row[key] for key in ('asset_id','filename','mime_type','declared_bytes',
                                             'media_type','status','revision')}
        result['archived'] = bool(row['archived'])
        if detail:
            result.update({key: row[key] for key in ('owner_id','connection_id','chat_id',
                'message_id','source_revision','content_sha256')})
            result['extracted_text'] = row['extracted_text'] if row['status'] == 'extracted' else None
            result['truncated'] = bool(row['truncated']) if row['status'] == 'extracted' else False
        return result

    def register(self, *, owner_id, connection_id, chat_id, message_id, filename,
                 mime_type, declared_bytes, media_type='document'):
        _connection(connection_id)
        _require(_positive(chat_id) and _positive(message_id)
            and type(declared_bytes) is int and 0 < declared_bytes <= MAX_FILE_BYTES
            and isinstance(media_type, str) and media_type in MEDIA_TYPES)
        filename, mime_type = _filename(filename), _mime(mime_type)
        def register(db):
            source = db.execute('''SELECT id,sender_id FROM messages
                WHERE business_connection_id=? AND chat_id=? AND message_id=?
                  AND media_type=? AND deleted=0 AND sender_id IN (?,?)''',
                (connection_id,chat_id,message_id,media_type,owner_id,chat_id)).fetchone()
            _require(source is not None, 'file_catalog_source_denied')
            values = (source['id'],source['sender_id'],filename,mime_type,declared_bytes,media_type)
            prior = db.execute('''SELECT * FROM file_catalog_assets
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?''',
                (owner_id,connection_id,chat_id,message_id)).fetchone()
            if prior is not None:
                _require(tuple(prior[key] for key in ('source_row_id','source_sender_id','filename',
                    'mime_type','declared_bytes','media_type')) == values, 'file_catalog_conflict')
                return prior['asset_id']
            cursor = db.execute('''INSERT INTO file_catalog_assets
                (owner_id,connection_id,chat_id,message_id,source_row_id,source_sender_id,
                 filename,filename_fold,mime_type,declared_bytes,media_type)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                (owner_id,connection_id,chat_id,message_id,source['id'],source['sender_id'],
                 filename,filename.casefold(),mime_type,declared_bytes,media_type))
            return cursor.lastrowid
        return self._run(owner_id, register, write=True)

    def search(self, owner_id, query='', *, connection_id=None, chat_id=None, limit=20, offset=0):
        query = _plain(query, 100, empty=True)
        _require(type(limit) is int and 1 <= limit <= 20
            and type(offset) is int and 0 <= offset <= 10000
            and (chat_id is None or _positive(chat_id)))
        if connection_id is not None:
            _connection(connection_id)
        # Chat IDs are meaningful only within their explicitly selected connection.
        _require(chat_id is None or connection_id is not None)
        def search(db):
            sql = 'SELECT a.*, (m.media_path IS NOT NULL) AS archived ' + self._LIVE
            args = [owner_id]
            if connection_id is not None:
                sql += ' AND a.connection_id=?'; args.append(connection_id)
            if chat_id is not None:
                sql += ' AND a.chat_id=?'; args.append(chat_id)
            if query:
                sql += " AND (a.filename_fold LIKE ? ESCAPE '\\' OR (a.status='extracted' AND a.extracted_fold LIKE ? ESCAPE '\\'))"
                folded = _like(unicodedata.normalize('NFC', query).casefold())
                args.extend((folded, folded))
            sql += ' ORDER BY a.asset_id DESC LIMIT ? OFFSET ?'
            args.extend((limit,offset))
            return [self._metadata(row) for row in db.execute(sql,args).fetchall()]
        return self._run(owner_id, search)

    def get(self, owner_id, asset_id):
        _require(_positive(asset_id))
        def get(db):
            row = db.execute('SELECT a.*, (m.media_path IS NOT NULL) AS archived '
                + self._LIVE + ' AND a.asset_id=?', (owner_id,asset_id)).fetchone()
            return self._metadata(row, detail=True) if row is not None else None
        return self._run(owner_id, get)

    def message_document(self, owner_id, connection_id, chat_id, message_id):
        """Resolve only the addressed live document of this private conversation."""
        _connection(connection_id)
        _require(_positive(chat_id) and _positive(message_id))
        def read(db):
            row = db.execute('SELECT a.*, (m.media_path IS NOT NULL) AS archived ' + self._LIVE +
                " AND a.connection_id=? AND a.chat_id=? AND a.message_id=? AND a.media_type='document' "
                "AND a.status='extracted' AND m.media_path IS NOT NULL",
                (owner_id,connection_id,chat_id,message_id)).fetchone()
            return self._metadata(row,detail=True) if row is not None else None
        return self._run(owner_id,read)

    def find_exact(self, owner_id, filename, *, connection_id=None, chat_id=None):
        """Return at most two live detail cards; two means ambiguous, not newest.

        This trusted adapter does not grant delivery authority. Its caller must
        verify live connection rights and revalidate the captured asset/revision
        before reading or sending. Legacy entries use their stored display name;
        the original unretained Telegram filename is not reconstructed.
        """
        filename = normalize_exact_filename(filename)
        _require(chat_id is None or _positive(chat_id))
        if connection_id is not None:
            _connection(connection_id)
        _require(chat_id is None or connection_id is not None)
        def find(db):
            sql = 'SELECT a.*, (m.media_path IS NOT NULL) AS archived ' + self._LIVE
            args = [owner_id]
            if connection_id is not None:
                sql += ' AND a.connection_id=?'; args.append(connection_id)
            if chat_id is not None:
                sql += ' AND a.chat_id=?'; args.append(chat_id)
            sql += ' AND a.filename_fold=? ORDER BY a.asset_id DESC LIMIT 2'
            args.append(filename.casefold())
            return [self._metadata(row, detail=True) for row in db.execute(sql, args).fetchall()]
        return self._run(owner_id, find)

    def set_extraction(self, owner_id, asset_id, result, content_sha256):
        _require(_positive(asset_id) and type(result) is dict
            and {'text','source_revision'} <= set(result)
            and set(result) <= {'text','source_revision','truncated'}
            and type(result['source_revision']) is int and result['source_revision'] >= 0
            and type(result.get('truncated', False)) is bool
            and isinstance(content_sha256, str)
            and re.fullmatch('[0-9a-f]{64}',content_sha256) is not None)
        text = _plain(result['text'], MAX_EXTRACTED_CHARS)
        truncated = int(result.get('truncated',False))
        def save(db):
            row = db.execute('SELECT a.*, (m.media_path IS NOT NULL) AS archived '
                + self._LIVE + ' AND a.asset_id=?', (owner_id,asset_id)).fetchone()
            _require(row is not None and row['archived'] and row['status'] in {'registered','extracted'}
                and row['source_revision'] == result['source_revision'], 'file_catalog_stale')
            if row['status'] == 'extracted':
                _require((row['extracted_text'],row['truncated'],row['content_sha256'])
                    == (text,truncated,content_sha256), 'file_catalog_conflict')
                return False
            db.execute('''UPDATE file_catalog_assets SET extracted_text=?,extracted_fold=?,
                content_sha256=?,truncated=?,status='extracted',revision=revision+1
                WHERE asset_id=? AND owner_id=?''',
                (text,unicodedata.normalize('NFC',text).casefold(),content_sha256,truncated,asset_id,owner_id))
            return True
        return self._run(owner_id, save, write=True)
