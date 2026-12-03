"""Private collector-to-bot contact metadata bridge; no message/session sharing."""
import hashlib
import json
import time

from contact_directory import ContactDirectory, MAX_CONTACTS
from owner_chat_exports import configured_exports, require

MAX_SNAPSHOT_BYTES=2*1024*1024
MAX_SNAPSHOT_AGE=900


def save_contact_snapshot(store,records,*,now=None):
    require(isinstance(records,list) and len(records)<=MAX_CONTACTS,'contact_snapshot_invalid')
    now=time.time() if now is None else now
    payload=json.dumps(dict(owner_id=store.owner_id,observed_at=now,contacts=records),
        ensure_ascii=False,separators=(',',':'))
    require(len(payload.encode('utf-8'))<=MAX_SNAPSHOT_BYTES,'contact_snapshot_limit')
    with store.db(write=True) as db:
        require(db.execute("SELECT value FROM export_meta WHERE key='owner'").fetchone()[0]==str(store.owner_id),'export_owner_denied')
        db.execute("INSERT INTO export_meta VALUES('contact_snapshot',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(payload,))


def read_contact_snapshot(store,*,now=None):
    now=time.time() if now is None else now
    with store.db() as db:
        require(db.execute("SELECT value FROM export_meta WHERE key='owner'").fetchone()[0]==str(store.owner_id),'export_owner_denied')
        row=db.execute("SELECT value FROM export_meta WHERE key='contact_snapshot'").fetchone()
    if row is None:return None
    require(len(row[0].encode('utf-8'))<=MAX_SNAPSHOT_BYTES,'contact_snapshot_limit')
    data=json.loads(row[0])
    require(type(data) is dict and set(data)=={'owner_id','observed_at','contacts'}
        and type(data['owner_id']) is int and data['owner_id']==store.owner_id
        and type(data['observed_at']) in (int,float)
        and 0<=now-data['observed_at']<=MAX_SNAPSHOT_AGE,'contact_snapshot_stale')
    require(isinstance(data['contacts'],list) and len(data['contacts'])<=MAX_CONTACTS,'contact_snapshot_invalid')
    return data,hashlib.sha256(row[0].encode('utf-8')).hexdigest()


def apply_contact_snapshot(owner,guard,*,store=None,directory=None,now=None):
    """Apply a fresh snapshot once, atomically per bot DB; return counts only."""
    import storage
    require(guard() is True,'export_owner_denied')
    store=configured_exports(owner,guard) if store is None else store
    if store is None:return None
    require(store.owner_id==owner,'export_owner_denied')
    result=read_contact_snapshot(store,now=now)
    if result is None:return None
    data,digest=result
    if storage.get_setting('contact_sync_digest')==digest:return None
    require(guard() is True,'export_owner_denied')
    directory=ContactDirectory() if directory is None else directory
    def current():
        latest=read_contact_snapshot(store,now=now)
        return guard() is True and latest is not None and latest[1]==digest
    counts=directory.sync_telegram_contacts(owner,data['contacts'],source_guard=current)
    # A repeated snapshot after a crash is idempotent and never sends anything.
    # Saving this marker is not authorization: every read still verifies owner.
    require(guard() is True,'export_owner_denied')
    storage.set_setting('contact_sync_digest',digest)
    storage.set_setting('contact_sync_status',json.dumps(dict(owner_id=owner,observed_at=data['observed_at'],**counts),separators=(',',':')))
    return counts


def contact_sync_status(owner):
    import storage
    try:
        data=json.loads(storage.get_setting('contact_sync_status') or '{}')
        fields=('updated','linked','merged','ambiguous','conflicts','limited')
        if (data.get('owner_id')!=owner or type(data.get('observed_at')) not in (int,float)
                or not all(type(data.get(k)) is int and 0<=data[k]<=MAX_CONTACTS for k in fields)):
            return None
        return {k:data[k] for k in ('observed_at',*fields)}
    except (ValueError,TypeError,AttributeError):
        return None
