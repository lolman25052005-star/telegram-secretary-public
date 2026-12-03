"""Owner review of a peer's request, never an authority to search private files.

No source lookup occurs here. A request for a missing filename is recorded in
exactly the same way. The owner must explicitly select the file and recipient.
"""
from contextlib import closing
import hashlib
import sqlite3
import time

import storage
from dialog_memory import DialogKey
from miniapp_auth import MiniAppError

PEER_REPLY = 'Запрос на файл сохранён. Доступ и отправку подтвердит Виктор'
TTL = 86400


class FileRequestReviews:
    def __init__(self, connect=None, *, clock=time.time):
        self.connect = connect or (lambda: sqlite3.connect(storage.DB_PATH, timeout=2))
        self.clock = clock

    @staticmethod
    def _authorize(db, owner):
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if type(owner) is not int or row is None or row[0] != str(owner):
            raise MiniAppError('unauthorized', 401)

    @staticmethod
    def _exists(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE name='file_request_reviews'").fetchone() is not None

    @staticmethod
    def _epoch(db, key):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='personalization_policy'").fetchone():
            return 0
        row=db.execute('SELECT context_epoch FROM personalization_policy WHERE owner_id=? AND connection_id=? AND chat_id=?',
                       (key.owner_id,key.connection_id,key.chat_id)).fetchone()
        return row[0] if row else 0

    def create(self, key, message_id, filename, source, *, control_revision=0):
        if (not isinstance(key, DialogKey) or type(message_id) is not int or message_id <= 0
                or not isinstance(filename, str) or not 1 <= len(filename) <= 300
                or source not in {'all','telegram','gmail','drive'}):
            raise MiniAppError('invalid_request')
        review_id = hashlib.sha256(f'{key.owner_id}:{key.connection_id}:{key.chat_id}:{message_id}'.encode()).hexdigest()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE'); self._authorize(db, key.owner_id)
            db.execute('''CREATE TABLE IF NOT EXISTS file_request_reviews (
                review_id TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
                connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                filename TEXT NOT NULL, source TEXT NOT NULL, control_revision INTEGER NOT NULL,
                context_epoch INTEGER NOT NULL, created_at REAL NOT NULL, state TEXT NOT NULL, delivery TEXT)''')
            # Bound pending requests as well as peer admission. Tombstones remain
            # for 30 days and a repeated event cannot recreate a sent request.
            db.execute("DELETE FROM file_request_reviews WHERE created_at<?", (self.clock()-30*TTL,))
            if db.execute("SELECT count(*) FROM file_request_reviews WHERE owner_id=? AND state='pending' AND created_at>?",
                          (key.owner_id, self.clock()-TTL)).fetchone()[0] >= 100:
                raise MiniAppError('rate_limited', 429)
            db.execute('INSERT OR IGNORE INTO file_request_reviews VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)',
                (review_id,key.owner_id,key.connection_id,key.chat_id,message_id,filename,source,
                 control_revision,self._epoch(db,key),self.clock(),'pending'))
        return review_id

    def pending(self, owner):
        with closing(self.connect()) as db:
            self._authorize(db,owner)
            if not self._exists(db): return []
            db.row_factory=sqlite3.Row
            return [dict(row) for row in db.execute('''SELECT * FROM file_request_reviews
                WHERE owner_id=? AND state='pending' AND created_at>? ORDER BY created_at DESC LIMIT 100''',
                (owner,self.clock()-TTL))]

    def get(self, owner, review_id, *, delivery=None):
        with closing(self.connect()) as db:
            self._authorize(db,owner)
            if not self._exists(db): raise MiniAppError('stale',409)
            db.row_factory=sqlite3.Row
            row=db.execute('SELECT * FROM file_request_reviews WHERE owner_id=? AND review_id=?',
                           (owner,review_id)).fetchone()
            state='sending' if delivery is not None else 'pending'
            if (row is None or row['state']!=state or row['created_at']<=self.clock()-TTL
                    or delivery is not None and row['delivery']!=delivery):
                raise MiniAppError('stale',409)
            if self._epoch(db,DialogKey(owner,row['connection_id'],row['chat_id']))!=row['context_epoch']:
                raise MiniAppError('stale',409)
            message=db.execute('''SELECT current_text,deleted,sender_id FROM messages
                WHERE business_connection_id=? AND chat_id=? AND message_id=?''',
                (row['connection_id'],row['chat_id'],row['message_id'])).fetchone()
            from catalog_file_runtime import requested_catalog_file
            request=requested_catalog_file(message[0]) if message is not None and not message[1] else None
            if (request is None or message[2]!=row['chat_id'] or request.filename!=row['filename']
                    or request.source!=row['source']):
                raise MiniAppError('stale',409)
            return dict(row)

    def transition(self, owner, review_id, state, delivery=None):
        if state not in {'sending','rejected'}: raise MiniAppError('invalid_request')
        if state=='sending': self.get(owner,review_id)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE'); self._authorize(db,owner)
            if not self._exists(db) or db.execute('''UPDATE file_request_reviews SET state=?,delivery=?
                WHERE owner_id=? AND review_id=? AND state='pending' AND created_at>?''',
                (state,delivery,owner,review_id,self.clock()-TTL)).rowcount!=1:
                raise MiniAppError('stale',409)

    def finish(self, owner, review_id, delivery, state):
        if state not in {'sent','uncertain','cancelled'}: raise MiniAppError('invalid_request')
        with closing(self.connect()) as db, db:
            self._authorize(db,owner)
            db.execute('''UPDATE file_request_reviews SET state=? WHERE owner_id=? AND review_id=?
                AND state='sending' AND delivery=?''', (state,owner,review_id,delivery))


class FileRequestServiceMixin:
    def file_request_projection(self, identity, row):
        try: FileRequestReviews().get(identity.user_id,row['review_id'])
        except MiniAppError: return None
        key=DialogKey(identity.user_id,row['connection_id'],row['chat_id'])
        snap=self.dialogs.export_snapshot(key)
        if snap is None or snap.excluded or snap.control_revision!=row['control_revision']:
            return None
        return {'id':self.opaque(identity,'file_request',row['review_id']),
            'filename':row['filename'],'source':row['source'],'created_at':row['created_at'],
            'recipient_id':self.opaque(identity,'dialog',key),
            'recipient_name':getattr(snap,'confirmed_name','') or snap.label or 'Собеседник'}

    def file_requests(self, identity, selected=None):
        self.guard(identity)
        store=FileRequestReviews()
        if selected:
            row=store.get(identity.user_id,self.resolve(identity,'file_request',selected))
            result=self.file_request_projection(identity,row)
            if result is None: raise MiniAppError('stale',409)
            return result
        return [value for row in store.pending(identity.user_id)
                if (value:=self.file_request_projection(identity,row)) is not None]

    def file_request_binding(self, identity, payload, *, delivery=None):
        token=payload.get('review_id')
        if not token: return None
        review=self.resolve(identity,'file_request',token)
        row=FileRequestReviews().get(identity.user_id,review,delivery=delivery)
        key=DialogKey(identity.user_id,row['connection_id'],row['chat_id'])
        snap=self.dialogs.export_snapshot(key)
        if snap is None or snap.excluded or snap.control_revision!=row['control_revision']:
            raise MiniAppError('stale',409)
        # The browser preselects this recipient; the server independently binds
        # approval to the actual requested conversation.
        if key!=self.resolve(identity,'dialog',payload.get('recipient_id')):
            raise MiniAppError('stale',409)
        return review
