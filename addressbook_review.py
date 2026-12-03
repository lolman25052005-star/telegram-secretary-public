"""Owner-only review of address-book cards, outside the chat and AI pipelines."""
import hashlib
import json
import re
import sqlite3
import unicodedata
import uuid
from pathlib import Path

from contact_directory import ContactDirectory


class ReviewError(ValueError):
    pass


def require(value, code):
    if not value:
        raise ReviewError(code)


def clean(value, maximum):
    require(isinstance(value, str) and len(value) <= maximum, 'invalid_text')
    require(not any(unicodedata.category(c) in {'Cs', 'Cc'} for c in value), 'invalid_text')
    return ' '.join(value.split())


def identifier(value):
    require(isinstance(value, str) and re.fullmatch('[0-9a-f]{32}', value), 'invalid_card_id')
    return value


def columns(row):
    return tuple(row[k] for k in ('hidden','private_name','name_fold','role','relationship','merged_into'))


def apply_review(db, plan, *, current_contacts, write=False):
    """Plan first, write atomically under caller's BEGIN IMMEDIATE transaction."""
    require(set(plan)=={'version','owner_id','remove','keep'} and plan['version']==1,'bad_plan')
    owner=plan['owner_id']
    require(type(owner) is int and owner>0,'bad_owner')
    require(isinstance(plan['keep'],list) and isinstance(plan['remove'],list) and
            len(plan['keep'])+len(plan['remove'])<=5000,'bad_plan_size')
    require(db.in_transaction,'no_transaction')
    db.row_factory=sqlite3.Row
    ContactDirectory._authorize(db,owner)
    cards={r['contact_id']:r for r in db.execute('SELECT * FROM contact_directory WHERE owner_id=?',(owner,))}
    by_id={r['telegram_user_id']:r['contact_id'] for r in cards.values() if r['telegram_user_id']}
    review_exists=ContactDirectory._exists(db,'contact_book_review')
    previous={r['contact_id']:columns(r) for r in db.execute('SELECT * FROM contact_book_review WHERE owner_id=?',(owner,))} if review_exists else {}
    latest={r['telegram_user_id']:(r['username'] or '').lower() for r in current_contacts}
    actions={}
    added={}
    def get_card(cid,uid):
        identifier(cid)
        require(cid in cards and cards[cid]['telegram_user_id']==uid,'stale_card_identity')
        return cid
    def queue(cid,values):
        require(cid not in actions,'repeated_or_conflicting_card')
        actions[cid]=values
    for item in plan['keep']:
        require(set(item)=={'contact_id','telegram_user_id','username','private_name','role','relationship','merge_from'},'bad_keep')
        uid=item['telegram_user_id']
        require(type(uid) is int and uid>0 and uid!=owner,'bad_telegram_id')
        tag=clean(item['username'],33).removeprefix('@')
        require(re.fullmatch(r'[A-Za-z0-9_]{1,32}',tag),'bad_tag')
        require(uid not in latest or latest[uid]==tag.lower(),'active_tag_changed')
        name=clean(item['private_name'],200)
        role=clean(item['role'],180)
        relation=clean(item['relationship'],300)
        cid=item['contact_id']
        if cid is None:
            cid=by_id.get(uid)
            if cid is None:
                cid=uuid.uuid5(uuid.NAMESPACE_OID,f'telegram-secretary-addressbook:{owner}:{uid}').hex
                require(cid not in cards and cid not in added,'card_collision')
                added[cid]=(uid,tag,name)
                by_id[uid]=cid
        else:
            get_card(cid,uid)
        require(isinstance(item['merge_from'],list),'bad_merge')
        if cid in cards and uid not in latest:
            known=(cards[cid]['username'] or '').lower()
            require(not known or known==tag.lower(),'stored_tag_changed')
        queue(cid,(0,name,name.casefold(),role,relation,None))
        for src in item['merge_from']:
            get_card(src,None)
            queue(src,(1,'','','','',cid))
    for item in plan['remove']:
        require(set(item) in ({'contact_id','telegram_user_id'},{'contact_id','telegram_user_id','reason'}),'bad_remove')
        uid=item['telegram_user_id']
        cid=get_card(item['contact_id'],uid)
        if item.get('reason')=='no_tag' and uid:
            require(not (latest.get(uid) if uid in latest else cards[cid]['username']),'tag_now_present')
        queue(cid,(1,'','','','',None))
    changed={k:v for k,v in actions.items() if previous.get(k)!=v}
    if write and changed:
        ContactDirectory._schema(db)
        for cid,(uid,tag,name) in added.items():
            name=name or '@'+tag
            db.execute('INSERT INTO contact_directory(owner_id,contact_id,telegram_user_id,name,name_fold,username,username_fold,priority) VALUES(?,?,?,?,?,?,?,0)',
                       (owner,cid,uid,name,name.casefold(),tag,tag.lower()))
        db.executemany('''INSERT INTO contact_book_review(owner_id,contact_id,hidden,private_name,name_fold,role,relationship,merged_into)
                          VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(owner_id,contact_id) DO UPDATE SET
                          hidden=excluded.hidden,private_name=excluded.private_name,name_fold=excluded.name_fold,role=excluded.role,
                          relationship=excluded.relationship,merged_into=excluded.merged_into''',
                       [(owner,cid,*v) for cid,v in changed.items()])
        ContactDirectory._bump(db,owner)
    return {'retained':len(plan['keep']),'excluded':len(plan['remove']),'merged':len(actions)-len(plan['keep'])-len(plan['remove']),
            'created':len(added),'changes':len(changed)}


def run():
    import argparse
    import os
    import sys
    from owner_chat_exports import configured_exports
    from owner_contact_sync import read_contact_snapshot
    parser=argparse.ArgumentParser()
    parser.add_argument('operation',choices=('check','apply'))
    parser.add_argument('sha256')
    args=parser.parse_args()
    require(re.fullmatch('[a-f0-9]{64}',args.sha256),'bad_plan_digest')
    raw=sys.stdin.buffer.read(2_000_001)
    require(len(raw)<=2_000_000 and hashlib.sha256(raw).hexdigest()==args.sha256,'bad_plan_digest')
    data=json.loads(raw)
    import storage
    uri=Path(storage.DB_PATH).absolute().as_uri()+'?mode='+('rw' if args.operation=='apply' else 'ro')
    db=sqlite3.connect(uri,uri=True,timeout=15)
    db.row_factory=sqlite3.Row
    try:
        owner=int(db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()[0])
        require(owner==data['owner_id'],'wrong_owner')
        snapshot=read_contact_snapshot(configured_exports(owner,lambda:True))[0]
        change=args.operation=='apply'
        db.execute('BEGIN IMMEDIATE' if change else 'BEGIN')
        # On application the code being used by the running service must know the
        # reviewed projection. Refuse to silently apply an ignored side table.
        if change:
            require(ContactDirectory._exists(db,'contact_book_review'),'patch_not_started')
        result=apply_review(db,data,current_contacts=snapshot['contacts'],write=change)
        if change:
            after=apply_review(db,data,current_contacts=snapshot['contacts'])
            require(after['changes']==0,'failed_readback')
            db.commit()
        else:db.rollback()
        print(json.dumps(result,separators=(',',':')))
    finally:db.close()

if __name__=='__main__':
    run()

