"""Revocable numeric history traits, never raw examples, names or private facts.

Owner-authorized historical statistics may be used with managed privacy. Each
promotion is bound to the current policy fence and bounded original-record hashes.
No export, session, provider or media is opened. There is no automatic promoter.
"""
import json
import re
import statistics
import uuid

from historical_style import digest, identity, require, table, validate_record


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS historical_numeric_profiles (
        owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,
        profile_id TEXT NOT NULL,export_sha256 TEXT NOT NULL,policy_fence TEXT NOT NULL,
        revision INTEGER NOT NULL,status TEXT NOT NULL,traits TEXT NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,profile_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS historical_numeric_sources (
        owner_id INTEGER NOT NULL,connection_id TEXT NOT NULL,chat_id INTEGER NOT NULL,
        profile_id TEXT NOT NULL,message_id INTEGER NOT NULL,record_fingerprint TEXT NOT NULL,
        imported_fingerprint TEXT NOT NULL,sent_at TEXT NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,profile_id,message_id))''')
    db.execute('''CREATE INDEX IF NOT EXISTS historical_numeric_message
        ON historical_numeric_sources(connection_id,chat_id,message_id)''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS historical_numeric_revoke
        AFTER UPDATE OF status,revision ON historical_numeric_profiles
        WHEN NEW.status!='active' AND (OLD.status='active' OR NEW.revision!=OLD.revision)
        BEGIN
          UPDATE personalization_policy SET revision=revision+1,context_epoch=context_epoch+1
            WHERE owner_id=NEW.owner_id AND connection_id=NEW.connection_id AND chat_id=NEW.chat_id;
          UPDATE personalization_drafts SET state='cancelled',version=version+1
            WHERE owner_id=NEW.owner_id AND connection_id=NEW.connection_id AND chat_id=NEW.chat_id
            AND state IN ('prepared','ready');
        END''')
    scoped='owner_id={r}.owner_id AND connection_id={r}.connection_id AND chat_id={r}.chat_id'
    triggers=[
        ('dialog_memory','UPDATE OF excluded','NEW',scoped,'WHEN NEW.excluded!=0'),
        ('dialog_memory','DELETE','OLD',scoped,''),
        ('memory_archive_fences','INSERT','NEW',scoped,''),
        ('memory_archive_fences','UPDATE','NEW',scoped,''),
        ('style_adaptation_state','UPDATE OF enabled','NEW',scoped,'WHEN NEW.enabled=0'),
        ('style_adaptation_exclusions','INSERT','NEW',scoped,''),
        ('privacy_policy','UPDATE OF revision','NEW','owner_id={r}.owner_id','WHEN NEW.revision!=OLD.revision'),
        ('privacy_recipients','UPDATE','NEW',scoped,''),
        ('privacy_recipients','INSERT','NEW',scoped,''),
    ]
    source_events=[('messages','INSERT','NEW'),('messages','UPDATE OF current_text,deleted,sender_id,chat_id,business_connection_id,message_id','OLD'),
        ('messages','DELETE','OLD'),('imported_chat_text','UPDATE','OLD'),('imported_chat_text','DELETE','OLD'),
        ('conversation_ledger','INSERT','NEW'),('conversation_ledger','UPDATE','NEW'),
        ('messages','UPDATE OF current_text,deleted,sender_id,chat_id,business_connection_id,message_id','NEW'),
        ('imported_chat_text','UPDATE','NEW'),('conversation_ledger','UPDATE','OLD')]
    for name,event,row in source_events:
        connection='business_connection_id' if name=='messages' else 'connection_id'
        where=f'''EXISTS(SELECT 1 FROM historical_numeric_sources s WHERE
            s.owner_id=historical_numeric_profiles.owner_id AND s.connection_id=historical_numeric_profiles.connection_id
            AND s.chat_id=historical_numeric_profiles.chat_id AND s.profile_id=historical_numeric_profiles.profile_id
            AND s.connection_id={{r}}.{connection} AND s.chat_id={{r}}.chat_id AND s.message_id={{r}}.message_id)'''
        triggers.append((name,event,row,where,''))
    for index,(name,event,row,where,condition) in enumerate(triggers):
        if table(db,name):
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS historical_numeric_source_{index}
                AFTER {event} ON {name} {condition} BEGIN
                UPDATE historical_numeric_profiles SET status='revoked',revision=revision+1
                WHERE status='active' AND {where.format(r=row)}; END''')


def fence(db,key):
    """Managed privacy is recorded, not bypassed for facts or raw excerpts."""
    owner=db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
    require(owner and owner[0]==str(key.owner_id))
    row=db.execute('SELECT excluded,control_revision FROM dialog_memory WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone()
    require(row and row[0]==0)
    require(not table(db,'memory_archive_fences') or not db.execute('SELECT 1 FROM memory_archive_fences WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone())
    require(table(db,'conversation_ledger'))
    enabled=db.execute('SELECT enabled FROM style_adaptation_state WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone()
    require(not enabled or enabled[0]==1)
    require(not db.execute('SELECT 1 FROM style_adaptation_exclusions WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone())
    global_privacy=db.execute('SELECT revision FROM privacy_policy WHERE owner_id=?',(key.owner_id,)).fetchone() if table(db,'privacy_policy') else None
    privacy=db.execute('SELECT revision,history_after_sequence FROM privacy_recipients WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone() if table(db,'privacy_recipients') else None
    return digest(json.dumps([*identity(key),row[1],tuple(global_privacy or (0,)),tuple(privacy or (0,0))],separators=(',',':')))


def _imported(record):
    return digest(json.dumps([record.sender_id,record.sent_at,'text',record.text],ensure_ascii=False))


def measure(records):
    texts=[r.text.strip() for r in records]
    def percent(check): return round(100*sum(bool(check(t)) for t in texts)/len(texts))
    return dict(source='historical_owner_records',scope='dialogue',samples=len(texts),
        owner_unknown_samples=sum(r.role=='owner_unknown' for r in records),
        owner_manual_history_samples=sum(r.role=='owner_manual' for r in records),
        typical_characters=int(statistics.median(len(t) for t in texts)),
        typical_words=int(statistics.median(len(t.split()) for t in texts)),
        typical_lines=int(statistics.median(len(t.splitlines()) for t in texts)),
        lowercase_start_percent=percent(lambda t:next((c for c in t if c.isalpha()),'').islower()),
        question_percent=percent(lambda t:'?' in t),
        final_period_percent=percent(lambda t:t.endswith('.')),
        exclamation_percent=percent(lambda t:'!' in t),
        emoji_percent=percent(lambda t:any(0x1F300<=ord(c)<=0x1FAFF or 0x2600<=ord(c)<=0x27BF for c in t)))


def register(db,key,*,records,record_fingerprints,export_sha256,expected_fence):
    require(isinstance(records,(list,tuple)) and 10<=len(records)<=500
            and isinstance(record_fingerprints,(list,tuple)) and len(records)==len(record_fingerprints)
            and isinstance(export_sha256,str) and re.fullmatch('[a-f0-9]{64}',export_sha256))
    current=fence(db,key);require(current==expected_fence)
    require(sum(len(record.text.encode('utf-8')) for record in records)<=2*1024*1024)
    ids=set()
    for record,fingerprint in zip(records,record_fingerprints):
        validate_record(key,record,fingerprint)
        require(bool(record.text.strip()))
        require(record.message_id not in ids);ids.add(record.message_id)
        require(not db.execute('SELECT 1 FROM messages WHERE business_connection_id=? AND chat_id=? AND message_id=?',
                               (key.connection_id,key.chat_id,record.message_id)).fetchone())
        require(not db.execute('SELECT 1 FROM conversation_ledger WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?',
                               (*identity(key),record.message_id)).fetchone())
        if table(db,'imported_chat_text'):
            existing=db.execute('SELECT connection_id,fingerprint,sender_id,sent_at,source,text FROM imported_chat_text WHERE owner_id=? AND chat_id=? AND message_id=?',
                                (key.owner_id,key.chat_id,record.message_id)).fetchone()
            if existing:
                require(existing[0]==key.connection_id and existing[1]==_imported(record)
                        and digest(json.dumps(list(existing[2:]),ensure_ascii=False))==existing[1])
    # Replaying the exact active selection is a no-op, independent of input
    # order. Revoked/replaced selections still require a new promotion.
    active=db.execute("SELECT profile_id,revision,export_sha256,policy_fence FROM historical_numeric_profiles WHERE owner_id=? AND connection_id=? AND chat_id=? AND status='active'",identity(key)).fetchall()
    require(len(active)<=1)
    if active and active[0]['export_sha256']==export_sha256 and active[0]['policy_fence']==current:
        prior={tuple(row) for row in db.execute('SELECT message_id,record_fingerprint,imported_fingerprint,sent_at FROM historical_numeric_sources WHERE owner_id=? AND connection_id=? AND chat_id=? AND profile_id=?',(*identity(key),active[0]['profile_id']))}
        requested={(r.message_id,f,_imported(r),r.sent_at) for r,f in zip(records,record_fingerprints)}
        if prior==requested:
            return {'profile_id':active[0]['profile_id'],'source_revision':active[0]['revision'],
                    'samples':len(records),'changed':False}
    count=db.execute('SELECT count(*) FROM historical_numeric_profiles WHERE owner_id=? AND connection_id=? AND chat_id=?',identity(key)).fetchone()[0]
    require(count<20)
    db.execute("UPDATE historical_numeric_profiles SET status='replaced',revision=revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=? AND status='active'",identity(key))
    identifier=uuid.uuid4().hex
    traits=measure(records)
    db.execute('INSERT INTO historical_numeric_profiles VALUES(?,?,?,?,?,?,1,?,?)',
               (*identity(key),identifier,export_sha256,current,'active',json.dumps(traits,separators=(',',':'))))
    db.executemany('INSERT INTO historical_numeric_sources VALUES(?,?,?,?,?,?,?,?)',[
        (*identity(key),identifier,record.message_id,fingerprint,_imported(record),record.sent_at)
        for record,fingerprint in zip(records,record_fingerprints)])
    return {'profile_id':identifier,'source_revision':1,'samples':len(records),'changed':True}


def current(db,key):
    if not table(db,'historical_numeric_profiles'):return {},()
    rows=db.execute("SELECT * FROM historical_numeric_profiles WHERE owner_id=? AND connection_id=? AND chat_id=? AND status='active'",identity(key)).fetchall()
    if not rows:return {},()
    require(len(rows)==1)
    row=rows[0]
    try: allowed=fence(db,key)==row['policy_fence']
    except ValueError: allowed=False
    sources=db.execute('SELECT message_id,imported_fingerprint FROM historical_numeric_sources WHERE owner_id=? AND connection_id=? AND chat_id=? AND profile_id=?',
                       (*identity(key),row['profile_id'])).fetchall()
    allowed=allowed and 10<=len(sources)<=500
    if allowed:
        for source in sources:
            if (db.execute('SELECT 1 FROM messages WHERE business_connection_id=? AND chat_id=? AND message_id=?',
                    (key.connection_id,key.chat_id,source[0])).fetchone() or db.execute('SELECT 1 FROM conversation_ledger WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?',
                    (*identity(key),source[0])).fetchone()):
                allowed=False;break
            if table(db,'imported_chat_text'):
                imported=db.execute('SELECT connection_id,fingerprint,sender_id,sent_at,source,text FROM imported_chat_text WHERE owner_id=? AND chat_id=? AND message_id=?',
                                    (key.owner_id,key.chat_id,source[0])).fetchone()
                if imported and (imported[0]!=key.connection_id or imported[1]!=source[1]
                        or digest(json.dumps(list(imported[2:]),ensure_ascii=False))!=imported[1]):
                    allowed=False;break
    if not allowed:
        if not db.execute('PRAGMA query_only').fetchone()[0]:
            db.execute("UPDATE historical_numeric_profiles SET status='revoked',revision=revision+1 WHERE owner_id=? AND connection_id=? AND chat_id=? AND profile_id=? AND status='active'",(*identity(key),row['profile_id']))
        return {},()
    traits=json.loads(row['traits'])
    numeric={'samples','owner_unknown_samples','owner_manual_history_samples','typical_characters',
             'typical_words','typical_lines','lowercase_start_percent','question_percent',
             'final_period_percent','exclamation_percent','emoji_percent'}
    require(set(traits)==numeric|{'source','scope'} and traits['source']=='historical_owner_records'
            and traits['scope']=='dialogue' and all(type(traits[k]) is int and 0<=traits[k]<=32000 for k in numeric)
            and traits['samples']==len(sources) and traits['owner_unknown_samples']+traits['owner_manual_history_samples']==len(sources)
            and all(traits[k]<=100 for k in numeric if k.endswith('_percent')))
    return traits, (row['profile_id'],row['revision'],row['export_sha256'],row['policy_fence'])


def revoke_messages(db,key,message_ids):
    if not table(db,'historical_numeric_profiles'):return
    for message in message_ids:
        db.execute("""UPDATE historical_numeric_profiles SET status='revoked',revision=revision+1
            WHERE owner_id=? AND connection_id=? AND chat_id=? AND status='active'
            AND profile_id IN (SELECT profile_id FROM historical_numeric_sources
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND message_id=?)""",
            (*identity(key),*identity(key),message))
