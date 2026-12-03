"""Revocable academic evidence bridge; no second response or model process."""
from dataclasses import dataclass
from enum import Enum
import os
from pathlib import Path

import storage
from academic_collection import AcademicCollectionStore, canonical
from academic_collector import private_directory
from academic_knowledge import AcademicError, retrieve
from academic_retrieval import retrieve_organisational


@dataclass(frozen=True)
class AcademicContext:
    rendered: str
    current: object
    status: str = 'not_requested'
    access: bool = False
    timetable: object = None
    publication_dates: tuple = ()
    source_scope_answer: str = ''


def configured_store(owner_id, owner_guard):
    path=os.getenv('ACADEMIC_COLLECTION_PATH','')
    if not path:
        return None
    if not Path(path).is_file():
        raise AcademicError('academic_store_unavailable')
    return AcademicCollectionStore(path,owner_id=owner_id,owner_guard=owner_guard,private_guard=private_directory)


class MemoryPreparation(Enum):
    CURRENT = 'current'
    CLEARED = 'cleared'
    BLOCKED = 'blocked'


def prepare_academic_memory(store, dialogs, key, *, directory=None):
    """Settle only the access metadata before admitting a fresh inbound message."""
    if store is None:
        return MemoryPreparation.CURRENT
    try:
        # Direct owner approval of an existing draft may be the first action
        # after category membership changed. Refresh here, not only while
        # building a new response, so both draft-send gates fence old evidence.
        from academic_category import category_scope
        if directory is None:
            from contact_directory import ContactDirectory
            directory=ContactDirectory()
        ids,scope_version=category_scope(store,key,directory)
        store.track_category_scope(key,scope_version,active=bool(ids))
        epoch=store.pending_memory(key)
        if epoch is None:
            return MemoryPreparation.CURRENT
        snapshot=dialogs.export_snapshot(key)
        if snapshot is not None and not dialogs.invalidate_academic_memory(key,expected_revision=snapshot.revision,
                expected_global_revision=snapshot.global_revision,owner_guard=store.owner_guard):
            return MemoryPreparation.BLOCKED
        if store.ack_memory(key,epoch) is not True:
            return MemoryPreparation.BLOCKED
        return MemoryPreparation.CLEARED
    except Exception:
        # Metadata only: no raw corpus/DB exceptions are logged or sent.
        return MemoryPreparation.BLOCKED


def invalidate_pending(store, dialogs, key, *, directory=None):
    """A previously captured snapshot or draft remains stale even after successful cleanup."""
    return prepare_academic_memory(store, dialogs, key, directory=directory) is MemoryPreparation.CURRENT


def build_academic_context(snapshot,text,dialogs,owner_guard,*,history=()):
    """Call for every response, even official-document/ordinary questions.

    Caller includes rendered in the existing fivefold input budget and calls
    current immediately before provider work and every eventual send/approval.
    """
    key=snapshot.key
    try:
        store=configured_store(key.owner_id,owner_guard)
        category_rendered=''; category_current=lambda:True
        category_status='not_requested'; category_access=False
        publication_dates=(); source_scope_answer=''
        if store is not None:
            from academic_category import category_context_details
            from contact_directory import ContactDirectory
            directory=ContactDirectory()
        if not invalidate_pending(store,dialogs,key,directory=directory if store is not None else None):
            return AcademicContext('',lambda:False)
        timetable=None
        if store is not None:
            from group_timetable import timetable_for
            timetable=timetable_for(key,text,directory)
            category_query='' if timetable and timetable.standalone else text
            category=category_context_details(store,key,category_query,directory=directory,
                owner_guard=owner_guard,max_chars=2996,history=history)
            category_rendered,category_current=category.rendered,category.current
            category_status,category_access=category.status,category.access
            publication_dates=category.publication_dates
            source_scope_answer=category.source_scope_answer
            if timetable:
                space=2996-len(timetable.text)-2
                extra=category_rendered if 0 < len(category_rendered) <= space else ''
                category_rendered='\n\n'.join(part for part in (timetable.text, extra) if part)
                category_status,category_access='evidence',True
        policy=store.policy_for(key) if store else {'source_ids':[],'historical_sources':[]}
        def grant_version(value):
            return canonical({k:value.get(k) for k in ('source_ids','groups','courses',
                              'historical_sources','source_revisions','access_revision')})
        version=grant_version(policy)
        live=''; live_result={}; historical=()
        # An empty query is the runtime's revocation-only check before every
        # response path. Retrieval requires real text and must not turn an
        # authorised recipient into a permanently blocked dialogue.
        if store is not None and text:
            if policy['source_ids'] and not (timetable and timetable.standalone):
                live_result=retrieve_organisational(store,text,source_ids=policy['source_ids'],
                    allowed_groups=policy['groups'],allowed_courses=policy['courses'],
                    limit=5,max_chars=2996,owner_guard=owner_guard)
                live=live_result['rendered']
        # Explicit category access takes priority in the bounded evidence block;
        # it never changes historical/structured-fact grants for other contacts.
        if category_rendered:
            live=''
            live_result={}
        available=2996-len(live)-len(category_rendered)-(2 if live or category_rendered else 0)
        historical_sources=policy.get('historical_sources',[])
        if historical_sources and text and available>0:
            historical=retrieve(Path(storage.DB_PATH).with_name('academic-knowledge.sqlite'),text,
                owner_id=key.owner_id,sources=tuple(historical_sources),max_chars=available,owner_guard=owner_guard)
        rendered='\n\n'.join(part for part in (category_rendered,live,*[r['rendered'] for r in historical]) if part)
        def evidence_version(rows):
            return canonical([{k:r.get(k) for k in ('source_id','source','message_id',
                'source_hash','rendered','status','evidence_ids')} for r in rows])
        live_version=evidence_version(live_result.get('results',()))
        historical_version=evidence_version(historical)
        def current():
            try:
                if owner_guard() is not True:
                    return False
                if category_current() is not True or (timetable and not timetable.current()):
                    return False
                if store is None:
                    return True
                if grant_version(store.policy_for(key))!=version:
                    return False
                # A contextual follow-up can reuse earlier academic facts in its
                # history even when this query selected no new evidence. Durable
                # invalidation must fence that history before the empty shortcut.
                if store.pending_memory(key) is not None:
                    return False
                # Unrelated traffic does not set this recipient's invalidation.
                if not rendered:
                    return True
                if live:
                    fresh=retrieve_organisational(store,text,source_ids=policy['source_ids'],
                        allowed_groups=policy['groups'],allowed_courses=policy['courses'],
                        limit=5,max_chars=2996,owner_guard=owner_guard)
                    if fresh['rendered']!=live or evidence_version(fresh.get('results',()))!=live_version:
                        return False
                if historical:
                    fresh=retrieve(Path(storage.DB_PATH).with_name('academic-knowledge.sqlite'),text,
                        owner_id=key.owner_id,sources=tuple(historical_sources),max_chars=available,owner_guard=owner_guard)
                    if evidence_version(fresh)!=historical_version:
                        return False
                return owner_guard() is True and grant_version(store.policy_for(key))==version
            except Exception:
                return False
        return AcademicContext(rendered,current,category_status,category_access,timetable,
                               publication_dates,source_scope_answer)
    except Exception:
        return AcademicContext('',lambda:False)
