"""Bounded local profile versions; no model calls, permissions or cross-chat text.

Versions are reversible local sample selections, never model weight training.
Deleting or revoking an underlying source retires all old snapshots for this dialogue
so an owner rollback cannot resurrect content whose provenance was revoked.
"""
import json
import hashlib

MAX_VERSIONS = 20


def identity(key):
    return key.owner_id, key.connection_id, key.chat_id


def schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS style_adaptation_state (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1, version INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(owner_id,connection_id,chat_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS style_adaptation_versions (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        version INTEGER NOT NULL, recorded_at REAL NOT NULL, reason TEXT NOT NULL,
        snapshot TEXT NOT NULL, PRIMARY KEY(owner_id,connection_id,chat_id,version))''')
    db.execute('''CREATE TABLE IF NOT EXISTS style_adaptation_exclusions (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        source_id TEXT NOT NULL, PRIMARY KEY(owner_id,connection_id,chat_id,source_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS style_adaptation_sources (
        owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
        message_id INTEGER NOT NULL, content_hash TEXT NOT NULL,
        PRIMARY KEY(owner_id,connection_id,chat_id,message_id))''')


def same_source(db,key,message_id,text):
    row=db.execute('SELECT content_hash FROM style_adaptation_sources WHERE owner_id=? AND connection_id=? '
        'AND chat_id=? AND message_id=?',(*identity(key),message_id)).fetchone()
    return bool(row and row[0]==hashlib.sha256((text if isinstance(text,str) else '').encode()).hexdigest())


def record_source(db,key,message_id,text):
    db.execute('INSERT OR REPLACE INTO style_adaptation_sources VALUES(?,?,?,?,?)',
        (*identity(key),message_id,hashlib.sha256((text if isinstance(text,str) else '').encode()).hexdigest()))
    db.execute('DELETE FROM style_adaptation_sources WHERE owner_id=? AND connection_id=? AND chat_id=? '
        'AND message_id NOT IN (SELECT message_id FROM style_adaptation_sources WHERE owner_id=? '
        'AND connection_id=? AND chat_id=? ORDER BY message_id DESC LIMIT 200)',(*identity(key),*identity(key)))


def state(db, key):
    if db.execute('PRAGMA query_only').fetchone()[0]:
        return db.execute('SELECT enabled,version FROM style_adaptation_state WHERE owner_id=? '
            'AND connection_id=? AND chat_id=?',identity(key)).fetchone() or (1,0)
    schema(db)
    db.execute('INSERT OR IGNORE INTO style_adaptation_state VALUES(?,?,?,1,0)', identity(key))
    return db.execute('SELECT enabled,version FROM style_adaptation_state WHERE owner_id=? '
                      'AND connection_id=? AND chat_id=?', identity(key)).fetchone()


def accepts(db, key, source_id):
    enabled, _ = state(db, key)
    return bool(enabled) and not db.execute('SELECT 1 FROM style_adaptation_exclusions '
        'WHERE owner_id=? AND connection_id=? AND chat_id=? AND source_id=?',
        (*identity(key), source_id)).fetchone()


def clear_history(db, key):
    """Call in the source-clear transaction; never resurrect erased style data."""
    schema(db)
    db.execute('DELETE FROM style_adaptation_versions WHERE owner_id=? AND connection_id=? AND chat_id=?',
               identity(key))


def checkpoint(db, key, clock, reason):
    _, version = state(db, key)
    observations = [list(row) for row in db.execute('SELECT message_id,style,characters,words,lines,starts_lower '
        'FROM owner_speech_observations WHERE owner_id=? AND connection_id=? AND chat_id=? '
        'ORDER BY message_id DESC LIMIT 200', identity(key))]
    examples = [list(row) for row in db.execute('SELECT example_id,style,category,source,source_id,text,approved,created_at '
        "FROM personalization_examples WHERE owner_id=? AND connection_id=? AND chat_id=? "
        "AND (source_id LIKE 'manual_owner_event:%' OR source_id LIKE 'reviewed_draft:%') ORDER BY created_at DESC,example_id LIMIT 12", identity(key))]
    snapshot = json.dumps({'observations': observations, 'examples': examples}, ensure_ascii=False, separators=(',', ':'))
    version += 1
    db.execute('UPDATE style_adaptation_state SET version=? WHERE owner_id=? AND connection_id=? AND chat_id=?',
               (version, *identity(key)))
    db.execute('INSERT INTO style_adaptation_versions VALUES(?,?,?,?,?,?,?)',
               (*identity(key), version, clock(), reason, snapshot))
    db.execute('DELETE FROM style_adaptation_versions WHERE owner_id=? AND connection_id=? AND chat_id=? AND version NOT IN '
        '(SELECT version FROM style_adaptation_versions WHERE owner_id=? AND connection_id=? AND chat_id=? '
        'ORDER BY version DESC LIMIT ?)', (*identity(key), *identity(key), MAX_VERSIONS))
    return version


def view(db, key):
    enabled, version = state(db, key)
    rows = db.execute('SELECT version,recorded_at,reason FROM style_adaptation_versions '
        'WHERE owner_id=? AND connection_id=? AND chat_id=? ORDER BY version DESC LIMIT ?',
        (*identity(key), MAX_VERSIONS)).fetchall()
    sample_counts=dict(db.execute('SELECT style,count(*) FROM owner_speech_observations '
        'WHERE owner_id=? AND connection_id=? AND chat_id=? GROUP BY style',identity(key)))
    approved={'owner':0,'history':0,'ai':0};pending=0
    for style,source,source_id,accepted,text in db.execute('SELECT style,source,source_id,approved,text '
            "FROM personalization_examples WHERE owner_id=? AND connection_id=? AND chat_id=? AND category='desired'",
            identity(key)):
        if not accepted:
            pending+=1
        elif not source_id.startswith('manual_owner_event:') or sample_counts.get(style,0)>=5:
            if source == 'history':
                from historical_style import valid_example
                if not valid_example(db,key,source_id,text):
                    continue
            if source in approved:approved[source]+=1
    from historical_traits import current
    numeric,_=current(db,key)
    evidence={'manual_samples':sum(sample_counts.values()),
              'historical_numeric_samples':numeric.get('samples',0),
              'manual_styles_ready':sorted(style for style,count in sample_counts.items() if count>=5),
              'approved_examples':approved,'pending_review':pending,
              'status':('available' if any(approved.values()) or numeric else 'review_required' if pending
                        else 'collecting' if sample_counts else 'empty')}
    return {'enabled': bool(enabled), 'version': version,
            'versions': [{'version': r[0], 'recorded_at': r[1], 'reason': r[2]} for r in rows],
            'minimum_samples': 5, 'maximum_samples': 200, 'maximum_versions': MAX_VERSIONS,
            'method': 'local_examples_and_numeric_traits', 'evidence': evidence}


def rollback(db, key, version, clock):
    row = db.execute('SELECT snapshot FROM style_adaptation_versions WHERE owner_id=? AND connection_id=? '
        'AND chat_id=? AND version=?', (*identity(key), version)).fetchone()
    if row is None:
        return False
    payload = json.loads(row[0])
    db.execute('DELETE FROM owner_speech_observations WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key))
    db.execute("DELETE FROM personalization_examples WHERE owner_id=? AND connection_id=? AND chat_id=? "
               "AND (source_id LIKE 'manual_owner_event:%' OR source_id LIKE 'reviewed_draft:%')", identity(key))
    blocked = {r[0] for r in db.execute('SELECT source_id FROM style_adaptation_exclusions '
        'WHERE owner_id=? AND connection_id=? AND chat_id=?', identity(key))}
    for record in payload['observations'][:200]:
        if 'manual_owner_event:' + str(record[0]) not in blocked:
            db.execute('INSERT OR REPLACE INTO owner_speech_observations VALUES(?,?,?,?,?,?,?,?,?)',
                       (*identity(key), *record))
    count = db.execute('SELECT count(*) FROM personalization_examples WHERE owner_id=? AND connection_id=? AND chat_id=?',
                       identity(key)).fetchone()[0]
    for record in payload['examples'][:max(0, min(12, 120-count))]:
        if record[4] not in blocked:
            db.execute('INSERT OR REPLACE INTO personalization_examples VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       (*identity(key), *record))
    checkpoint(db, key, clock, 'rollback')
    return True
