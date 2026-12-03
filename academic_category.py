"""Explicit category-scoped raw academic evidence; no implicit category grants."""
from dataclasses import dataclass
import re
from academic_collection import canonical
from academic_knowledge import _require, category_query_is_safe
from academic_retrieval import resolve_academic_query, academic_smalltalk, search_scope_question
from owner_academic import MessageSearchVersion, search_owner_messages


_STUDENT_TOPIC = re.compile(r'\b(?:экзамен\w*|пересда\w*|коллоквиум\w*|зач[её]т\w*|'
                            r'допуск\w*|старостат\w*|аттестац\w*|преподавател\w*|'
                            r'кафедр\w*|отработк\w*)', re.I)
_TEACHER_EXPERIENCE = re.compile(r'\b(?:что\s+(?:говорят|пишут|рассказывали)|'
                                 r'кто\s+(?:сдавал|учился)|как\s+(?:принимает|спрашивает))\b', re.I)


def _single_academic_match(store, text, ids, max_chars):
    # An explicit source request keeps its existing meaning. For institutional
    # questions, prefer relevant class-representative messages within this
    # recipient's approved sources. Other topics keep the ordinary ranking.
    explicit = re.search(r'старостат|\b[1-8]\s*(?:-?й\s+)?курс', text, re.I)
    if not explicit and (_STUDENT_TOPIC.search(text) or _TEACHER_EXPERIENCE.search(text)):
        reps = tuple(s['source_id'] for s in store.sources()
                     if s['enabled'] and s['source_id'] in ids and 'старостат' in s['title'].casefold())
        if reps and set(reps) != set(ids):
            excerpt, version = search_owner_messages(store,text,reps,max_chars=max_chars,category_only=True)
            if excerpt:
                return excerpt, version
    return search_owner_messages(store,text,ids,max_chars=max_chars,category_only=True)


_NEXT_QUESTION = re.compile(
    r'(?:\s+(?:и|а)\s+|[?;]\s*(?:(?:и|а)\s+)?|,\s*(?:и|а)\s+)'
    r'(?=(?:когда|где|куда|сколько|как(?:ая|ие|ой)?|кто|что)\b)', re.I)


def _academic_matches(store, text, ids, max_chars):
    parts = [part.strip() for part in _NEXT_QUESTION.split(text)]
    if (not 2 <= len(parts) <= 3 or max_chars < len(parts) * 350
            or not all(len(part) <= 180 and resolve_academic_query(part).text for part in parts)):
        return _single_academic_match(store, text, ids, max_chars)
    # Keep each question's subject/name constraints intact. Re-evaluation of
    # the entire result also notices when an initially missing answer appears.
    pieces, versions = [], []
    found = False
    for part in parts:
        heading = 'По вопросу «' + part.rstrip('?!.') + '»:\n'
        excerpt, version = _single_academic_match(store, part, ids, max_chars // len(parts) - len(heading) - 2)
        found |= bool(excerpt)
        pieces.append(heading + (excerpt or 'В разрешённых учебных чатах подходящее сообщение не найдено.'))
        if version:
            versions.append(version)
    combined = MessageSearchVersion(tuple(v.sources for v in versions), tuple(v.messages for v in versions),
        tuple(sorted({name for v in versions for name in v.source_titles})),
        tuple(sorted({day for v in versions for day in v.publication_dates})))
    return '\n\n'.join(pieces) if found else '', combined


def category_scope(store, key, directory):
    store._key(key)
    grants=store.category_access()
    if not grants:
        return (),canonical({'grants':[]})
    revision,memberships=directory.academic_membership(key.owner_id,key.chat_id,tuple(grants))
    selected=sorted({s for category in memberships for s in grants[category]})
    enabled={s['source_id']:s['revision'] for s in store.sources() if s['enabled']}
    selected=tuple(s for s in selected if s in enabled)
    token=canonical({'directory_revision':revision,'categories':memberships,
                     'sources':[(s,enabled[s]) for s in selected],
                     'grants':[(c,grants[c]) for c in memberships]})
    return selected,token


@dataclass(frozen=True)
class CategoryContext:
    rendered: str
    current: object
    status: str = 'not_requested'
    access: bool = False
    publication_dates: tuple = ()
    source_scope_answer: str = ''


def category_context_details(store, key, query, *, directory, owner_guard, max_chars=3000,history=()):
    _require(owner_guard() is True,'academic_owner_denied')
    ids,version=category_scope(store,key,directory)
    request=resolve_academic_query(query,history)
    resolved=request.text
    if ids and resolved:
        rendered,evidence_version=_academic_matches(store,resolved,ids,max_chars)
    else:
        rendered,evidence_version='',()
    def current():
        try:
            if owner_guard() is not True or category_scope(store,key,directory)!=(ids,version):
                return False
            if store.pending_memory(key) is not None:
                return False
            if ids and resolved:
                fresh,fresh_version=_academic_matches(store,resolved,ids,max_chars)
                if fresh!=rendered or fresh_version!=evidence_version:
                    return False
            return owner_guard() is True
        except Exception:
            return False
    status=('not_requested' if not query or not ids or academic_smalltalk(query) else 'evidence' if rendered else
            'no_match' if resolved else 'access_only' if request.requested else 'unsupported')
    answer=''
    if ids and search_scope_question(query):
        names=getattr(evidence_version,'source_titles',())
        if names and all(category_query_is_safe(title) for title in names):
            answer='Сейчас проверил по твоему вопросу: '+', '.join('«'+title+'»' for title in names)
            if not rendered:
                answer+='. Подходящего сообщения там не нашлось'
        else:
            answer='По какой теме проверить учебные чаты?'
    return CategoryContext(rendered,current,status,bool(ids),
        getattr(evidence_version,'publication_dates',()),answer)


def category_context(store,key,query,*,directory,owner_guard,max_chars=3000):
    """Compatibility wrapper for callers that only consume evidence+guard."""
    result=category_context_details(store,key,query,directory=directory,owner_guard=owner_guard,max_chars=max_chars)
    return result.rendered,result.current
