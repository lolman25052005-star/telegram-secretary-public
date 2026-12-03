"""Scoped opt-in and one-shot Business speech delivery; no network or replay."""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import time
import uuid

LABEL = 'Синтетический голос ИИ'
MAX_CAPTION = 1024
BODY_TTL = 3600


class BusinessSpeechError(ValueError):
    def __init__(self, code='business_speech_unavailable'):
        self.code = code if code in {'business_speech_stale','business_speech_invalid',
            'business_speech_unavailable','business_speech_unauthorized'} else 'business_speech_unavailable'
        super().__init__(self.code)


def require(value, code='business_speech_invalid'):
    if not value: raise BusinessSpeechError(code)


def scope(key):
    require(type(key.owner_id) is int and 0<key.owner_id<2**63 and type(key.chat_id) is int
        and 0<key.chat_id<2**63 and isinstance(key.connection_id,str) and 0<len(key.connection_id)<=256)
    return key.owner_id,key.connection_id,key.chat_id


def caption(text):
    require(isinstance(text,str) and bool(text.strip()))
    value=text+'\n\n'+LABEL
    try: size=len(value.encode('utf-16-le'))//2
    except UnicodeError: raise BusinessSpeechError('business_speech_invalid') from None
    return value if size<=MAX_CAPTION else None


def answer_identity(key, message_ids):
    require(isinstance(message_ids,(tuple,list)) and 1<=len(message_ids)<=100
        and all(type(i) is int and 0<i<2**63 for i in message_ids)
        and len(set(message_ids))==len(message_ids))
    raw=json.dumps([*scope(key),list(message_ids)],ensure_ascii=False,separators=(',',':'))
    return 'business_'+hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class VoicePreference:
    key: object
    revision: int
    enabled: bool


@dataclass(frozen=True)
class VoiceDelivery:
    key: object
    answer_id: str
    attempt: str
    preference: VoicePreference
    text_sha256: str
    policy_token: str


class BusinessSpeechStore:
    def __init__(self, connect=None, *, clock=time.time):
        if connect is None:
            import storage
            connect=lambda:sqlite3.connect(storage.DB_PATH,timeout=2)
        self.connect=connect;self.clock=clock

    @staticmethod
    def schema(db):
        db.execute('''CREATE TABLE IF NOT EXISTS business_speech_preferences (
            owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,
            revision INTEGER NOT NULL,enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
            PRIMARY KEY(owner_id,connection_id,chat_id))''')
        db.execute('''CREATE TABLE IF NOT EXISTS business_speech_deliveries (
            owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,
            answer_id TEXT NOT NULL,attempt TEXT NOT NULL,preference_revision INTEGER NOT NULL,
            policy_token TEXT NOT NULL,text_sha256 TEXT NOT NULL,body TEXT NOT NULL,
            state TEXT NOT NULL,format TEXT NOT NULL,created_at REAL NOT NULL,
            updated_at REAL NOT NULL,message_id INTEGER,
            PRIMARY KEY(owner_id,answer_id))''')
        db.execute('''CREATE INDEX IF NOT EXISTS business_speech_dialog
            ON business_speech_deliveries(owner_id,connection_id,chat_id,state)''')
        # Clear ephemeral bodies in the source mutation transaction. Tombstones
        # and the separate paid speech ledger deliberately survive every clear.
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        scoped='owner_id={r}.owner_id AND connection_id={r}.connection_id AND chat_id={r}.chat_id'
        events=[('dialog_memory','UPDATE OF excluded,control_revision','NEW',scoped),
            ('dialog_memory','DELETE','OLD',scoped),
            ('memory_archive_fences','INSERT','NEW',scoped),('memory_archive_fences','UPDATE','NEW',scoped),
            ('privacy_policy','UPDATE','NEW','owner_id={r}.owner_id'),
            ('privacy_recipients','UPDATE','NEW',scoped),('privacy_recipients','DELETE','OLD',scoped),
            ('personalization_policy','UPDATE','NEW',scoped),
            ('personalization_global','UPDATE','NEW','owner_id={r}.owner_id'),
            ('contact_directory_policy','UPDATE','NEW','owner_id={r}.owner_id'),
            ('business_speech_preferences','UPDATE','NEW',scoped),
            ('settings','UPDATE','NEW','1=1'),
            ('messages','INSERT','NEW','connection_id={r}.business_connection_id AND chat_id={r}.chat_id'),
            ('messages','UPDATE','OLD','connection_id={r}.business_connection_id AND chat_id={r}.chat_id'),
            ('messages','DELETE','OLD','connection_id={r}.business_connection_id AND chat_id={r}.chat_id')]
        for index,(name,event,row,where) in enumerate(events):
            if name in tables:
                condition="WHEN NEW.key IN ('owner_user_id','auto_reply_enabled')" if name=='settings' else ''
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS business_speech_clear_{index}
                    AFTER {event} ON {name} {condition} BEGIN
                    UPDATE business_speech_deliveries SET body='',state='cancelled'
                    WHERE state='prepared' AND {where.format(r=row)}; END''')

    def _run(self,key,operation):
        scope(key)
        try:
            with closing(self.connect()) as db,db:
                db.row_factory=sqlite3.Row
                db.execute('BEGIN IMMEDIATE');self.schema(db)
                owner=db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                require(owner and owner[0]==str(key.owner_id),'business_speech_unauthorized')
                row=db.execute('SELECT excluded FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?',scope(key)).fetchone()
                require(row is not None,'business_speech_unauthorized')
                return operation(db)
        except (sqlite3.Error,OSError):raise BusinessSpeechError() from None

    @staticmethod
    def _preference(db,key):
        row=db.execute('SELECT revision,enabled FROM business_speech_preferences WHERE owner_id=? AND connection_id=? AND chat_id=?',scope(key)).fetchone()
        return VoicePreference(key,row[0] if row else 0,bool(row[1]) if row else False)

    def preference(self,key):return self._run(key,lambda db:self._preference(db,key))

    def configure(self,key,*,enabled,expected_revision):
        require(type(enabled) is bool and type(expected_revision) is int and expected_revision>=0)
        def change(db):
            before=self._preference(db,key)
            require(before.revision==expected_revision,'business_speech_stale')
            if before.enabled!=enabled:
                db.execute('''INSERT INTO business_speech_preferences VALUES(?,?,?,?,?)
                    ON CONFLICT(owner_id,connection_id,chat_id) DO UPDATE SET revision=excluded.revision,enabled=excluded.enabled''',
                    (*scope(key),before.revision+1,int(enabled)))
            return self._preference(db,key)
        return self._run(key,change)

    def prepare(self,key,message_ids,text,preference,policy_token):
        answer_id=answer_identity(key,message_ids)
        require(isinstance(preference,VoicePreference) and preference.key==key
            and isinstance(policy_token,str) and re.fullmatch('[a-f0-9]{64}',policy_token))
        require(caption(text) is not None)
        def insert(db):
            if db.execute('SELECT 1 FROM business_speech_deliveries WHERE owner_id=? AND answer_id=?',(key.owner_id,answer_id)).fetchone():
                return None  # No replay, even after restart or different text.
            require(self._preference(db,key)==preference and preference.enabled,'business_speech_stale')
            require(db.execute('SELECT excluded FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?',scope(key)).fetchone()[0]==0,'business_speech_stale')
            attempt=uuid.uuid4().hex;fingerprint=hashlib.sha256(text.encode()).hexdigest();now=self.clock()
            db.execute('INSERT INTO business_speech_deliveries VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
                (*scope(key),answer_id,attempt,preference.revision,policy_token,fingerprint,text,'prepared','',now,now))
            return VoiceDelivery(key,answer_id,attempt,preference,fingerprint,policy_token)
        return self._run(key,insert)

    def exists(self,key,message_ids):
        answer_id=answer_identity(key,message_ids)
        return self._run(key,lambda db:bool(db.execute('SELECT 1 FROM business_speech_deliveries WHERE owner_id=? AND answer_id=?',(key.owner_id,answer_id)).fetchone()))

    def _body(self,db,lease):
        row=db.execute('SELECT * FROM business_speech_deliveries WHERE owner_id=? AND answer_id=?',(lease.key.owner_id,lease.answer_id)).fetchone()
        require(row is not None and row['attempt']==lease.attempt and row['state']=='prepared'
            and row['created_at']>self.clock()-BODY_TTL and row['policy_token']==lease.policy_token
            and row['text_sha256']==lease.text_sha256 and row['body']
            and hashlib.sha256(row['body'].encode()).hexdigest()==lease.text_sha256
            and self._preference(db,lease.key)==lease.preference and lease.preference.enabled,'business_speech_stale')
        require(db.execute('SELECT excluded FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?',scope(lease.key)).fetchone()[0]==0,'business_speech_stale')
        return row['body']

    def body(self,lease):return self._run(lease.key,lambda db:self._body(db,lease))

    def current(self,lease):
        try:return bool(self.body(lease))
        except BusinessSpeechError:return False

    def claim_send(self,lease,format):
        require(format in {'voice','text'})
        def claim(db):
            text=self._body(db,lease)
            changed=db.execute("UPDATE business_speech_deliveries SET state='send_started',format=?,body='',updated_at=? WHERE owner_id=? AND answer_id=? AND attempt=? AND state='prepared'",
                (format,self.clock(),lease.key.owner_id,lease.answer_id,lease.attempt))
            require(changed.rowcount==1,'business_speech_stale')
            return text
        return self._run(lease.key,claim)

    def finish(self,lease,message_id=None):
        valid=type(message_id) is int and 0<message_id<2**63
        def finish(db):
            db.execute("UPDATE business_speech_deliveries SET state=?,body='',updated_at=?,message_id=? WHERE owner_id=? AND answer_id=? AND attempt=? AND state='send_started'",
                ('sent' if valid else 'send_uncertain',self.clock(),message_id if valid else None,lease.key.owner_id,lease.answer_id,lease.attempt))
        return self._run(lease.key,finish)

    def cancel(self,lease):
        return self._run(lease.key,lambda db:db.execute("UPDATE business_speech_deliveries SET body='',state='cancelled',updated_at=? WHERE owner_id=? AND answer_id=? AND attempt=? AND state='prepared'",
            (self.clock(),lease.key.owner_id,lease.answer_id,lease.attempt)))

    def recover(self):
        """Startup only: discard bodies and close attempts, never retry work."""
        try:
            with closing(self.connect()) as db,db:
                self.schema(db)
                db.execute("UPDATE business_speech_deliveries SET body='',state=CASE WHEN state='send_started' THEN 'send_uncertain' ELSE 'cancelled' END WHERE state IN ('prepared','send_started')")
        except (sqlite3.Error,OSError):raise BusinessSpeechError() from None
