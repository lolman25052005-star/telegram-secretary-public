"""Selected academic chat excerpts for the authenticated owner only.

This is deliberately separate from reviewed facts/Business recipient grants.
No Telegram client, network, credentials, shared reply memory or model calls.
"""
from dataclasses import dataclass
from typing import NamedTuple
import os
import re
import time

from academic_knowledge import (AcademicError, _require, category_message_is_safe,
                                category_named_terms, category_entity_key, roster_fragment)
from academic_retrieval import (ALIASES, raw_lexical_score, raw_terms, stem, terms,
                               raw_concepts, raw_subject_terms, raw_search_expansion)


@dataclass(frozen=True)
class OwnerAcademicContext:
    rendered: str
    current: object


class MessageSearchVersion(NamedTuple):
    sources: tuple
    messages: tuple
    source_titles: tuple
    publication_dates: tuple


def selected_sources(value):
    if not value:
        return ()
    _require(isinstance(value,str) and len(value)<=650, 'owner_academic_scope_invalid')
    parts=value.split(',')
    _require(1<=len(parts)<=30 and all(re.fullmatch(r'-[1-9][0-9]{0,18}',p.strip()) for p in parts),
             'owner_academic_scope_invalid')
    result=tuple(sorted(set(int(p) for p in parts)))
    _require(all(-(2**63)<p<0 for p in result), 'owner_academic_scope_invalid')
    return result


def owner_request_allowed(request, owner_id):
    return (type(owner_id) is int and owner_id>0 and type(request.user_id) is int and type(request.chat_id) is int
            and request.user_id==request.chat_id==owner_id
            and request.chat_type=='private' and request.user_is_bot is False
            and request.business_connection_id is None)


def _snippet(text, query_terms, limit):
    start=0
    for match in re.finditer(r'[а-яёa-z0-9]+',text.casefold()):
        if stem(match[0]) in query_terms:
            start=max(0,match.start()-100)
            break
    excerpt=text[start:start+limit]
    return ('…' if start else '')+excerpt+('…' if start+limit<len(text) else '')


def _eligible_question(row):
    body=row['body']
    return (len(body)<=900 and re.search(r'\?|подскаж|кто\s+знает',body,re.I)
            and category_message_is_safe(body,question=True))


def _collect_linked_answers(pairs, parents, replies):
    for reply in replies:
        key=(reply['source_id'],reply['message_id'])
        parent=parents.get((reply['source_id'],reply['reply_to']))
        if (parent and key not in pairs and reply['message_id']!=parent['message_id']
                and reply['sent_at']>=parent['sent_at'] and len(reply['body'])<=1500
                and category_message_is_safe(reply['body'],linked=True)):
            pairs[key]={**dict(reply),'parent':parent}


def _roster_neighbors(db, rows):
    """A Telegram table can be split across messages. Inspect local metadata before projection."""
    from academic_conversation import standalone_retake_notice
    blocked = set()
    inspected = {}
    def is_roster(item):
        key = item['source_id'], item['message_id']
        if key not in inspected:
            inspected[key] = roster_fragment(item['head'])
        return inspected[key]

    for row in rows:
        if standalone_retake_notice(row['body']):
            continue
        sid, mid = row['source_id'], row['message_id']
        if (sid, mid) in blocked:
            continue
        neighbors = db.execute('''SELECT source_id,message_id,substr(body,1,1500) AS head,sent_at
            FROM collection_raw WHERE source_id=? AND message_id<? AND deleted=0 AND service=0
            ORDER BY message_id DESC LIMIT 4''', (sid, mid))
        if any(item['sent_at'][:10] == row['sent_at'][:10] and is_roster(item) for item in neighbors):
            blocked.add((sid, mid))
        elif 'reply_to' in row.keys() and row['reply_to']:
            parent = db.execute('''SELECT source_id,message_id,substr(body,1,1500) AS head FROM collection_raw
                WHERE source_id=? AND message_id=? AND deleted=0''', (sid, row['reply_to'])).fetchone()
            if parent and is_roster(parent):
                blocked.add((sid, mid))
    return blocked


def search_owner_messages(store, query, source_ids, *, max_chars=3000, category_only=False):
    """Search all indexed rows, within fixed SQL/CPU/output bounds.

    Only explicitly selected, currently enabled groups/channels qualify. The
    returned fingerprint covers source permissions and selected evidence, so
    edits/deletes/new more relevant evidence revoke an in-flight owner answer.
    """
    _require(isinstance(query,str) and 0<len(query)<=3500, 'owner_academic_query_invalid')
    _require(type(max_chars) is int and 0<=max_chars<=3000, 'owner_academic_limit_invalid')
    _require(isinstance(source_ids,tuple) and 1<=len(source_ids)<=30
             and all(type(s) is int and -(2**63)<s<0 for s in source_ids), 'owner_academic_scope_invalid')
    words=raw_terms(query)
    named=tuple(category_entity_key(w) for w in category_named_terms(query)) if category_only else ()
    subjects=raw_subject_terms(query) if category_only else set()
    if not words or len(words)>24 or max_chars<200:
        return '',()
    expanded=raw_search_expansion(words) if category_only else set(words)
    for concept,aliases in ALIASES.items():
        if any(stem(a) in words for a in aliases):
            expanded.update(stem(a) for a in aliases if re.fullmatch(r'[а-яёa-z]{2,40}',a))
            expanded.add(stem(concept))
    expression=' OR '.join('"'+w+'"*' for w in sorted(expanded)[:80])
    name_expression=' AND '.join('"'+w+'"*' for w in sorted({stem(term) for term in named}))
    marks=','.join('?' for _ in source_ids)
    deadline=time.monotonic()+.3
    paired={}
    roster_neighbors=set()
    with store._db() as db:
        db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
        try:
            sources=db.execute('SELECT source_id,title,revision FROM collection_sources WHERE enabled=1 AND source_id IN ('+marks+') ORDER BY source_id',source_ids).fetchall()
            allowed={r['source_id']:dict(r) for r in sources}
            course=re.search(r'\b([1-8])\s*(?:[-–]?\s*(?:й|го|му|м|ый|ой))?\s*курс',query,re.I)
            if course:
                allowed={sid:s for sid,s in allowed.items() if re.search(r'\b'+course[1]+r'\s*курс',s['title'],re.I)}
            if re.search('старостат',query,re.I):
                allowed={sid:s for sid,s in allowed.items() if re.search('старостат',s['title'],re.I)}
            if not allowed:
                return '',()
            filtered=tuple(sorted(allowed))
            marks=','.join('?' for _ in filtered)
            search_sql='''SELECT r.source_id,r.message_id,r.sent_at,r.edit_at,r.body,r.body_hash,r.revision,r.origin_link,r.reply_to
                FROM collection_owner_fts f JOIN collection_raw r ON r.rowid=f.rowid
                JOIN collection_sources s ON s.source_id=r.source_id
                WHERE collection_owner_fts MATCH ? AND s.enabled=1 AND r.deleted=0 AND r.service=0
                AND r.source_id IN ('''+marks+''')
                ORDER BY bm25(collection_owner_fts),r.sent_at DESC,r.message_id DESC LIMIT ?'''
            rows=db.execute(search_sql,(expression,*filtered,80)).fetchall()
            if name_expression and len(rows)==80:
                # General exam notices can fill the candidate window before
                # the one named teacher appears. Preserve the original parents
                # too: a matching name can occur only in their linked answer.
                seen={(r['source_id'],r['message_id']) for r in rows}
                extra=db.execute(search_sql,(name_expression+' AND ('+expression+')',*filtered,20))
                rows.extend(r for r in extra if (r['source_id'],r['message_id']) not in seen)
            if category_only:
                parents={(r['source_id'],r['message_id']):dict(r) for r in rows if _eligible_question(r)}
                # A teacher is frequently first named in a reply. Follow only
                # its real reply_to link in the same granted source. Both
                # records must still meet the ordinary category privacy tests.
                upstream=sorted({(r['source_id'],r['reply_to']) for r in rows if named and r['reply_to']
                    and any(category_entity_key(t) in named for t in re.findall(r'[а-яёa-z]{2,40}',r['body'].casefold()))})
                if upstream:
                    placeholders=','.join('(?,?)' for _ in upstream)
                    found=db.execute('''SELECT source_id,message_id,sent_at,edit_at,body,body_hash,revision
                        FROM collection_raw WHERE (source_id,message_id) IN (VALUES '''+placeholders+''')
                        AND deleted=0 AND service=0''',tuple(value for pair in upstream for value in pair))
                    referenced={(r['source_id'],r['message_id']):dict(r) for r in found if _eligible_question(r)}
                    _collect_linked_answers(paired,referenced,rows)
                if parents:
                    keys=tuple(sorted(parents))
                    replies=db.execute('''WITH parents(source_id,message_id) AS (VALUES '''+
                        ','.join('(?,?)' for _ in keys)+''')
                        SELECT r.source_id,r.message_id,r.sent_at,r.edit_at,r.body,
                        r.body_hash,r.revision,r.origin_link,r.reply_to
                        FROM collection_raw r JOIN collection_sources s ON s.source_id=r.source_id
                        JOIN parents p ON p.source_id=r.source_id AND p.message_id=r.reply_to
                        WHERE s.enabled=1 AND r.deleted=0 AND r.service=0 AND r.reply_to IS NOT NULL
                        ORDER BY r.sent_at DESC,r.message_id DESC LIMIT 80''',
                        tuple(value for key in keys for value in key)).fetchall()
                    _collect_linked_answers(paired,parents,replies)
                linked_parents = (row['parent'] for row in paired.values())
                roster_neighbors = _roster_neighbors(db, (*rows, *paired.values(), *linked_parents))
        finally:
            db.set_progress_handler(None,0)
    ranked=[]
    for row in (*rows,*paired.values()):
        if time.monotonic()>deadline:
            raise AcademicError('owner_academic_search_limit')
        if category_only:
            parent=row.get('parent') if isinstance(row,dict) else None
            if ((row['source_id'], row['message_id']) in roster_neighbors
                    or parent and (parent['source_id'], parent['message_id']) in roster_neighbors):
                continue
            if not parent and (row['source_id'],row['message_id']) in paired:
                continue
            body=(parent['body']+'\n'+row['body']) if parent else row['body']
            if not parent and not category_message_is_safe(body):
                continue
            if (re.search(r'\bрасписани',query,re.I) and not re.search(
                    r'\b(?:расписани|график|календарн|аудитори|кабинет|корпус|понедельник|'
                    r'вторник|сред[ау]|четверг|пятниц|суббот|воскресень)|\b\d{1,2}[:.]\d{2}\b',body,re.I)):
                continue
            tokens=set(re.findall(r'[а-яёa-z]{2,40}',body.casefold()))
            # Only finite case normalization, never fuzzy identities. Gendered
            # surnames stay distinct; the requested subject must also match.
            if not set(named)<={category_entity_key(token) for token in tokens} or not subjects<=raw_concepts(terms(body)):
                continue
        else:
            body=row['body']
        # Rank a bounded window around a match, never all 32000 characters.
        score=raw_lexical_score(query,_snippet(body,expanded,1400))
        if score>=.55:
            ranked.append((score,dict(row)))
    ranked.sort(key=lambda pair:(pair[0],pair[1]['sent_at'],pair[1]['message_id']),reverse=True)
    if named:
        signatures=set()
        for _,row in ranked:
            text=(row['parent']['body']+'\n'+row['body']) if row.get('parent') else row['body']
            for match in re.finditer(r'\b[А-ЯЁ][а-яё]{2,}(?:\s+[А-ЯЁ][а-яё]{2,}){0,2}\b',text):
                names={category_entity_key(w) for w in category_named_terms(match[0])}
                if set(named)<=names:
                    signatures.add(tuple(sorted(names)))
        if len(signatures)>1:
            return '',()  # Same surname with different names needs clarification.
    pieces=[]; identities=[]; publication_dates=set(); used=0
    for _,row in ranked[:5]:
        source=allowed[row['source_id']]
        header=f"[{source['title']} · {row['sent_at']} · сообщение {row['message_id']}]"
        if row['edit_at'] and row['edit_at']!=row['sent_at']:
            header+='\nИзменено: '+row['edit_at']
        if row['origin_link']:
            header+='\n'+row['origin_link']
        available=max_chars-used-len(header)-5
        parent=row.get('parent')
        if parent:
            excerpt=(f"Вопрос · {parent['sent_at']} · сообщение {parent['message_id']}: {parent['body']}\n"
                f"Прямой ответ: {row['body']}\n"
                'Датированный обмен сообщениями; не проверка действующего правила.')
            # Keep the whole question/answer pair, including its conditions.
            # No bare yes/no detached from its source question can enter context.
            if len(excerpt)>available:
                continue
            part=header+'\n'+excerpt
        else:
            budget=min(700,available)
            if budget<50:
                break
            part=header+'\n'+_snippet(row['body'],expanded,budget)
        pieces.append(part); used+=len(part)+2
        publication_dates.add(row['sent_at'][:10])
        if parent:
            publication_dates.add(parent['sent_at'][:10])
            identities.append((parent['source_id'],parent['message_id'],parent['body_hash'],parent['revision'],parent['edit_at']))
        identities.append((row['source_id'],row['message_id'],row['body_hash'],row['revision'],row['edit_at']))
    version=MessageSearchVersion(tuple((s['source_id'],s['revision']) for s in sources),tuple(identities),
        tuple(allowed[sid]['title'] for sid in filtered),tuple(sorted(publication_dates)))
    return '\n\n'.join(pieces),version


def build_owner_academic_context(request, *, owner_id, store, source_ids, max_chars=3000, scope_current=lambda:True):
    _require(owner_request_allowed(request,owner_id), 'owner_academic_denied')
    _require(store.owner_id==owner_id and scope_current() is True, 'owner_academic_denied')
    rendered,version=search_owner_messages(store,request.text,source_ids,max_chars=max_chars)
    def current():
        try:
            if not owner_request_allowed(request,owner_id) or scope_current() is not True:
                return False
            fresh,fresh_version=search_owner_messages(store,request.text,source_ids,max_chars=max_chars)
            return fresh==rendered and fresh_version==version and scope_current() is True
        except Exception:
            return False
    return OwnerAcademicContext(rendered,current)


def configured_owner_academic(request, *, configured_owner, max_chars=3000):
    owner=configured_owner()
    _require(owner_request_allowed(request,owner), 'owner_academic_denied')
    scope=os.getenv('SECRETARY_OWNER_ACADEMIC_SOURCE_IDS','')
    ids=selected_sources(scope)
    path=os.getenv('ACADEMIC_COLLECTION_PATH','')
    if not ids and not path:
        return OwnerAcademicContext('',lambda:configured_owner()==owner)
    def guard():
        return (configured_owner()==owner and os.getenv('SECRETARY_OWNER_ACADEMIC_SOURCE_IDS','')==scope
                and os.getenv('ACADEMIC_COLLECTION_PATH','')==path)
    from academic_integration import configured_store
    store=configured_store(owner,guard)
    _require(store is not None, 'owner_academic_unavailable')
    stored=store.owner_sources()
    ids=stored if stored is not None else ids
    if not ids:
        return OwnerAcademicContext('',lambda:guard() and store.owner_sources()==stored)
    return build_owner_academic_context(request,owner_id=owner,store=store,source_ids=ids,
                                       max_chars=max_chars,scope_current=lambda:guard() and store.owner_sources()==stored)
