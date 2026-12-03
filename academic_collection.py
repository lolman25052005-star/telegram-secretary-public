"""Private, bounded Telegram collection and typed organisational publication.

No model/network calls. Raw group messages never become a retrieval result.
Only an exact, owner-configured structured announcement can publish enum/date/
time/room fields; free text still requires the existing reviewed HTML workflow.
"""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import time
from zoneinfo import ZoneInfo

from academic_knowledge import AcademicError, SOURCES as HISTORICAL_SOURCES, _regular, _require

MSK = ZoneInfo('Europe/Moscow')
KINDS = ('занятие', 'лекция', 'семинар', 'экзамен', 'зачет', 'пересдача',
         'консультация', 'дедлайн', 'собрание', 'практика')
MAX_SOURCES = 30
MAX_TEXT = 32000
MAX_ROWS = 100000
MAX_RAW_CHARS = 64_000_000
MAX_PENDING = 10000
MAX_DB_BYTES = 256_000_000


def _id(value):
    return type(value) is int and -(2**63) < value < 2**63 and value != 0


def _stamp(value):
    _require(isinstance(value, str) and len(value) <= 40, 'collector_date_invalid')
    try:
        dt = datetime.fromisoformat(value)
        _require(dt.tzinfo is not None, 'collector_date_invalid')
        return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        raise AcademicError('collector_date_invalid') from None


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def publication_rule(value):
    """Owner-approved enums, never a free-text anonymisation heuristic."""
    _require(isinstance(value, dict) and set(value) == {'groups', 'courses', 'subjects', 'kinds'},
             'collector_publication_rule_invalid')
    out = {}
    patterns = {'groups': r'[0-9]{1,4}(?:-[0-9]{1,4})?',
                'courses': r'[1-8]', 'subjects': r'[а-яё -]{3,50}'}
    for key in ('groups', 'courses', 'subjects', 'kinds'):
        items = value[key]
        _require(isinstance(items, (list, tuple)) and 1 <= len(items) <= 50
                 and all(isinstance(i, str) for i in items) and len(set(items)) == len(items),
                 'collector_publication_rule_invalid')
        if key == 'kinds':
            _require(set(items) <= set(KINDS), 'collector_publication_rule_invalid')
        else:
            _require(all(re.fullmatch(patterns[key], i) for i in items),
                     'collector_publication_rule_invalid')
        out[key] = list(items)
    return out


def parse_announcement(text, sent_at, rule, *, forwarded=False, service=False):
    """Full grammar: no leftover prose, attribution, attachment or unknown field.

    The owner authorizes the listed subjects/group values for publication. This
    does not infer that a group is public or that every member is authoritative.
    """
    if not rule or forwarded or service or not isinstance(text, str) or len(text) > 1000:
        return None
    pattern = (r'Объявление\nГруппа: (?P<group>[0-9-]+)\nКурс: (?P<course>[1-8])'
               r'\nПредмет: (?P<subject>[а-яё -]+)\nСобытие: (?P<kind>[а-яё]+)'
               r'\nДата: (?P<day>\d{2}\.\d{2}\.\d{4}|сегодня|завтра)'
               r'\nВремя: (?P<hour>\d{2}:\d{2}|не указано)'
               r'\nАудитория: (?P<room>\d{1,4}[а-я]?|не указана)'
               r'\nСтатус: (?P<state>назначено|отменено)')
    matched = re.fullmatch(pattern, text.strip())
    if not matched:
        return None
    fields = matched.groupdict()
    for key, rule_key in (('group', 'groups'), ('course', 'courses'),
                          ('subject', 'subjects'), ('kind', 'kinds')):
        if fields[key] not in rule[rule_key]:
            return None
    try:
        origin = datetime.fromisoformat(_stamp(sent_at)).astimezone(MSK)
        if fields['day'] in ('сегодня', 'завтра'):
            day = origin.date() + timedelta(days=int(fields['day'] == 'завтра'))
        else:
            day = datetime.strptime(fields['day'], '%d.%m.%Y').date()
        if fields['hour'] != 'не указано':
            datetime.strptime(fields['hour'], '%H:%M')
        # Broken/ambiguous dates cannot become a timeless rule.
        if not origin.date()-timedelta(days=7) <= day <= origin.date()+timedelta(days=366):
            return None
    except (ValueError, AcademicError):
        return None
    fields['day'] = day.isoformat()
    fields['status'] = 'cancelled' if fields.pop('state') == 'отменено' else 'scheduled'
    return fields


class AcademicCollectionStore:
    """Owner-scoped store. Caller supplies verified private-directory authority.

    This is an independent file, never secretary.db, dialog memory or a style
    corpus. Connections are short-lived and mutations use BEGIN IMMEDIATE.
    """
    def __init__(self, path, *, owner_id, owner_guard, private_guard, clock=time.time,
                 max_rows=MAX_ROWS, max_raw_chars=MAX_RAW_CHARS, max_pending=MAX_PENDING):
        self.path = Path(path).absolute()
        _require(type(owner_id) is int and owner_id > 0 and callable(owner_guard)
                 and callable(private_guard), 'collector_owner_denied')
        _require(not self.path.is_relative_to(Path(__file__).parent.absolute()),
                 'collector_private_path_required')
        _regular(self.path.parent, directory=True)
        _require(private_guard(self.path.parent) is True, 'collector_private_directory_unverified')
        if self.path.exists():
            _regular(self.path)
        self.owner_id, self.owner_guard, self.private_guard, self.clock = owner_id, owner_guard, private_guard, clock
        self.max_rows, self.max_raw_chars, self.max_pending = max_rows, max_raw_chars, max_pending
        _require(all(type(v) is int and v > 0 for v in (max_rows, max_raw_chars, max_pending)))
        with self._db(write=True) as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS collection_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_sources(
                    source_id INTEGER PRIMARY KEY,title TEXT NOT NULL,destination_id INTEGER NOT NULL,
                    enabled INTEGER NOT NULL,revision INTEGER NOT NULL,cursor INTEGER NOT NULL,
                    rule_json TEXT NOT NULL,publishers_json TEXT NOT NULL,
                    last_success REAL,last_error TEXT NOT NULL DEFAULT '',backoff_until REAL NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS collection_raw(
                    source_id INTEGER NOT NULL,message_id INTEGER NOT NULL,sent_at TEXT NOT NULL,
                    edit_at TEXT NOT NULL,body TEXT NOT NULL,body_hash TEXT NOT NULL,
                    sender_id INTEGER,reply_to INTEGER,origin_link TEXT NOT NULL,deleted INTEGER NOT NULL,
                    forwarded INTEGER NOT NULL,service INTEGER NOT NULL,revision INTEGER NOT NULL,
                    PRIMARY KEY(source_id,message_id));
                CREATE TABLE IF NOT EXISTS collection_facts(
                    source_id INTEGER NOT NULL,message_id INTEGER NOT NULL,source_revision INTEGER NOT NULL,
                    fact_json TEXT NOT NULL,event_key TEXT NOT NULL,sent_at TEXT NOT NULL,
                    source_hash TEXT NOT NULL,PRIMARY KEY(source_id,message_id));
                CREATE INDEX IF NOT EXISTS collection_event ON collection_facts(event_key,sent_at);
                CREATE INDEX IF NOT EXISTS collection_direct_replies ON collection_raw(source_id,reply_to)
                    WHERE deleted=0 AND service=0 AND reply_to IS NOT NULL;
                CREATE TABLE IF NOT EXISTS collection_outbox(
                    operation TEXT PRIMARY KEY,source_id INTEGER NOT NULL,message_id INTEGER NOT NULL,
                    revision INTEGER NOT NULL,source_revision INTEGER NOT NULL,destination_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,body TEXT NOT NULL,status TEXT NOT NULL,random_id INTEGER NOT NULL,
                    result_id INTEGER,error_code TEXT NOT NULL DEFAULT '',created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_metrics(
                    metric TEXT PRIMARY KEY,value INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_lease(
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),token TEXT NOT NULL,until_ts REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_catalog(
                    chat_id INTEGER PRIMARY KEY,title TEXT NOT NULL,kind TEXT NOT NULL,seen_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_grants(
                    connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,policy_json TEXT NOT NULL,
                    PRIMARY KEY(connection_id,chat_id));
                CREATE TABLE IF NOT EXISTS collection_memory_invalidations(
                    connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,epoch INTEGER NOT NULL,
                    PRIMARY KEY(connection_id,chat_id));
                CREATE TABLE IF NOT EXISTS collection_withdrawals(
                    event_key TEXT PRIMARY KEY,withdrawn_at TEXT NOT NULL,source_id INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_recipient_versions(
                    connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,revision INTEGER NOT NULL,
                    PRIMARY KEY(connection_id,chat_id));
                CREATE TABLE IF NOT EXISTS collection_category_access(category_id TEXT PRIMARY KEY,source_ids_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS collection_category_consumers(
                    connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,scope_version TEXT NOT NULL,
                    PRIMARY KEY(connection_id,chat_id));
                CREATE VIRTUAL TABLE IF NOT EXISTS collection_owner_fts USING fts5(
                    source_id UNINDEXED,message_id UNINDEXED,body,tokenize='unicode61');
                CREATE TRIGGER IF NOT EXISTS collection_owner_before_insert BEFORE INSERT ON collection_raw BEGIN
                    DELETE FROM collection_owner_fts WHERE rowid=(SELECT rowid FROM collection_raw WHERE source_id=NEW.source_id AND message_id=NEW.message_id);
                END;
                CREATE TRIGGER IF NOT EXISTS collection_owner_after_insert AFTER INSERT ON collection_raw
                    WHEN NEW.deleted=0 AND NEW.service=0 BEGIN
                    INSERT INTO collection_owner_fts(rowid,source_id,message_id,body) VALUES(NEW.rowid,NEW.source_id,NEW.message_id,NEW.body);
                END;
                CREATE TRIGGER IF NOT EXISTS collection_owner_after_delete AFTER DELETE ON collection_raw BEGIN
                    DELETE FROM collection_owner_fts WHERE rowid=OLD.rowid;
                END;
                CREATE TRIGGER IF NOT EXISTS collection_owner_after_update AFTER UPDATE ON collection_raw BEGIN
                    DELETE FROM collection_owner_fts WHERE rowid=OLD.rowid;
                    INSERT INTO collection_owner_fts(rowid,source_id,message_id,body) SELECT NEW.rowid,NEW.source_id,NEW.message_id,NEW.body
                        WHERE NEW.deleted=0 AND NEW.service=0;
                END;
            ''')
            previous = dict(db.execute('SELECT key,value FROM collection_meta'))
            if previous:
                _require(previous.get('owner_id') == str(owner_id) and previous.get('schema') == '1',
                         'collector_owner_denied')
            else:
                db.executemany('INSERT INTO collection_meta VALUES (?,?)',
                               (('owner_id', str(owner_id)), ('schema', '1'), ('epoch', '0')))
            db.execute("INSERT OR IGNORE INTO collection_meta VALUES('policy_epoch','0')")
            if not db.execute("SELECT 1 FROM collection_meta WHERE key='owner_fts_v1'").fetchone():
                db.execute('DELETE FROM collection_owner_fts')
                db.execute('INSERT INTO collection_owner_fts(rowid,source_id,message_id,body) SELECT rowid,source_id,message_id,body FROM collection_raw WHERE deleted=0 AND service=0')
                db.execute("INSERT INTO collection_meta VALUES('owner_fts_v1','1')")
            columns={r['name'] for r in db.execute('PRAGMA table_info(collection_sources)')}
            for name,definition in (('initialized','INTEGER NOT NULL DEFAULT 1'),
                    ('start_mode',"TEXT NOT NULL DEFAULT 'explicit'"),
                    ('copy_after_id','INTEGER NOT NULL DEFAULT 0'),
                    ('last_reconciled','REAL NOT NULL DEFAULT 0')):
                if name not in columns:
                    db.execute('ALTER TABLE collection_sources ADD COLUMN '+name+' '+definition)
            if not db.execute("SELECT 1 FROM collection_meta WHERE key='event_identity_v2'").fetchone():
                # Edits retain the original Telegram date, never a new event date.
                for row in db.execute('SELECT f.*,r.sent_at AS original_at FROM collection_facts f JOIN collection_raw r USING(source_id,message_id)').fetchall():
                    fact=json.loads(row['fact_json'])
                    event=canonical([fact[k] for k in ('group','course','subject','kind')])
                    db.execute('UPDATE collection_facts SET event_key=?,sent_at=? WHERE source_id=? AND message_id=?',
                               (event,row['original_at'],row['source_id'],row['message_id']))
                for row in db.execute('SELECT * FROM collection_withdrawals').fetchall():
                    parts=json.loads(row['event_key'])
                    if len(parts)==5:
                        event=canonical(parts[:4])
                        db.execute('INSERT INTO collection_withdrawals VALUES(?,?,?) ON CONFLICT(event_key) DO UPDATE SET withdrawn_at=max(withdrawn_at,excluded.withdrawn_at)',
                                   (event,row['withdrawn_at'],row['source_id']))
                        db.execute('DELETE FROM collection_withdrawals WHERE event_key=?',(row['event_key'],))
                db.execute("INSERT INTO collection_meta VALUES('event_identity_v2','1')")

    @contextmanager
    def _db(self, *, write=False):
        _require(self.owner_guard() is True, 'collector_owner_denied')
        _regular(self.path.parent, directory=True)
        _require(self.private_guard(self.path.parent) is True, 'collector_private_directory_unverified')
        if self.path.exists():
            info = _regular(self.path)
            _require(info.st_size <= MAX_DB_BYTES, 'collector_disk_limit')
        db = sqlite3.connect(self.path, timeout=.5)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            yield db
            _require(self.owner_guard() is True, 'collector_owner_denied')
            _require(self.private_guard(self.path.parent) is True, 'collector_private_directory_unverified')
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _bump(db):
        db.execute("UPDATE collection_meta SET value=CAST(value AS INTEGER)+1 WHERE key='epoch'")

    @staticmethod
    def _policy_bump(db):
        AcademicCollectionStore._bump(db)
        db.execute("UPDATE collection_meta SET value=CAST(value AS INTEGER)+1 WHERE key='policy_epoch'")

    @staticmethod
    def _mark_memory(db, *, source_id=None, keys=()):
        selected=set(keys)
        if source_id is not None:
            selected.update((r[0],r[1]) for r in db.execute('SELECT connection_id,chat_id FROM collection_category_consumers'))
            for row in db.execute('SELECT connection_id,chat_id,policy_json FROM collection_grants'):
                if source_id in json.loads(row['policy_json'])['source_ids']:
                    selected.add((row['connection_id'],row['chat_id']))
        epoch=int(db.execute("SELECT value FROM collection_meta WHERE key='epoch'").fetchone()[0])
        db.executemany('INSERT OR REPLACE INTO collection_memory_invalidations VALUES(?,?,?)',
                       [(connection,chat,epoch) for connection,chat in selected])

    @staticmethod
    def _count(db, key, count=1):
        db.execute('INSERT INTO collection_metrics VALUES (?,?) ON CONFLICT(metric) DO UPDATE SET value=value+excluded.value',
                   (key, count))

    def category_access(self):
        with self._db() as db:
            return {r['category_id']:json.loads(r['source_ids_json']) for r in db.execute('SELECT * FROM collection_category_access')}

    def owner_sources(self):
        with self._db() as db:
            row=db.execute("SELECT value FROM collection_meta WHERE key='owner_source_ids'").fetchone()
            return None if row is None else tuple(json.loads(row[0]))

    def save_context_access(self, source_ids, *, expected_revision, category_id=None):
        _require(isinstance(source_ids,(list,tuple)) and len(source_ids)<=MAX_SOURCES
                 and all(_id(s) and s<0 for s in source_ids), 'collector_source_invalid')
        _require(category_id is None or isinstance(category_id,str) and re.fullmatch('[a-f0-9]{32}',category_id),
                 'collector_category_invalid')
        _require(type(expected_revision) is int and expected_revision>=0,'collector_stale_settings')
        with self._db(write=True) as db:
            _require(int(db.execute("SELECT value FROM collection_meta WHERE key='policy_epoch'").fetchone()[0])==expected_revision,
                     'collector_stale_settings')
            enabled={r[0] for r in db.execute('SELECT source_id FROM collection_sources WHERE enabled=1')}
            _require(set(source_ids)<=enabled,'collector_source_invalid')
            value=canonical(sorted(set(source_ids)))
            if category_id is None:
                db.execute("INSERT OR REPLACE INTO collection_meta VALUES('owner_source_ids',?)",(value,))
            else:
                db.execute('INSERT OR REPLACE INTO collection_category_access VALUES(?,?)',(category_id,value))
                self._mark_memory(db,keys=[tuple(r) for r in db.execute('SELECT connection_id,chat_id FROM collection_category_consumers')])
            self._policy_bump(db)

    def track_category_scope(self, key, version, *, active):
        connection,chat=self._key(key)
        with self._db(write=True) as db:
            row=db.execute('SELECT scope_version FROM collection_category_consumers WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            if row is None and not active:
                return
            if row is not None and row[0]!=version:
                self._bump(db)
                self._mark_memory(db,keys=[(connection,chat)])
            db.execute('INSERT OR REPLACE INTO collection_category_consumers VALUES(?,?,?)',(connection,chat,version))

    def configure(self, source_id, *, title, destination_id, enabled=False, rule=None,
                  publishers=(), after_id=None, import_history=False, expected_revision=None, expected_policy_revision=None):
        # Only channels/supergroups/basic groups; personal dialogues are never sources.
        _require(_id(source_id) and source_id < 0 and _id(destination_id)
                 and source_id != destination_id and (destination_id<0 or destination_id==self.owner_id), 'collector_source_invalid')
        _require(isinstance(title, str) and 1 <= len(title) <= 80
                 and not any(ord(c) < 32 for c in title), 'collector_source_invalid')
        _require(type(enabled) is bool and type(import_history) is bool
                 and (after_id is None or type(after_id) is int and 0 <= after_id < 2**31))
        _require(not import_history or after_id is None,'collector_start_invalid')
        _require(isinstance(publishers, (tuple, list)) and len(publishers) <= 50
                 and all(_id(i) for i in publishers), 'collector_publisher_invalid')
        rule = publication_rule(rule) if rule else None
        _require(not rule or publishers, 'collector_publishers_required')
        with self._db(write=True) as db:
            if expected_policy_revision is not None:
                current=int(db.execute("SELECT value FROM collection_meta WHERE key='policy_epoch'").fetchone()[0])
                _require(type(expected_policy_revision) is int and current==expected_policy_revision,'collector_stale_settings')
            existing = db.execute('SELECT * FROM collection_sources WHERE source_id=?', (source_id,)).fetchone()
            if expected_revision is not None:
                _require(existing is not None and existing['revision'] == expected_revision,
                         'collector_stale_settings')
            count = db.execute('SELECT count(*) FROM collection_sources').fetchone()[0]
            _require(existing or count < MAX_SOURCES, 'collector_source_limit')
            _require(not db.execute('SELECT 1 FROM collection_sources WHERE source_id=? OR destination_id=?',
                                   (destination_id, source_id)).fetchone(), 'collector_loop_denied')
            rev = existing['revision']+1 if existing else 1
            cursor = existing['cursor'] if existing else (after_id or 0)
            db.execute('''INSERT INTO collection_sources(source_id,title,destination_id,enabled,revision,cursor,rule_json,publishers_json)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET title=excluded.title,
                destination_id=excluded.destination_id,enabled=excluded.enabled,revision=excluded.revision,
                rule_json=excluded.rule_json,publishers_json=excluded.publishers_json,last_error='' ''',
                       (source_id,title,destination_id,int(enabled),rev,cursor,canonical(rule),canonical(sorted(set(publishers)))))
            if not existing or enabled and not existing['enabled']:
                mode='backfill' if import_history else 'explicit' if after_id is not None else 'new_only'
                db.execute('UPDATE collection_sources SET initialized=?,start_mode=?,copy_after_id=?,last_reconciled=0 WHERE source_id=?',
                           (int(mode=='explicit'),mode,after_id or 0,source_id))
            # Revocation takes effect immediately, including old pending copies.
            db.execute('DELETE FROM collection_facts WHERE source_id=?', (source_id,))
            db.execute("UPDATE collection_outbox SET status='cancelled',body='' WHERE source_id=? AND status='queued'", (source_id,))
            self._policy_bump(db)
            self._mark_memory(db,source_id=source_id)
        return rev

    def sources(self):
        with self._db() as db:
            rows = db.execute('SELECT * FROM collection_sources ORDER BY source_id').fetchall()
            return tuple({**dict(r), 'enabled': bool(r['enabled']),
                          'rule': json.loads(r['rule_json']), 'publishers': json.loads(r['publishers_json'])}
                         for r in rows)

    def status(self):
        with self._db() as db:
            return {'sources': [dict(r) for r in db.execute('''SELECT source_id,title,enabled,revision,cursor,
                    last_success,last_error,backoff_until FROM collection_sources ORDER BY source_id''')],
                    'raw_count': db.execute('SELECT count(*) FROM collection_raw').fetchone()[0],
                    'facts_count': db.execute('SELECT count(*) FROM collection_facts').fetchone()[0],
                    'outbox': dict(db.execute('SELECT status,count(*) FROM collection_outbox GROUP BY status')),
                    'metrics': dict(db.execute('SELECT metric,value FROM collection_metrics')),
                    'epoch': int(db.execute("SELECT value FROM collection_meta WHERE key='epoch'").fetchone()[0]),
                    'revision': int(db.execute("SELECT value FROM collection_meta WHERE key='policy_epoch'").fetchone()[0])}

    def replace_catalog(self, items):
        """Only the separately authorized owner client supplies this snapshot."""
        _require(isinstance(items,list) and len(items)<=200,'collector_catalog_invalid')
        seen=set()
        for item in items:
            _require(isinstance(item,dict) and set(item)=={'id','title','kind'} and _id(item['id'])
                     and item['id'] not in seen and item['kind'] in ('group','channel','user')
                     and isinstance(item['title'],str) and 1<=len(item['title'])<=80
                     and not any(ord(c)<32 for c in item['title'])
                     and (item['id']<0)==(item['kind'] in ('group','channel')),'collector_catalog_invalid')
            seen.add(item['id'])
        with self._db(write=True) as db:
            db.execute('DELETE FROM collection_catalog')
            db.executemany('INSERT INTO collection_catalog VALUES(?,?,?,?)',
                           [(i['id'],i['title'],i['kind'],self.clock()) for i in items])
            self._policy_bump(db)

    def catalog(self):
        with self._db() as db:
            return tuple(dict(r) for r in db.execute('SELECT chat_id,title,kind,seen_at FROM collection_catalog ORDER BY title,chat_id'))

    def known_publishers(self, source_id):
        with self._db() as db:
            return [r[0] for r in db.execute('SELECT DISTINCT sender_id FROM collection_raw WHERE source_id=? AND sender_id IS NOT NULL ORDER BY sender_id LIMIT 51',(source_id,))][:50]

    def _key(self,key):
        _require(getattr(key,'owner_id',None)==self.owner_id
                 and isinstance(getattr(key,'connection_id',None),str) and 0<len(key.connection_id)<=256
                 and _id(getattr(key,'chat_id',None)) and key.chat_id>0,'collector_recipient_invalid')
        return key.connection_id,key.chat_id

    def grant(self,key,*,source_ids,groups,courses,expected_revision,historical_sources=()):
        connection,chat=self._key(key)
        _require(isinstance(source_ids,(list,tuple)) and len(source_ids)<=MAX_SOURCES
                 and len(set(source_ids))==len(source_ids) and all(_id(i) and i<0 for i in source_ids),'collector_source_invalid')
        _require(isinstance(groups,(list,tuple)) and len(groups)<=50 and all(isinstance(g,str) and re.fullmatch(r'[0-9]{1,4}(?:-[0-9]{1,4})?',g) for g in groups),'collector_scope_invalid')
        _require(isinstance(courses,(list,tuple)) and len(courses)<=8 and all(isinstance(c,str) and re.fullmatch('[1-8]',c) for c in courses),'collector_scope_invalid')
        _require(not source_ids or groups or courses,'collector_scope_required')
        _require(isinstance(historical_sources,(list,tuple)) and len(historical_sources)<=len(HISTORICAL_SOURCES)
                 and all(isinstance(s,str) and s in HISTORICAL_SOURCES for s in historical_sources)
                 and len(set(historical_sources))==len(historical_sources),'collector_source_invalid')
        with self._db(write=True) as db:
            revision=int(db.execute("SELECT value FROM collection_meta WHERE key='policy_epoch'").fetchone()[0])
            _require(type(expected_revision) is int and revision==expected_revision,'collector_stale_settings')
            for source_id in source_ids:
                row=db.execute('SELECT enabled,rule_json FROM collection_sources WHERE source_id=?',(source_id,)).fetchone()
                _require(row is not None and row['enabled'] and json.loads(row['rule_json']),'collector_source_not_published')
            count=db.execute('SELECT count(*) FROM collection_grants').fetchone()[0]
            exists=db.execute('SELECT 1 FROM collection_grants WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            _require(exists or count<5000,'collector_grant_limit')
            if source_ids or historical_sources:
                value={'source_ids':sorted(source_ids),'groups':sorted(set(groups)),'courses':sorted(set(courses)),
                       'historical_sources':sorted(historical_sources)}
                db.execute('INSERT OR REPLACE INTO collection_grants VALUES(?,?,?)',(connection,chat,canonical(value)))
            else:
                db.execute('DELETE FROM collection_grants WHERE connection_id=? AND chat_id=?',(connection,chat))
            db.execute('INSERT INTO collection_recipient_versions VALUES(?,?,1) ON CONFLICT(connection_id,chat_id) DO UPDATE SET revision=revision+1',(connection,chat))
            self._policy_bump(db)
            self._mark_memory(db,keys=[(connection,chat)])
            return revision+1

    def policy_for(self,key):
        connection,chat=self._key(key)
        with self._db() as db:
            row=db.execute('SELECT policy_json FROM collection_grants WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            policy=json.loads(row[0]) if row else {'source_ids':[],'groups':[],'courses':[]}
            policy.setdefault('historical_sources',[])
            enabled={r[0] for r in db.execute('SELECT source_id FROM collection_sources WHERE enabled=1 AND rule_json<>?',('null',))}
            policy['source_ids']=[s for s in policy['source_ids'] if s in enabled]
            versions=dict(db.execute('SELECT source_id,revision FROM collection_sources'))
            policy['source_revisions']={str(s):versions[s] for s in policy['source_ids']}
            version=db.execute('SELECT revision FROM collection_recipient_versions WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            policy['access_revision']=version[0] if version else 0
            policy['epoch']=int(db.execute("SELECT value FROM collection_meta WHERE key='epoch'").fetchone()[0])
            return policy

    def evidence_current(self,key,epoch):
        try:
            policy=self.policy_for(key)
            return type(epoch) is int and bool(policy['source_ids']) and policy['epoch']==epoch and self.pending_memory(key) is None
        except (AcademicError,sqlite3.Error,OSError):
            return False

    def affected_recipients(self,source_ids):
        from dialog_memory import DialogKey
        with self._db() as db:
            return tuple(DialogKey(self.owner_id,r['connection_id'],r['chat_id'])
                         for r in db.execute('SELECT connection_id,chat_id,policy_json FROM collection_grants')
                         if set(source_ids)&set(json.loads(r['policy_json'])['source_ids']))

    def pending_memory(self,key):
        connection,chat=self._key(key)
        with self._db() as db:
            row=db.execute('SELECT epoch FROM collection_memory_invalidations WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            return int(row[0]) if row else None

    def memory_invalidations(self,limit=100):
        from dialog_memory import DialogKey
        _require(type(limit) is int and 1<=limit<=5000)
        with self._db() as db:
            return tuple((DialogKey(self.owner_id,r['connection_id'],r['chat_id']),r['epoch'])
                for r in db.execute('SELECT * FROM collection_memory_invalidations ORDER BY epoch,connection_id,chat_id LIMIT ?',(limit,)))

    def ack_memory(self,key,through_epoch):
        connection,chat=self._key(key)
        _require(type(through_epoch) is int and through_epoch>=0)
        with self._db(write=True) as db:
            row=db.execute('SELECT epoch FROM collection_memory_invalidations WHERE connection_id=? AND chat_id=?',(connection,chat)).fetchone()
            if row is None:
                return True
            if row[0]>through_epoch:
                return False
            db.execute('DELETE FROM collection_memory_invalidations WHERE connection_id=? AND chat_id=?',(connection,chat))
            return True

    def lease(self, token, seconds=120):
        _require(isinstance(token, str) and re.fullmatch('[a-f0-9]{32}', token)
                 and type(seconds) is int and 10 <= seconds <= 300)
        with self._db(write=True) as db:
            previous = db.execute('SELECT * FROM collection_lease WHERE singleton=1').fetchone()
            if previous and previous['token'] != token and previous['until_ts'] > self.clock():
                return False
            db.execute('INSERT OR REPLACE INTO collection_lease VALUES(1,?,?)', (token,self.clock()+seconds))
            return True

    def sync_status(self, source_id, *, cursor=None, error='', backoff=0, revision=None):
        _require(error in ('', 'network', 'flood_wait', 'access_denied', 'history_gap',
                          'storage_limit', 'sync_timeout', 'unavailable', 'ambiguous_delete'), 'collector_error_invalid')
        _require(type(backoff) in (int,float) and 0 <= backoff <= 86400)
        with self._db(write=True) as db:
            row = db.execute('SELECT * FROM collection_sources WHERE source_id=?', (source_id,)).fetchone()
            if row is None or not row['enabled'] or (revision is not None and revision != row['revision']):
                return False
            next_id = row['cursor'] if cursor is None else cursor
            _require(type(next_id) is int and row['cursor'] <= next_id < 2**31, 'collector_cursor_invalid')
            db.execute('UPDATE collection_sources SET cursor=?,last_success=?,last_error=?,backoff_until=? WHERE source_id=?',
                       (next_id, row['last_success'] if error else self.clock(), error, self.clock()+backoff, source_id))
            return True

    def ingest(self, source_id, message_id, *, sent_at, text='', edit_at=None, sender_id=None,
               reply_to=None, forwarded=False, service=False, deleted=False, source_revision=None,
               copy=True, count_duplicate=True):
        _require(_id(source_id) and type(message_id) is int and 0 < message_id < 2**31,
                 'collector_message_invalid')
        _require(isinstance(text, str) and all(type(v) is bool for v in (forwarded, service, deleted,copy,count_duplicate)))
        _require(sender_id is None or _id(sender_id))
        _require(reply_to is None or (type(reply_to) is int and 0 < reply_to < 2**31))
        sent_at = _stamp(sent_at)
        edit_at = _stamp(edit_at or sent_at)
        body_hash = hashlib.sha256(text.encode()).hexdigest()
        oversize = len(text) > MAX_TEXT
        body = '' if deleted or oversize else text
        with self._db(write=True) as db:
            source = db.execute('SELECT * FROM collection_sources WHERE source_id=?', (source_id,)).fetchone()
            if not source or not source['enabled'] or (source_revision is not None and source_revision != source['revision']):
                return 'ignored'
            previous = db.execute('SELECT * FROM collection_raw WHERE source_id=? AND message_id=?', (source_id,message_id)).fetchone()
            previous_fact=db.execute('SELECT * FROM collection_facts WHERE source_id=? AND message_id=?',(source_id,message_id)).fetchone()
            if previous:
                if previous['deleted'] or (not deleted and edit_at < previous['edit_at']):
                    return 'stale'
                if not deleted and body_hash == previous['body_hash'] and bool(forwarded) == bool(previous['forwarded']):
                    if count_duplicate:self._count(db,'duplicates')
                    return 'duplicate'
                if not deleted and edit_at == previous['edit_at'] and body_hash != previous['body_hash']:
                    # Equal-timestamp conflicting versions cannot choose an arbitrary fact.
                    db.execute('DELETE FROM collection_facts WHERE source_id=? AND message_id=?',(source_id,message_id))
                    # Raw excerpts must not retain the arbitrarily first version.
                    # Preserve a tombstone so an old replay cannot restore it.
                    db.execute("UPDATE collection_raw SET body='',deleted=1,revision=revision+1 WHERE source_id=? AND message_id=?",
                               (source_id,message_id))
                    self._bump(db)
                    if previous_fact:
                        db.execute('INSERT OR REPLACE INTO collection_withdrawals VALUES(?,?,?)',(previous_fact['event_key'],edit_at,source_id))
                    self._mark_memory(db,source_id=source_id)
                    db.execute("UPDATE collection_outbox SET status='cancelled',body='' WHERE source_id=? AND message_id=? AND status='queued'",(source_id,message_id))
                    return 'conflict'
            count, chars = db.execute('SELECT count(*),coalesce(sum(length(body)),0) FROM collection_raw').fetchone()
            _require((previous or count < self.max_rows)
                     and chars-(len(previous['body']) if previous else 0)+len(body) <= self.max_raw_chars,
                     'collector_storage_limit')
            rev = previous['revision']+1 if previous else 1
            if previous:
                sent_at=previous['sent_at']
            # Only Telegram-generated stable IDs can produce an original URL.
            link = f'https://t.me/c/{str(source_id)[4:]}/{message_id}' if str(source_id).startswith('-100') else ''
            db.execute('''INSERT OR REPLACE INTO collection_raw VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                       (source_id,message_id,sent_at,edit_at,body,body_hash,sender_id,reply_to,link,
                        int(deleted),int(forwarded),int(service),rev))
            db.execute('DELETE FROM collection_facts WHERE source_id=? AND message_id=?',(source_id,message_id))
            rule = json.loads(source['rule_json'])
            publishers = json.loads(source['publishers_json'])
            fact = parse_announcement(body,sent_at,rule,forwarded=forwarded,service=service) if sender_id in publishers and not deleted else None
            if fact:
                event_key = canonical([fact[k] for k in ('group','course','subject','kind')])
                db.execute('INSERT INTO collection_facts VALUES(?,?,?,?,?,?,?)',
                           (source_id,message_id,source['revision'],canonical(fact),event_key,sent_at,body_hash))
            elif previous_fact:
                # Deleting/replacing a cancellation is NOT proof that an older
                # announced event is active again. Suppress that older evidence.
                db.execute('INSERT OR REPLACE INTO collection_withdrawals VALUES(?,?,?)',
                           (previous_fact['event_key'],edit_at,source_id))
            # Cancel queued obsolete copies instead of delivering both versions.
            db.execute("UPDATE collection_outbox SET status='cancelled',body='' WHERE source_id=? AND message_id=? AND status='queued'",
                       (source_id,message_id))
            pending = db.execute("SELECT count(*) FROM collection_outbox WHERE status IN ('queued','sending')").fetchone()[0]
            payload = ('Сообщение удалено' if deleted else '[Текст превышает предел хранения]' if oversize else body or '[Без текста; медиа не сохраняются]')
            header = f"{'Удалено' if deleted else 'Изменено' if previous else 'Новое'} · {source['title']}\n{sent_at}\nID {source_id}/{message_id}"
            if reply_to:
                header += f' · ответ на {reply_to}'
            if link:
                header += '\n'+link
            # 1500 Unicode characters leave room even when every one is two
            # Telegram UTF-16 units, plus the bounded metadata header.
            parts = [payload[i:i+1500] for i in range(0,len(payload),1500)] or ['']
            _require(pending+(len(parts) if copy else 0) <= self.max_pending, 'collector_outbox_limit')
            for part, content in enumerate(parts if copy else []):
                key = hashlib.sha256(f'{source_id}/{message_id}/{rev}/{source["revision"]}/{part}'.encode()).hexdigest()
                random_id = int(key[:15],16)+1
                rendered = header+(f'\nЧасть {part+1}/{len(parts)}' if len(parts)>1 else '')+'\n\n'+content
                db.execute('INSERT INTO collection_outbox VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                           (key,source_id,message_id,rev,source['revision'],source['destination_id'],
                            'delete' if deleted else 'edit' if previous else 'new',rendered,'queued',random_id,None,'',self.clock()))
            self._count(db, 'deleted' if deleted else 'edited' if previous else 'collected')
            self._bump(db)
            if previous_fact or fact and db.execute('SELECT count(*) FROM collection_facts WHERE event_key=?',(event_key,)).fetchone()[0]>1:
                self._mark_memory(db,source_id=source_id)
            elif previous:
                # Raw excerpts can enter explicitly category-authorized replies.
                # A changed/deleted source message invalidates derived memory.
                self._mark_memory(db,keys=[tuple(r) for r in db.execute('SELECT connection_id,chat_id FROM collection_category_consumers')])
            return 'deleted' if deleted else 'edited' if previous else 'collected'

    def delete(self, source_id, message_id, *, at=None, source_revision=None, copy=True):
        stamp = datetime.fromtimestamp(self.clock(),timezone.utc).isoformat() if at is None else at
        with self._db() as db:
            row = db.execute('SELECT * FROM collection_raw WHERE source_id=? AND message_id=?',(source_id,message_id)).fetchone()
            source=db.execute('SELECT copy_after_id FROM collection_sources WHERE source_id=?',(source_id,)).fetchone()
        return self.ingest(source_id,message_id,sent_at=row['sent_at'] if row else stamp,
                           edit_at=stamp,deleted=True,source_revision=source_revision,
                           copy=bool(copy and source and message_id>source['copy_after_id']))

    def recover_uncertain(self):
        with self._db(write=True) as db:
            return db.execute("UPDATE collection_outbox SET status='uncertain',error_code='process_restart' WHERE status='sending'").rowcount

    def reconciliation_ids(self, source_id, *, limit=100):
        _require(type(limit) is int and 1 <= limit <= 100)
        with self._db() as db:
            return [r[0] for r in db.execute('SELECT message_id FROM collection_raw WHERE source_id=? AND deleted=0 ORDER BY message_id DESC LIMIT ?',
                                           (source_id,limit))]

    def claim(self):
        with self._db(write=True) as db:
            row = db.execute('''SELECT o.* FROM collection_outbox o JOIN collection_sources s USING(source_id)
                WHERE o.status='queued' AND s.enabled=1 AND s.revision=o.source_revision
                AND s.destination_id=o.destination_id AND s.backoff_until<=?
                AND (s.destination_id<0 OR s.destination_id=?)
                ORDER BY o.created,o.source_id,o.message_id,o.operation LIMIT 1''',(self.clock(),self.owner_id)).fetchone()
            if not row:
                return None
            db.execute("UPDATE collection_outbox SET status='sending' WHERE operation=? AND status='queued'",(row['operation'],))
            return dict(row)

    def delivery_current(self, item):
        with self._db() as db:
            return bool(db.execute('''SELECT 1 FROM collection_outbox o JOIN collection_sources s USING(source_id)
                WHERE o.operation=? AND o.status='sending' AND s.enabled=1 AND s.revision=o.source_revision
                AND s.destination_id=o.destination_id AND (s.destination_id<0 OR s.destination_id=?)''',(item['operation'],self.owner_id)).fetchone())

    def initialize_source(self, source_id, latest_id, revision):
        """First collector activation snapshots the head before any read/copy."""
        _require(type(latest_id) is int and 0<=latest_id<2**31,'collector_cursor_invalid')
        with self._db(write=True) as db:
            row=db.execute('SELECT * FROM collection_sources WHERE source_id=?',(source_id,)).fetchone()
            if not row or not row['enabled'] or row['revision']!=revision or row['initialized']:
                return False
            cursor=0 if row['start_mode']=='backfill' else latest_id
            db.execute('UPDATE collection_sources SET initialized=1,cursor=?,copy_after_id=?,last_reconciled=? WHERE source_id=?',
                       (cursor,latest_id,self.clock(),source_id))
            return True

    def reconciled(self, source_id, revision):
        with self._db(write=True) as db:
            db.execute('UPDATE collection_sources SET last_reconciled=? WHERE source_id=? AND revision=? AND enabled=1',
                       (self.clock(),source_id,revision))

    def defer(self, item, seconds):
        """A Telegram FloodWait rejects before delivery; keep body/random_id."""
        _require(type(seconds) is int and 1<=seconds<=86400)
        with self._db(write=True) as db:
            row=db.execute('SELECT * FROM collection_sources WHERE source_id=?',(item['source_id'],)).fetchone()
            if not row or not row['enabled'] or row['revision']!=item['source_revision']:
                db.execute("UPDATE collection_outbox SET status='cancelled',body='',error_code='revoked' WHERE operation=? AND status='sending'",(item['operation'],))
                return False
            changed=db.execute("UPDATE collection_outbox SET status='queued',error_code='flood_wait' WHERE operation=? AND status='sending'",(item['operation'],)).rowcount
            if changed:
                db.execute("UPDATE collection_sources SET backoff_until=?,last_error='flood_wait' WHERE source_id=?",(self.clock()+seconds,item['source_id']))
            return bool(changed)

    def finish(self, operation, *, status, result_id=None, error=''):
        _require(status in ('sent','failed','uncertain','cancelled') and isinstance(operation,str))
        _require(error in ('','network','flood_wait','access_denied','revoked','unavailable','result_unknown'))
        _require(result_id is None or (type(result_id) is int and result_id > 0))
        _require(status != 'sent' or result_id is not None, 'collector_unconfirmed_delivery')
        with self._db(write=True) as db:
            changed = db.execute("UPDATE collection_outbox SET status=?,result_id=?,error_code=?,body='' WHERE operation=? AND status='sending'",
                                 (status,result_id,error,operation)).rowcount
            if changed:
                self._count(db,'delivery_'+status)
            return bool(changed)

    def forget_source(self, source_id, *, expected_revision, expected_policy_revision=None):
        """Explicit owner deletion. Does not retract previously delivered copies."""
        with self._db(write=True) as db:
            if expected_policy_revision is not None:
                current=int(db.execute("SELECT value FROM collection_meta WHERE key='policy_epoch'").fetchone()[0])
                _require(type(expected_policy_revision) is int and current==expected_policy_revision,'collector_stale_settings')
            row=db.execute('SELECT revision,enabled FROM collection_sources WHERE source_id=?',(source_id,)).fetchone()
            _require(row is not None and row['revision']==expected_revision and not row['enabled'], 'collector_disable_before_delete')
            _require(not db.execute("SELECT 1 FROM collection_outbox WHERE source_id=? AND status='sending'",(source_id,)).fetchone(), 'collector_delivery_active')
            for table in ('collection_facts','collection_raw','collection_outbox','collection_sources'):
                db.execute('DELETE FROM '+table+' WHERE source_id=?',(source_id,))
            db.execute('DELETE FROM collection_withdrawals WHERE source_id=?',(source_id,))
            # Prevent a newly configured source with the same stable ID from
            # silently inheriting a previously deleted grant.
            for row in db.execute('SELECT connection_id,chat_id,policy_json FROM collection_grants').fetchall():
                policy=json.loads(row['policy_json'])
                policy['source_ids']=[s for s in policy['source_ids'] if s!=source_id]
                if policy['source_ids'] or policy.get('historical_sources'):
                    db.execute('UPDATE collection_grants SET policy_json=? WHERE connection_id=? AND chat_id=?',
                               (canonical(policy),row['connection_id'],row['chat_id']))
                else:
                    db.execute('DELETE FROM collection_grants WHERE connection_id=? AND chat_id=?',(row['connection_id'],row['chat_id']))
            for row in db.execute('SELECT category_id,source_ids_json FROM collection_category_access').fetchall():
                ids=[s for s in json.loads(row['source_ids_json']) if s!=source_id]
                db.execute('UPDATE collection_category_access SET source_ids_json=? WHERE category_id=?',(canonical(ids),row['category_id']))
            row=db.execute("SELECT value FROM collection_meta WHERE key='owner_source_ids'").fetchone()
            if row is not None:
                db.execute("UPDATE collection_meta SET value=? WHERE key='owner_source_ids'",(canonical([s for s in json.loads(row[0]) if s!=source_id]),))
            self._mark_memory(db,source_id=source_id)
            self._policy_bump(db)

    def facts(self, source_ids):
        """Typed approved fields only. This method cannot return raw message text."""
        _require(isinstance(source_ids,(list,tuple)) and 1 <= len(source_ids) <= MAX_SOURCES
                 and all(_id(i) and i < 0 for i in source_ids), 'collector_source_invalid')
        with self._db() as db:
            marks=','.join('?' for _ in source_ids)
            rows=db.execute('''SELECT f.*,s.title,r.origin_link FROM collection_facts f
                JOIN collection_sources s USING(source_id) JOIN collection_raw r USING(source_id,message_id)
                WHERE s.enabled=1 AND s.revision=f.source_revision AND r.deleted=0 AND f.source_id IN ('''+marks+''')
                AND NOT EXISTS(SELECT 1 FROM collection_withdrawals w WHERE w.event_key=f.event_key AND w.withdrawn_at>=f.sent_at)
                ORDER BY f.sent_at DESC,f.message_id DESC LIMIT 2001''',tuple(source_ids)).fetchall()
            # A partial window could hide an old cancellation. Fail closed.
            _require(len(rows)<=2000,'collector_retrieval_limit')
            return int(db.execute("SELECT value FROM collection_meta WHERE key='epoch'").fetchone()[0]), tuple(dict(r) for r in rows)
