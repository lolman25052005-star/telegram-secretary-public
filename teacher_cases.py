"""Private durable outbox. A Gmail call or Telegram dispatch is never replayed blindly."""
from contextlib import contextmanager
import secrets
import sqlite3
import time

import storage


DRAFTS = ('teacher', 'question', 'confirm')
DAY = 86400


class TeacherCases:
    def __init__(self, connect=None, clock=time.time):
        self.connect = connect or (lambda: sqlite3.connect(storage.DB_PATH, timeout=2))
        self.clock = clock
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS teacher_cases (
                    id TEXT PRIMARY KEY, owner INTEGER NOT NULL, connection TEXT NOT NULL,
                    peer INTEGER NOT NULL, anchor INTEGER NOT NULL, state TEXT NOT NULL,
                    question TEXT NOT NULL DEFAULT '', name TEXT NOT NULL DEFAULT '',
                    department TEXT NOT NULL DEFAULT '', choices TEXT NOT NULL DEFAULT '', email TEXT NOT NULL DEFAULT '',
                    source_url TEXT NOT NULL DEFAULT '', gmail_id TEXT NOT NULL DEFAULT '',
                    thread_id TEXT NOT NULL DEFAULT '', rfc_id TEXT NOT NULL DEFAULT '',
                    reply_id TEXT NOT NULL DEFAULT '', answer TEXT NOT NULL DEFAULT '',
                    created INTEGER NOT NULL, updated INTEGER NOT NULL, checked INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(owner,connection,peer,anchor));
                CREATE INDEX IF NOT EXISTS teacher_cases_scope ON teacher_cases(owner,connection,peer,state);
                CREATE UNIQUE INDEX IF NOT EXISTS teacher_cases_draft ON teacher_cases(owner,connection,peer)
                    WHERE state IN ('teacher','question','confirm');
                CREATE UNIQUE INDEX IF NOT EXISTS teacher_cases_sent ON teacher_cases(owner,gmail_id)
                    WHERE gmail_id!='';
                CREATE UNIQUE INDEX IF NOT EXISTS teacher_cases_reply ON teacher_cases(owner,reply_id)
                    WHERE reply_id!='';
                CREATE TABLE IF NOT EXISTS teacher_case_events(owner INTEGER,connection TEXT,peer INTEGER,
                    event INTEGER,created INTEGER NOT NULL,PRIMARY KEY(owner,connection,peer,event));
                CREATE TABLE IF NOT EXISTS teacher_case_lookups(owner INTEGER,connection TEXT,peer INTEGER,
                    event INTEGER,created INTEGER NOT NULL,PRIMARY KEY(owner,connection,peer,event));
                CREATE TABLE IF NOT EXISTS teacher_sent_scans(owner INTEGER,connection TEXT,peer INTEGER,
                    event INTEGER,created INTEGER NOT NULL,PRIMARY KEY(owner,connection,peer,event));
            """)
            db.execute('BEGIN IMMEDIATE')
            existing={r['name'] for r in db.execute('PRAGMA table_info(teacher_cases)')}
            for column in ('check_sent','sent_verified','uncertain_noticed'):
                if column not in existing:
                    db.execute(f"ALTER TABLE teacher_cases ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            if 'uncertain_noticed' not in existing:
                # Older scans recorded both partial and complete negatives as 2.
                db.execute("UPDATE teacher_cases SET check_sent=1 WHERE state='confirm' AND check_sent=2")
            if 'related_id' not in existing:
                db.execute("ALTER TABLE teacher_cases ADD COLUMN related_id TEXT NOT NULL DEFAULT ''")

    @contextmanager
    def db(self):
        db = self.connect()
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def scope(key):
        return (key.owner_id, key.connection_id, key.chat_id)

    def seen(self, key, event):
        with self.db() as db:
            return db.execute('SELECT 1 FROM teacher_case_events WHERE owner=? AND connection=? AND peer=? AND event=?',
                              (*self.scope(key), event)).fetchone() is not None

    def latest(self, key, *, draft=False):
        with self.db() as db:
            sql = 'SELECT * FROM teacher_cases WHERE owner=? AND connection=? AND peer=?'
            if draft:
                sql += " AND state IN ('teacher','question','confirm') AND created>?"
                args = (*self.scope(key), self.clock()-DAY)
            else:
                args = self.scope(key)
            row=db.execute(sql+' ORDER BY created DESC,rowid DESC LIMIT 1',args).fetchone()
            if row and row['state']=='existing':
                return db.execute("""SELECT * FROM teacher_cases WHERE id=? AND owner=? AND connection=?
                    AND peer=? AND created>?""",(row['related_id'],*self.scope(key),self.clock()-30*DAY)).fetchone()
            return row

    def start(self, key, event, question='', *, check_sent=False):
        scope = self.scope(key)
        now = int(self.clock())
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("UPDATE teacher_cases SET state='expired' WHERE state IN ('teacher','question','confirm') AND created<=?", (now-DAY,))
            db.execute('DELETE FROM teacher_case_events WHERE created<?', (now-45*DAY,))
            db.execute('DELETE FROM teacher_case_lookups WHERE created<?', (now-DAY,))
            db.execute('DELETE FROM teacher_cases WHERE created<?', (now-45*DAY,))
            if db.execute('SELECT count(*) FROM teacher_cases WHERE owner=? AND connection=? AND peer=? AND created>?',
                          (*scope,now-DAY)).fetchone()[0]>=5:
                return None
            if db.execute('SELECT count(*) FROM teacher_cases WHERE owner=? AND created>?',(key.owner_id,now-DAY)).fetchone()[0]>=80:
                return None
            inserted=db.execute('INSERT OR IGNORE INTO teacher_case_events VALUES(?,?,?,?,?)',(*scope,event,now))
            if not inserted.rowcount:
                return None
            token = secrets.token_hex(12)
            created=db.execute("""INSERT OR IGNORE INTO teacher_cases
                (id,owner,connection,peer,anchor,state,question,created,updated,check_sent)
                VALUES(?,?,?,?,?,'teacher',?,?,?,?)""",(token,*scope,event,question,now,now,int(check_sent)))
            return db.execute('SELECT * FROM teacher_cases WHERE id=?',(token,)).fetchone() if created.rowcount else None

    def admit_lookup(self,row,event):
        now=int(self.clock())
        scope=(row['owner'],row['connection'],row['peer'])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            n=db.execute("""SELECT count(*) FROM teacher_case_lookups WHERE owner=? AND connection=?
                            AND peer=? AND created>?""",(*scope,now-DAY)).fetchone()[0]
            if n>=12:return False
            return bool(db.execute('INSERT OR IGNORE INTO teacher_case_lookups VALUES(?,?,?,?,?)',
                                   (*scope,event,now)).rowcount)

    def admit_scan(self,row,event):
        now=int(self.clock())
        scope=(row['owner'],row['connection'],row['peer'])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM teacher_sent_scans WHERE created<=?',(now-DAY,))
            total,peer=db.execute('''SELECT count(*),sum(connection=? AND peer=?)
                FROM teacher_sent_scans WHERE owner=?''',(scope[1],scope[2],scope[0])).fetchone()
            if total>=40 or (peer or 0)>=8:return False
            return bool(db.execute('INSERT OR IGNORE INTO teacher_sent_scans VALUES(?,?,?,?,?)',
                                   (*scope,event,now)).rowcount)

    def finish_scan(self,row,outcome):
        if outcome not in {'manual_match','manual_possible','confirm','incomplete'}:raise ValueError('invalid_search_outcome')
        with self.db() as db:
            return bool(db.execute("""UPDATE teacher_cases SET state=?,check_sent=?,updated=?
                WHERE id=? AND owner=? AND connection=? AND peer=? AND state='confirm'
                AND check_sent=1 AND email=? AND question=?""",
                ('confirm' if outcome=='incomplete' else outcome,3 if outcome=='incomplete' else 2,int(self.clock()),row['id'],row['owner'],
                 row['connection'],row['peer'],row['email'],row['question'])).rowcount)

    def reviewed_no_match(self,owner,token):
        """An owner's negative manual search can reopen a fresh draft, never a dispatch."""
        now=int(self.clock())
        with self.db() as db:
            try:
                return bool(db.execute("""UPDATE teacher_cases SET state='confirm',check_sent=2,updated=?
                    WHERE owner=? AND id=? AND created>? AND
                    (state='manual_possible' OR (state='confirm' AND check_sent=3))""",
                    (now,owner,token,now-DAY)).rowcount)
            except sqlite3.IntegrityError:
                # A more recent draft in this dialogue takes precedence.
                return False

    def transition(self, row, expected, state, *, event=None, **fields):
        allowed = {'name','department','choices','email','source_url','question','gmail_id','thread_id','rfc_id','reply_id','answer','check_sent','sent_verified','related_id'}
        if set(fields)-allowed:
            raise ValueError('Unexpected case field')
        now=int(self.clock())
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            if event is not None and db.execute('SELECT 1 FROM teacher_case_events WHERE owner=? AND connection=? AND peer=? AND event=?',
                    (row['owner'],row['connection'],row['peer'],event)).fetchone():
                return False
            if state=='dispatch':
                if row['check_sent'] not in (0,2):
                    return False
                pending=db.execute("""SELECT 1 FROM teacher_cases WHERE owner=? AND connection=? AND peer=?
                    AND email=? AND question=? AND state IN ('manual_possible','uncertain','dispatch')
                    AND created>? LIMIT 1""",(row['owner'],row['connection'],row['peer'],row['email'],
                    row['question'],now-30*DAY)).fetchone()
                if pending:
                    return False
                # At most one request per sender/teacher/day, two per sender/day, four per teacher/day.
                sent="state NOT IN ('teacher','question','confirm','cancelled','expired','existing','manual_match','manual_possible')"
                counts=db.execute(f'''SELECT sum(peer=? AND connection=?),sum(email=?),sum(peer=? AND connection=? AND email=?)
                    FROM teacher_cases WHERE owner=? AND updated>? AND {sent}''',
                    (row['peer'],row['connection'],row['email'],row['peer'],row['connection'],row['email'],row['owner'],now-DAY)).fetchone()
                if (counts[0] or 0)>=2 or (counts[1] or 0)>=4 or (counts[2] or 0)>=1:
                    return False
            sets=','.join(k+'=?' for k in fields)
            if sets:
                sets+=','
            try:
                match=' WHERE id=? AND owner=? AND state=?'
                args=(row['id'],row['owner'],expected)
                if state=='dispatch':
                    match+=' AND check_sent=? AND email=? AND question=?'
                    args+=row['check_sent'],row['email'],row['question']
                changed=db.execute('UPDATE teacher_cases SET '+sets+'state=?,updated=?'+match,
                              (*fields.values(),state,now,*args)).rowcount
            except sqlite3.IntegrityError:
                return False
            if changed and event is not None:
                db.execute('INSERT INTO teacher_case_events VALUES(?,?,?,?,?)',
                           (row['owner'],row['connection'],row['peer'],event,now))
            return bool(changed)

    def poll_batch(self, owner):
        now=int(self.clock())
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DELETE FROM teacher_case_events WHERE owner=? AND created<?',(owner,now-45*DAY))
            db.execute('DELETE FROM teacher_case_lookups WHERE owner=? AND created<?',(owner,now-DAY))
            db.execute('DELETE FROM teacher_cases WHERE owner=? AND created<?',(owner,now-45*DAY))
            # Reconcile an ambiguous send via Sent search; never submit it a second time.
            db.execute("UPDATE teacher_cases SET state='uncertain' WHERE owner=? AND state='dispatch' AND updated<?",
                       (owner,now-300))
            db.execute("UPDATE teacher_cases SET state='delivery_unknown' WHERE owner=? AND state='delivering' AND updated<?",
                       (owner,now-300))
            db.execute("UPDATE teacher_cases SET state='waiting' WHERE owner=? AND state='notifying' AND updated<?",
                       (owner,now-300))
            rows=db.execute("""SELECT * FROM teacher_cases WHERE owner=? AND state IN
                ('waiting','sent_notice','uncertain','answer') AND created>? AND checked<? -
                CASE WHEN state!='uncertain' OR uncertain_noticed=0 THEN 85
                     WHEN updated>? THEN 300 WHEN updated>? THEN 3600 ELSE 21600 END
                ORDER BY checked,created LIMIT 5""",(owner,now-30*DAY,now,now-3600,now-DAY)).fetchall()
            db.executemany('UPDATE teacher_cases SET checked=? WHERE id=?',((now,r['id']) for r in rows))
            return rows

    def claim_uncertain_notice(self,row):
        with self.db() as db:
            return bool(db.execute("""UPDATE teacher_cases SET uncertain_noticed=1
                WHERE id=? AND owner=? AND state='uncertain' AND uncertain_noticed=0""",
                (row['id'],row['owner'])).rowcount)

    def by_id(self, owner, token):
        with self.db() as db:
            return db.execute('SELECT * FROM teacher_cases WHERE owner=? AND id=?',(owner,token)).fetchone()

    def related(self, key, *, email='', question=''):
        """Only this student's cases, directly bound to the requested teacher/topic."""
        with self.db() as db:
            rows=db.execute("""SELECT * FROM teacher_cases WHERE owner=? AND connection=? AND peer=?
                AND created>? AND state IN ('dispatch','uncertain','sent_notice','notifying','waiting',
                    'review','answer','next_contact','delivering','delivery_unknown','done')
                AND (?='' OR email=?) AND (?='' OR question=?)
                ORDER BY created DESC,rowid DESC LIMIT 2""",
                (*self.scope(key),self.clock()-30*DAY,email,email,question,question)).fetchall()
        return rows[0] if rows and (len(rows)==1 or email and question) else None

    def receipts(self, owner):
        with self.db() as db:
            return db.execute("""SELECT * FROM teacher_cases WHERE owner=? AND sent_verified=1
                ORDER BY updated DESC LIMIT 8""",(owner,)).fetchall()

    def reopen_delivery(self,key):
        with self.db() as db:
            if not db.execute("SELECT 1 FROM teacher_cases WHERE owner=? AND connection=? AND peer=? AND state='next_contact'",
                              self.scope(key)).fetchone():return
            db.execute("""UPDATE teacher_cases SET state='answer',checked=0 WHERE owner=? AND connection=? AND peer=?
                AND state='next_contact' AND created>?""",(*self.scope(key),self.clock()-30*DAY))

    def reviews(self, owner):
        with self.db() as db:
            return db.execute("""SELECT * FROM teacher_cases WHERE owner=? AND (state IN
                ('review','delivery_unknown','uncertain','manual_possible') OR (state='confirm' AND check_sent=3
                AND created>?)) ORDER BY updated DESC LIMIT 12""",(owner,self.clock()-DAY)).fetchall()
