"""Private resumable text exports. Never a source for academic or AI retrieval."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from academic_knowledge import _regular

MAX_CHATS = 30
MAX_ROWS = 1_000_000
MAX_TEXT_BYTES = 512 * 1024 * 1024
PART_BYTES = 7 * 1024 * 1024
MAX_PARTS = 80
MAX_ARTIFACT_BYTES = 512 * 1024 * 1024
STORAGE_PAGE_SIZE = 20
SNAPSHOT_MIN_AGE = 86400


@dataclass(frozen=True)
class ExportCopy:
    job: str
    status: str
    bytes: int
    last_activity: float


class ExportError(ValueError):
    pass


def require(value, code='export_invalid'):
    if not value:
        raise ExportError(code)


def stable_id(value):
    return type(value) is int and value != 0 and -(2**63) < value < 2**63


def timestamp(value):
    require(isinstance(value, str) and len(value) <= 40)
    try:
        result = datetime.fromisoformat(value)
        require(result.tzinfo is not None)
        return result.astimezone(timezone.utc).timestamp()
    except (ValueError, OverflowError):
        raise ExportError('export_date_invalid') from None


class OwnerExportStore:
    """Separate owner-bound database, explicit selections, immutable export parts.

    Source messages and delivery attempts have different cursors. Uncertain sends
    never advance source collection or authorize automatic retransmission.
    """
    def __init__(self, path, *, owner_id, owner_guard, private_guard, clock=time.time,
                 max_rows=MAX_ROWS, max_text_bytes=MAX_TEXT_BYTES, part_bytes=PART_BYTES):
        self.path = Path(path).absolute()
        require(type(owner_id) is int and owner_id > 0 and callable(owner_guard), 'export_owner_denied')
        require(not self.path.is_relative_to(Path(__file__).parent.absolute()), 'export_private_path_required')
        _regular(self.path.parent, directory=True)
        require(private_guard(self.path.parent) is True, 'export_private_directory_required')
        if self.path.exists():
            _regular(self.path)
        self.owner_id, self.owner_guard, self.private_guard = owner_id, owner_guard, private_guard
        self.clock = clock
        require(all(type(n) is int and n > 0 for n in (max_rows, max_text_bytes, part_bytes)))
        self.max_rows, self.max_text_bytes, self.part_bytes = max_rows, max_text_bytes, part_bytes
        with self.db(write=True) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS export_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS export_catalog(chat_id INTEGER PRIMARY KEY,title TEXT NOT NULL,kind TEXT NOT NULL,seen REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS export_chats(chat_id INTEGER PRIMARY KEY,title TEXT NOT NULL,enabled INTEGER NOT NULL,scheduled INTEGER NOT NULL,revision INTEGER NOT NULL,cursor INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS export_messages(chat_id INTEGER NOT NULL,message_id INTEGER NOT NULL,sent REAL NOT NULL,payload TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(chat_id,message_id));
                CREATE TABLE IF NOT EXISTS export_jobs(job_id TEXT PRIMARY KEY,chat_id INTEGER NOT NULL,selection_revision INTEGER NOT NULL,request_key TEXT NOT NULL,cutoff REAL NOT NULL,target_id INTEGER,status TEXT NOT NULL,error TEXT NOT NULL DEFAULT '',created REAL NOT NULL,UNIQUE(chat_id,request_key));
                CREATE TABLE IF NOT EXISTS export_parts(job_id TEXT NOT NULL,part INTEGER NOT NULL,body BLOB NOT NULL,digest TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'ready',sent_at REAL,result_id INTEGER,PRIMARY KEY(job_id,part));
                CREATE TABLE IF NOT EXISTS export_worker(singleton INTEGER PRIMARY KEY CHECK(singleton=1),token TEXT NOT NULL,until_ts REAL NOT NULL);
            ''')
            found = db.execute("SELECT value FROM export_meta WHERE key='owner'").fetchone()
            require(found is None or int(found[0]) == owner_id, 'export_owner_denied')
            for key, value in (('owner', owner_id), ('revision', 0), ('rows', 0), ('bytes', 0), ('artifact_bytes', 0)):
                db.execute('INSERT OR IGNORE INTO export_meta VALUES(?,?)', (key, str(value)))

    @contextmanager
    def db(self, *, write=False):
        require(self.owner_guard() is True, 'export_owner_denied')
        _regular(self.path.parent, directory=True)
        require(self.private_guard(self.path.parent) is True, 'export_private_directory_required')
        if self.path.exists():
            _regular(self.path)
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            os.chmod(self.path, 0o600)
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db
            require(self.owner_guard() is True, 'export_owner_denied')
            if write:
                db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def revision(db):
        return int(db.execute("SELECT value FROM export_meta WHERE key='revision'").fetchone()[0])

    def catalog(self, rows):
        require(isinstance(rows, list) and len(rows) <= 200)
        validated = []
        for row in rows:
            require(stable_id(row.get('id')) and row.get('kind') in {'user', 'group', 'channel'})
            require(isinstance(row.get('title'), str) and 0 < len(row['title']) <= 80)
            validated.append((row['id'], ' '.join(row['title'].split()), row['kind'], self.clock()))
        require(len({r[0] for r in validated}) == len(validated))
        with self.db(write=True) as db:
            db.execute('DELETE FROM export_catalog')
            db.executemany('INSERT INTO export_catalog VALUES(?,?,?,?)', validated)

    def select(self, chat_id, *, enabled, scheduled, expected):
        require(stable_id(chat_id) and type(enabled) is bool and type(scheduled) is bool)
        with self.db(write=True) as db:
            require(expected == self.revision(db), 'export_stale')
            row = db.execute('SELECT * FROM export_catalog WHERE chat_id=?', (chat_id,)).fetchone()
            require(row is not None and self.clock() - row['seen'] < 900, 'export_catalog_stale')
            old = db.execute('SELECT * FROM export_chats WHERE chat_id=?', (chat_id,)).fetchone()
            require(old is not None or db.execute('SELECT count(*) FROM export_chats').fetchone()[0] < MAX_CHATS, 'export_limit')
            version = old['revision'] + 1 if old else 1
            db.execute('INSERT INTO export_chats(chat_id,title,enabled,scheduled,revision) VALUES(?,?,?,?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,enabled=excluded.enabled,scheduled=excluded.scheduled,revision=excluded.revision',
                       (chat_id, row['title'], int(enabled), int(scheduled), version))
            # Any change invalidates in-flight work; retained source rows remain private.
            db.execute("UPDATE export_jobs SET status='cancelled',error='selection_changed' WHERE chat_id=? AND status IN ('queued','collecting','ready')", (chat_id,))
            db.execute("UPDATE export_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")

    def status(self):
        with self.db() as db:
            return {'revision': self.revision(db),
                    'catalog': [dict(r) for r in db.execute('SELECT * FROM export_catalog ORDER BY title')],
                    'chats': [dict(r) for r in db.execute('SELECT * FROM export_chats ORDER BY title')],
                    'jobs': [dict(r) for r in db.execute('SELECT j.*,count(p.part) part_count,sum(p.status=\'sent\') sent_parts,sum(p.status=\'sending\') sending_parts FROM export_jobs j LEFT JOIN export_parts p USING(job_id) GROUP BY j.job_id ORDER BY j.created DESC LIMIT 100')],
                    'rows': int(db.execute("SELECT value FROM export_meta WHERE key='rows'").fetchone()[0])}

    def storage_inventory(self, offset=0):
        """Read exact retained BLOB sizes without loading message bodies."""
        require(type(offset) is int and 0 <= offset <= 5000)
        with self.db() as db:
            db.execute('BEGIN')
            meta = dict(db.execute('SELECT key,value FROM export_meta'))
            require(int(meta['owner']) == self.owner_id, 'export_owner_denied')
            jobs = db.execute('''SELECT j.job_id,c.title,j.status,j.created,count(p.part) parts,
                    coalesce(sum(length(p.body)),0) retained,
                    max(j.created,coalesce(max(p.sent_at),j.created)) last_activity,
                    count(CASE WHEN p.status='sending' THEN 1 END) sending
                FROM (SELECT job_id,chat_id,status,created FROM export_jobs
                      ORDER BY created DESC,job_id DESC LIMIT ? OFFSET ?) j
                JOIN export_chats c USING(chat_id) LEFT JOIN export_parts p USING(job_id)
                GROUP BY j.job_id ORDER BY j.created DESC,j.job_id DESC''',
                (STORAGE_PAGE_SIZE+1, offset)).fetchall()
            items = []
            for row in jobs[:STORAGE_PAGE_SIZE]:
                selection = ExportCopy(row['job_id'], row['status'], row['retained'], row['last_activity'])
                items.append({'name':row['title'], 'created_at':row['created'], 'status':row['status'],
                              'bytes':row['retained'], 'parts':row['parts'],
                              'selection':selection if self._removable_copy(selection, row['sending']) else None})
            page_bytes = db.execute('PRAGMA page_size').fetchone()[0]
            return {'available':True, 'items':items, 'offset':offset,
                    'next_offset':offset+STORAGE_PAGE_SIZE if len(jobs)>STORAGE_PAGE_SIZE else None,
                    'source_bytes':int(meta['bytes']), 'source_messages':int(meta['rows']),
                    'copy_bytes':int(meta['artifact_bytes']),
                    'database_bytes':page_bytes*db.execute('PRAGMA page_count').fetchone()[0],
                    'reusable_bytes':page_bytes*db.execute('PRAGMA freelist_count').fetchone()[0]}

    def _removable_copy(self, selection, sending):
        return (selection.status in {'sent','cancelled','uncertain','blocked'} and not sending
                and selection.bytes > 0 and selection.last_activity <= self.clock()-SNAPSHOT_MIN_AGE)

    def release_copy(self, selection):
        """Forget only unusable delivery bytes. Keep history, digests and receipts."""
        require(isinstance(selection, ExportCopy), 'export_stale')
        with self.db(write=True) as db:
            meta = dict(db.execute('SELECT key,value FROM export_meta'))
            require(int(meta['owner']) == self.owner_id, 'export_owner_denied')
            row = db.execute('''SELECT j.status,coalesce(sum(length(p.body)),0) retained,
                    max(j.created,coalesce(max(p.sent_at),j.created)) last_activity,
                    count(CASE WHEN p.status='sending' THEN 1 END) sending
                FROM export_jobs j JOIN export_parts p USING(job_id) WHERE j.job_id=? GROUP BY j.job_id''',
                (selection.job,)).fetchone()
            require(row is not None and selection == ExportCopy(selection.job,row['status'],row['retained'],row['last_activity'])
                    and self._removable_copy(selection,row['sending']), 'export_stale')
            retained = int(meta['artifact_bytes'])
            require(retained >= selection.bytes, 'export_integrity')
            db.execute("UPDATE export_parts SET body=x'' WHERE job_id=? AND length(body)>0", (selection.job,))
            db.execute("UPDATE export_meta SET value=? WHERE key='artifact_bytes'", (str(retained-selection.bytes),))

    def request(self, chat_id, *, cutoff, key):
        require(stable_id(chat_id) and type(cutoff) in (int, float) and 0 < cutoff <= self.clock() + 1)
        require(isinstance(key, str) and 0 < len(key) <= 100 and key.isascii())
        with self.db(write=True) as db:
            source = db.execute('SELECT * FROM export_chats WHERE chat_id=? AND enabled=1', (chat_id,)).fetchone()
            require(source is not None, 'export_not_selected')
            old = db.execute('SELECT job_id FROM export_jobs WHERE chat_id=? AND request_key=?', (chat_id, key)).fetchone()
            if old:
                return old[0]
            require(db.execute("SELECT count(*) FROM export_jobs WHERE status IN ('queued','collecting','ready')").fetchone()[0] < 100, 'export_limit')
            require(db.execute('SELECT count(*) FROM export_jobs').fetchone()[0] < 1000, 'export_limit')
            job_id = uuid.uuid4().hex
            db.execute('INSERT INTO export_jobs(job_id,chat_id,selection_revision,request_key,cutoff,status,created) VALUES(?,?,?,?,?,?,?)',
                       (job_id, chat_id, source['revision'], key, cutoff, 'queued', self.clock()))
            return job_id

    def request_scheduled(self, cutoff):
        sources = [r for r in self.status()['chats'] if r['enabled'] and r['scheduled']]
        return [self.request(r['chat_id'], cutoff=cutoff, key=f'report:{cutoff:.6f}') for r in sources]

    def lease(self, token):
        with self.db(write=True) as db:
            row = db.execute('SELECT * FROM export_worker WHERE singleton=1').fetchone()
            if row and row['token'] != token and row['until_ts'] > self.clock():
                return False
            db.execute('INSERT OR REPLACE INTO export_worker VALUES(1,?,?)', (token, self.clock() + 120))
            return True

    def pending(self):
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT j.*,c.cursor,c.title FROM export_jobs j JOIN export_chats c USING(chat_id) WHERE j.status IN ('queued','collecting') AND c.enabled=1 AND c.revision=j.selection_revision ORDER BY j.created LIMIT 30")]

    @staticmethod
    def current(db, job):
        row = db.execute('SELECT j.*,c.cursor,c.title FROM export_jobs j JOIN export_chats c USING(chat_id) WHERE j.job_id=? AND c.enabled=1 AND c.revision=j.selection_revision', (job,)).fetchone()
        require(row is not None, 'export_revoked')
        return row

    def target(self, job, target):
        require(type(target) is int and target >= 0)
        with self.db(write=True) as db:
            row = self.current(db, job)
            require(row['status'] == 'queued', 'export_stale')
            db.execute("UPDATE export_jobs SET target_id=?,status='collecting' WHERE job_id=?", (target, job))

    def page(self, job, messages):
        require(isinstance(messages, list) and 0 < len(messages) <= 100)
        with self.db(write=True) as db:
            row = self.current(db, job)
            require(row['status'] == 'collecting', 'export_stale')
            cursor = row['cursor']
            total_rows = int(db.execute("SELECT value FROM export_meta WHERE key='rows'").fetchone()[0])
            total_bytes = int(db.execute("SELECT value FROM export_meta WHERE key='bytes'").fetchone()[0])
            for message in messages:
                mid = message.get('id')
                require(type(mid) is int and cursor < mid <= row['target_id'], 'export_history_order')
                text = message.get('text', '')
                require(isinstance(text, str) and '\x00' not in text and len(text) <= 100_000, 'export_text_limit')
                sent = timestamp(message.get('date'))
                require(sent <= row['cutoff'], 'export_cutoff_violation')
                payload = json.dumps({k: message.get(k) for k in ('id','date','edit_date','sender_id','reply_to','text','media','deleted')}, ensure_ascii=False)
                size = len(payload.encode('utf-8'))
                old = db.execute('SELECT bytes FROM export_messages WHERE chat_id=? AND message_id=?', (row['chat_id'],mid)).fetchone()
                total_rows += int(old is None)
                total_bytes += size - (old[0] if old else 0)
                require(total_rows <= self.max_rows and total_bytes <= self.max_text_bytes, 'export_storage_limit')
                db.execute('INSERT OR REPLACE INTO export_messages VALUES(?,?,?,?,?)', (row['chat_id'],mid,sent,payload,size))
                cursor = mid
            db.execute('UPDATE export_chats SET cursor=? WHERE chat_id=?', (cursor,row['chat_id']))
            db.execute("UPDATE export_meta SET value=? WHERE key='rows'", (str(total_rows),))
            db.execute("UPDATE export_meta SET value=? WHERE key='bytes'", (str(total_bytes),))

    def seal(self, job, *, exhausted=False):
        with self.db(write=True) as db:
            row = self.current(db, job)
            require(row['status'] == 'collecting', 'export_stale')
            require(row['cursor'] >= row['target_id'] or exhausted is True, 'export_history_incomplete')
            header = (f"Личная текстовая выгрузка: {row['title']}\n"
                      f"Граница сообщений: {datetime.fromtimestamp(row['cutoff'],timezone.utc).isoformat()}\n"
                      "Доступная история Telegram прочитана до этой границы. Медиа не скачивались.\n"
                      "Удалённые до чтения сообщения недоступны; старые правки вне повторной проверки могут отсутствовать.\n"
                      "Далее — JSONL: по одной полной записи на строку, text содержит исходный текст.\n\n").encode('utf-8')
            require(len(header) < self.part_bytes, 'export_part_limit')
            part, buffer = 1, bytearray(header)
            artifact_bytes = int(db.execute("SELECT value FROM export_meta WHERE key='artifact_bytes'").fetchone()[0])
            for message in db.execute('SELECT payload FROM export_messages WHERE chat_id=? AND message_id<=? AND sent<=? ORDER BY message_id', (row['chat_id'],row['target_id'],row['cutoff'])):
                line = (message[0] + '\n').encode('utf-8')
                require(len(line) + len(header) <= self.part_bytes, 'export_part_limit')
                if len(buffer) + len(line) > self.part_bytes:
                    artifact_bytes += len(buffer)
                    require(artifact_bytes <= MAX_ARTIFACT_BYTES, 'export_storage_limit')
                    db.execute('INSERT INTO export_parts(job_id,part,body,digest) VALUES(?,?,?,?)', (job,part,bytes(buffer),hashlib.sha256(buffer).hexdigest()))
                    part += 1
                    require(part <= MAX_PARTS, 'export_part_limit')
                    buffer = bytearray(header)
                buffer.extend(line)
            artifact_bytes += len(buffer)
            require(artifact_bytes <= MAX_ARTIFACT_BYTES, 'export_storage_limit')
            db.execute('INSERT INTO export_parts(job_id,part,body,digest) VALUES(?,?,?,?)', (job,part,bytes(buffer),hashlib.sha256(buffer).hexdigest()))
            db.execute("UPDATE export_meta SET value=? WHERE key='artifact_bytes'", (str(artifact_bytes),))
            db.execute("UPDATE export_jobs SET status='ready',error='' WHERE job_id=?", (job,))

    def reconciliation_ids(self, chat_id):
        with self.db() as db:
            return [r[0] for r in db.execute('SELECT message_id FROM export_messages WHERE chat_id=? ORDER BY message_id DESC LIMIT 100', (chat_id,))]

    def refresh(self, chat_id, message_id, message):
        """Update only already-read rows; live events never skip history gaps."""
        with self.db(write=True) as db:
            selected = db.execute('SELECT 1 FROM export_chats WHERE chat_id=? AND enabled=1', (chat_id,)).fetchone()
            old = db.execute('SELECT * FROM export_messages WHERE chat_id=? AND message_id=?', (chat_id,message_id)).fetchone()
            if not selected or not old:
                return
            if message is None:
                value = json.loads(old['payload'])
                value.update(text='', deleted=True)
            else:
                require(message.get('id') == message_id)
                require(isinstance(message.get('text',''),str) and len(message.get('text','')) <= 100_000 and '\x00' not in message.get('text',''))
                require(timestamp(message.get('date')) == old['sent'], 'export_date_changed')
                value = {k:message.get(k) for k in ('id','date','edit_date','sender_id','reply_to','text','media','deleted')}
            payload = json.dumps(value,ensure_ascii=False)
            size = len(payload.encode('utf-8'))
            total = int(db.execute("SELECT value FROM export_meta WHERE key='bytes'").fetchone()[0]) + size - old['bytes']
            require(total <= self.max_text_bytes, 'export_storage_limit')
            db.execute('UPDATE export_messages SET payload=?,bytes=? WHERE chat_id=? AND message_id=?', (payload,size,chat_id,message_id))
            db.execute("UPDATE export_meta SET value=? WHERE key='bytes'", (str(total),))

    def error(self, job, code):
        require(code in {'network','access_denied','storage_limit','invalid_history','flood_wait'})
        with self.db(write=True) as db:
            self.current(db, job)
            # Retain the cursor and rows; owner can explicitly request a new export.
            db.execute("UPDATE export_jobs SET error=?,status='blocked' WHERE job_id=? AND status IN ('queued','collecting')", (code,job))

    def claim_part(self):
        with self.db(write=True) as db:
            row = db.execute("SELECT p.*,j.chat_id FROM export_parts p JOIN export_jobs j USING(job_id) JOIN export_chats c USING(chat_id) WHERE p.status='ready' AND j.status='ready' AND c.enabled=1 AND c.revision=j.selection_revision AND NOT EXISTS(SELECT 1 FROM export_parts x WHERE x.job_id=p.job_id AND x.part<p.part AND x.status!='sent') ORDER BY j.created,p.part LIMIT 1").fetchone()
            if row is None:
                return None
            body = bytes(row['body'])
            require(hashlib.sha256(body).hexdigest() == row['digest'], 'export_integrity')
            db.execute("UPDATE export_parts SET status='sending',sent_at=? WHERE job_id=? AND part=?", (self.clock(),row['job_id'],row['part']))
            return {**dict(row), 'body':body, 'filename':f"chat-export-{row['job_id'][:12]}-{row['part']:03d}.txt"}

    def finish_part(self, job, part, *, result_id=None):
        with self.db(write=True) as db:
            status = 'sent' if type(result_id) is int and result_id > 0 else 'uncertain'
            previous = db.execute("SELECT length(body) size FROM export_parts WHERE job_id=? AND part=? AND status='sending'", (job,part)).fetchone()
            if previous is None:
                return
            db.execute("UPDATE export_parts SET status=?,result_id=? WHERE job_id=? AND part=? AND status='sending'", (status,result_id,job,part))
            completed = db.execute('SELECT chat_id,target_id,cutoff,created FROM export_jobs WHERE job_id=?',(job,)).fetchone()
            rotate = completed and str(completed['chat_id']) in os.getenv('STUDY_EXPORT_ROTATE_CHAT_IDS','').split(',') and completed['chat_id'] < 0
            if status == 'sent' and not rotate:
                # Confirmed delivered snapshot bytes may be released; source
                # history/cursors and the immutable digest remain available.
                db.execute('UPDATE export_parts SET body=? WHERE job_id=? AND part=?', (b'',job,part))
                db.execute("UPDATE export_meta SET value=CAST(value AS INTEGER)-? WHERE key='artifact_bytes'", (previous['size'],))
            if status == 'uncertain':
                db.execute("UPDATE export_jobs SET status='uncertain',error='delivery_unconfirmed' WHERE job_id=?", (job,))
            elif not db.execute("SELECT 1 FROM export_parts WHERE job_id=? AND status!='sent'", (job,)).fetchone():
                db.execute("UPDATE export_jobs SET status='sent' WHERE job_id=?", (job,))
                if rotate:
                    self._release_superseded(db,job,completed)

    @staticmethod
    def _release_superseded(db, job, completed):
        # Retain the complete new copy, including on the first job spanning
        # an upgrade when earlier sent parts might already have been released.
        for expected, row in enumerate(db.execute(
                'SELECT part,body,digest FROM export_parts WHERE job_id=? ORDER BY part',(job,)),1):
            if row['part'] != expected or not row['body'] or hashlib.sha256(row['body']).hexdigest() != row['digest']:
                return
        old = db.execute("""SELECT j.job_id,sum(length(p.body)) AS size
            FROM export_jobs j JOIN export_parts p USING(job_id)
            WHERE j.chat_id=? AND j.job_id<>? AND j.created<=? AND j.cutoff<=? AND j.target_id<=?
            AND j.status IN ('sent','cancelled','blocked','uncertain')
            AND NOT EXISTS(SELECT 1 FROM export_parts sending WHERE sending.job_id=j.job_id AND sending.status='sending')
            GROUP BY j.job_id HAVING size>0""",
            (completed['chat_id'],job,completed['created'],completed['cutoff'],completed['target_id'])).fetchall()
        released=sum(r['size'] for r in old)
        available=int(db.execute("SELECT value FROM export_meta WHERE key='artifact_bytes'").fetchone()[0])
        require(available >= released,'export_integrity')
        db.executemany("UPDATE export_parts SET body=x'' WHERE job_id=? AND length(body)>0",[(r['job_id'],) for r in old])
        db.execute("UPDATE export_meta SET value=? WHERE key='artifact_bytes'",(str(available-released),))

    def delivery_current(self, job):
        with self.db() as db:
            row = self.current(db,job)
            return row['status'] == 'ready'


def configured_exports(owner_id, owner_guard, *, initialize=False):
    path = os.getenv('OWNER_CHAT_EXPORT_PATH', '')
    if not path:
        return None
    if not initialize and not Path(path).is_file():
        raise ExportError('export_not_provisioned')
    from academic_collector import private_directory
    return OwnerExportStore(path, owner_id=owner_id, owner_guard=owner_guard, private_guard=private_directory)
