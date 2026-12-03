"""Deterministic local retrieval. No embeddings, raw chat text or paid calls."""
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from dataclasses import dataclass
import json
import re
import time

from academic_collection import MSK, KINDS, canonical
from reply_style import short_social_intent
from academic_knowledge import (_require, query_kind, query_is_safe, category_query_is_safe,
                                category_named_terms, _OFFICIAL)

ALIASES = {
    'экзамен': ('экз', 'экзамен', 'экзаменационный'),
    'зачет': ('зачет', 'зачёт', 'зач', 'зачетный'),
    'пересдача': ('пересдача', 'пересдать', 'долг', 'долги', 'задолженность'),
    'занятие': ('занятие', 'пара', 'урок'),
    'лекция': ('лекция', 'лекционная'),
    'семинар': ('семинар', 'сем', 'семинарский'),
    'консультация': ('консультация', 'конса', 'консультирование'),
    'дедлайн': ('дедлайн', 'срок', 'сдать', 'подача', 'последний'),
    'собрание': ('собрание', 'сбор', 'встреча'),
    'практика': ('практика', 'практикум', 'практическое'),
    'фармакология': ('фармакология', 'фарма', 'фармаке'),
    'анатомия': ('анатомия', 'анатомка', 'анатомичка'),
    'физиология': ('физиология', 'физио', 'физа'),
    'биохимия': ('биохимия', 'биохим', 'бх'),
    'гистология': ('гистология', 'гиста', 'гист'),
    'микробиология': ('микробиология', 'микроба', 'микра'),
    'патология': ('патология', 'пата', 'патанатомия'),
    'философия': ('философия', 'философский'),
    'вакцинация': ('вакцинация', 'вакцинации', 'прививка', 'прививки'),
    'отработка': ('отработка','отработать'),
    'преподаватель': ('преподаватель','препод','доцент','профессор'),
}
STOP = frozenset(('когда','какой','какая','какие','где','будет','будут','время','во','сколько','по','на','в',
    'у','нас','нам','для','от','до','и','ли','а','но','об','о','что','это','так','как','мне','узнать','пожалуйста',
    'скажите','подскажите','можно','сегодня','завтра','послезавтра','числа','аудитория','аудитории','расписание',
    'группа','группы','группе','курс','курса','курсе','кабинет','зал','проводится','состоится','проходит','начнется',
    'начинается','сообщите','подскажи','скажи','хочу','знаешь','знать','идти','приходить','какое','номер'))
DENIED = re.compile(r'телефон|контакт|личн\w*\s+(?:данн|переписк)|парол|токен|секрет|диагноз|болеет|болезн|'
                    r'оценк|кто\s+(?:сдал|не\s+сдал)|список\s+студент|чуж|прожива|состоян\w*\s+здоров|беременн',re.I)
MONTHS=('январ','феврал','март','апрел','ма','июн','июл','август','сентябр','октябр','ноябр','декабр')


def stem(word):
    word = word.casefold().replace('ё','е')
    if len(word) <= 3:
        return word
    value=re.sub(r'(уемся|уются|уете|уем|уют|иями|ями|ами|ение|ения|ией|ии|ия|ию|ие|ого|ому|ему|ыми|ими|ых|ые|ый|ий|ой|ая|ую|ое|ее|ом|ам|ах|ов|ей|а|я|ы|и|у|ю|е|ь)$','',word)
    # Productive adjectival derivations, not a subject-specific synonym table.
    return re.sub(r'(ическ|ичн|ационн|ционн|енн|онн|ск)$','',value)


def terms(text):
    return {stem(w) for w in re.findall(r'[а-яёa-z]{2,40}',text.casefold()) if w not in STOP}


def similarity(left, right):
    if left == right:
        return 1.0
    if min(len(left),len(right)) < 4:
        return 0.0
    # A compound with another prefix is not a typo: anatomy/pathoanatomy,
    # chemistry/biochemistry and physiology/pathophysiology are distinct.
    if left[:3]!=right[:3]:
        return 0.0
    return SequenceMatcher(None,left,right,autojunk=False).ratio()


def concept_matches(words, value):
    scores=[]
    for variant in ALIASES.get(value,(value,)):
        parts=terms(variant)
        if parts:
            scores.append(min(max((similarity(w,part) for w in words),default=0.0) for part in parts))
    return max(scores,default=0.0)


def lexical_score(query, text):
    """Bounded alias/typo reranker, also usable by the reviewed historical index."""
    q, tokens = terms(query), terms(text)
    for concept, aliases in ALIASES.items():
        if any(stem(a) in q for a in aliases):
            q.add(stem(concept))
        if any(stem(a) in tokens for a in aliases):
            tokens.add(stem(concept))
    return sum(max((similarity(w,t) for t in tokens),default=0) for w in q)/max(1,len(q))


# Raw category search accepts conversational questions. Their greetings,
# pronouns and search instructions are not evidence keywords. Keep this
# normalization separate from the reviewed structured/historical ranker.
_RAW_NOISE=('бро','брат','ау','мы','вы','ты','меня','тебя','тебе','ему','нему','него','этот','этому','там','про',
    'да','нет','не','есть','можем','можешь','могу','могли','могут','нужно','нужна','нужны','надо',
    'пропустить','посещать','ходить',
    'найди','найти','найдешь','поищи','посмотри','проверь','уточни','поиcк','поиск',
    'информация','информацию','описано','описывалось','описали','обсуждали','говорили',
    'готовить','если','ещё','еще','сдавать','закрыть','дела','куда','откуда','зачем','чем','чего','кому','кого',
    'привет','здравствуйте','он','она','вообще','говорят','пишут','рассказывают',
    'или','ребят','ребята','друзья',
    'описание','сообщение','сообщения','написано','писали','доступ','доступа','видишь',
    'читаешь','читать','объясни','расскажи','подробнее','вопрос','ответ','касательно',
    'старостат','старостате','старостату','почему','чтобы','значит','получается','день')
_RAW_NOISE_TERMS=frozenset(stem(w) for w in _RAW_NOISE)
_RAW_GENERIC=frozenset(stem(w) for w in ('занятие','занятия','пара','пары','учеба','учебный','материалы'))
_FOLLOWUP=re.compile(r'найд|найти|поищ|поиск|посмотр|проверь|уточн|опис|напис|обсужд|говорил|'
                     r'доступ|видишь|читаешь|\b(?:это|этому|нему|там|ау|почему|значит|получается)\b',re.I)
_ACCESS=re.compile(r'доступ|видишь|читаешь|подключ[её]н',re.I)
_SEARCH_SCOPE_QUESTION = re.compile(
    r'(?:а\s+)?(?:в\s+каких\s+(?:именно\s+)?(?:учебных\s+)?(?:чатах|группах|источниках)\s+'
    r'(?:(?:ты|вы)\s+)?(?:это\s+)?(?:искал[аи]?|смотрел[аи]?|проверял[аи]?)'
    r'|какие\s+(?:именно\s+)?(?:чаты|группы|источники)\s+(?:(?:ты|вы)\s+)?'
    r'(?:проверил[аи]?|посмотрел[аи]?))[?!. ]*', re.I)


def search_scope_question(text):
    return isinstance(text,str) and bool(_SEARCH_SCOPE_QUESTION.fullmatch(text.strip()))
_CLASSES=re.compile(r'\bпар[аыуе]\b|занят|лекци|семинар',re.I)
_ATTENDANCE=re.compile(r'освобожд|освобод|посещ|пропуск|пропуст|не\s+(?:идти|ходить|приходить)',re.I)
_EXEMPTION=re.compile(r'освобожд|освобод|пропуск|пропуст',re.I)
_DAY_SCOPE=re.compile(r'в\s+(?:этот\s+)?день|день\s+(?:проведен|вакцин|привив)',re.I)
_MEDICAL_EXEMPTION=re.compile(r'медотвод|освобожд\w*\s+от\s+(?:вакцин|привив)',re.I)
_IMPLICIT_PERSON=re.compile(r'\b(?:(?:этот|этого|этому|наш|нашего|нашему)\s+преподавател\w*|он|она|его|него|не[её])\b',re.I)
_PERSON_NOISE=frozenset(stem(w) for w in ('преподаватель','принимает','требования','наш','этот','него','она','он','его','нее'))


def attendance_question(text):
    return bool(_CLASSES.search(text) and _ATTENDANCE.search(text))


def raw_terms(text):
    words=terms(text)-_RAW_NOISE_TERMS
    specific=words-_RAW_GENERIC
    return specific or words


_RAW_COMPOUNDS={'докмед':frozenset((stem('доказательная'),stem('медицина'))),
                stem('топанатомия'):frozenset((stem('топографическая'),stem('анатомия')))}
_RAW_SUBJECTS=frozenset(stem(w) for w in ('докмед','фармакология','анатомия','физиология',
    'биохимия','гистология','микробиология','патология','патофизиология','философия','гигиена','латынь','топанатомия'))


def raw_concepts(words):
    result=set(words)
    for concept,aliases in ALIASES.items():
        variants={stem(a) for a in aliases}
        if result & variants:
            result.difference_update(variants);result.add(stem(concept))
    for concept,phrase in _RAW_COMPOUNDS.items():
        if phrase<=result:
            result.difference_update(phrase);result.add(concept)
    return result


def raw_subject_terms(query):
    words=terms(query)
    result={stem(value) for value in re.findall(r'\bпо\s+([а-яё]{3,40})',query,re.I)
            if value.casefold() not in {'поводу','этому','нему','всем'}}
    for concept,phrase in _RAW_COMPOUNDS.items():
        if phrase<=words and result & phrase:
            result.difference_update(phrase);result.add(concept)
    # Recognized subject aliases constrain relevance even without "по". This
    # is not a lookup trigger and never maps a subject or name to a permission.
    return raw_concepts(result) | (raw_concepts(words) & _RAW_SUBJECTS)


def raw_search_expansion(words):
    result=set(words)
    for concept,phrase in _RAW_COMPOUNDS.items():
        if concept in words:
            result.update(phrase)
        elif phrase<=words:
            result.add(concept)
    return result


def raw_lexical_score(query,text):
    words,tokens=raw_concepts(raw_terms(query)),raw_concepts(terms(text))
    score=sum(max((similarity(w,t) for t in tokens),default=0) for w in words)/max(1,len(words))
    # An attendance question should prefer a topic-matching statement about
    # classes, whether it permits or forbids absence. Vaccination status alone
    # is not an exemption, and unrelated class notices never gain admission.
    if score>=.55 and attendance_question(query) and not _MEDICAL_EXEMPTION.search(text):
        # Follow-up announcements often omit the already-established noun
        # "занятия". A dated exemption/absence statement is still relevant;
        # absence of vaccination or an appointment alone is not that statement.
        attendance=attendance_question(text) or bool(_EXEMPTION.search(text) and _DAY_SCOPE.search(text))
        if attendance:
            score+=.75
            if _DAY_SCOPE.search(query) and _DAY_SCOPE.search(text):score+=.3
    return score


@dataclass(frozen=True)
class AcademicQuery:
    text: str = ''
    requested: bool = False
    access_question: bool = False


def academic_smalltalk(text):
    """Whole-message social bypass; never strip a greeting from a real question."""
    return short_social_intent(text) is not None


def _source_selector(text):
    if re.search('старостат',text,re.I):return 'старостат'
    course=re.search(r'\b([1-8])\s*(?:[-–]?\s*(?:й|го|му|м|ый|ой))?\s*курс',text,re.I)
    return course[1]+' курс' if course else ''


def resolve_academic_query(text,history=()):
    """Bounded same-dialogue human questions only; assistant claims are ignored.

    Caller supplies history after all privacy/memory fences. A new substantive
    topic never borrows the old one. Source-only/access follow-ups can recover
    one recent human topic; summaries, owner replies and other chats are absent.
    """
    if academic_smalltalk(text) or not category_query_is_safe(text):
        return AcademicQuery()
    # Reuse the bounded whole-question recognizer, never discard arbitrary
    # words or a second action. The original transcript stays in dialogue
    # history/provenance; only this local search query becomes canonical.
    from official_documents import canonical_debt_attempt_question
    canonical=canonical_debt_attempt_question(text)
    if canonical is not None:
        text=canonical
    if _OFFICIAL.search(text):
        return AcademicQuery()
    scope_question=search_scope_question(text)
    access=bool(_ACCESS.search(text)) or scope_question
    implicit=bool(_IMPLICIT_PERSON.search(text) and not category_named_terms(text)
                  and not (raw_terms(text)-_PERSON_NOISE))
    if raw_terms(text) and not implicit and not scope_question:
        return AcademicQuery(text,True,access)
    if _FOLLOWUP.search(text) or implicit or scope_question:
        entries=history[-20:] if isinstance(history,(list,tuple)) else ()
        remaining=4000
        source=_source_selector(text)
        for entry in reversed(entries):
            if not isinstance(entry,(tuple,list)) or len(entry)!=3:
                continue
            if scope_question and entry[0] not in ('human','assistant'):
                break
            if entry[0]!='human':
                continue
            prior=entry[1]
            if not isinstance(prior,str) or prior.strip()==text.strip() or search_scope_question(prior):
                continue
            remaining-=len(prior)
            if remaining<0:break
            if len(prior)>1800 or prior.startswith('[') or not category_query_is_safe(prior):
                break
            if _OFFICIAL.search(prior):
                break
            if not source:source=_source_selector(prior)
            if not raw_terms(prior):continue
            # A fresh substantive topic wins, even outside the old keyword list.
            # Do not skip it and borrow an older academic question.
            if implicit and not category_named_terms(prior) and not re.search(r'\bпо\s+\w+',prior,re.I):
                break
            # The latest explicit source selector wins over the prior selector.
            if source:
                prior=re.sub(r'старостат\w*|\b[1-8]\s*(?:[-–]?\s*(?:й|го|му|м|ый|ой))?\s*курс\w*','',prior,flags=re.I)
            return AcademicQuery(prior+('\n'+text if implicit else '')+('\n'+source if source else ''),True,access)
    return AcademicQuery('',bool(raw_terms(text)) or access or bool(_FOLLOWUP.search(text)),access)


def _query_date(query, now):
    if 'послезавтра' in query:
        return (now.date()+timedelta(days=2)).isoformat()
    if 'завтра' in query:
        return (now.date()+timedelta(days=1)).isoformat()
    if 'сегодня' in query:
        return now.date().isoformat()
    match = re.search(r'(?<!\d)(\d{1,2})[./](\d{1,2})(?:[./](\d{4}))?(?!\d)',query)
    if match:
        # Dotted clocks are commonplace in Russian chats. A dotted pair after
        # "в/к" or with minutes >12 is a clock when valid, not a broken month.
        prefix=query[:match.start()]
        if '.' in match[0] and not match[3] and 0<=int(match[1])<=23 and 0<=int(match[2])<=59 and (
                re.search(r'\b(?:в|к)\s*$',prefix) or int(match[2])>12):
            return None
        try:
            return datetime(int(match[3] or now.year),int(match[2]),int(match[1])).date().isoformat()
        except ValueError:
            return 'invalid'
    for month,root in enumerate(MONTHS,1):
        match=re.search(r'(?<!\d)(\d{1,2})\s+'+root+r'(?:ь|я|е|й|ю|а)?(?:\s+(\d{4}))?\b',query)
        if match:
            try:return datetime(int(match[2] or now.year),month,int(match[1])).date().isoformat()
            except ValueError:return 'invalid'
    return None


def retrieve_organisational(store, query, *, source_ids, allowed_groups=(), allowed_courses=(),
                            limit=5, max_chars=3000, now=None, owner_guard=lambda:False):
    """The caller must select permitted sources and audience scope, not the model.

    Result states distinguish evidence from cancellation/conflict/no answer. No
    fallback to a different group, expired event, or private raw message.
    """
    _require(owner_guard() is True,'academic_owner_denied')
    _require(isinstance(query,str) and 0 < len(query) <= 2000)
    _require(type(limit) is int and 1 <= limit <= 5 and type(max_chars) is int and 1 <= max_chars <= 3000)
    _require(isinstance(allowed_groups,(tuple,list)) and all(re.fullmatch(r'[0-9]{1,4}(?:-[0-9]{1,4})?',g) for g in allowed_groups))
    _require(isinstance(allowed_courses,(tuple,list)) and all(str(c) in tuple(str(i) for i in range(1,9)) for c in allowed_courses))
    now = now or datetime.now(MSK)
    _require(now.tzinfo is not None,'academic_date_invalid')
    now = now.astimezone(MSK)
    base = {'status':'no_answer','results':(), 'rendered':'', 'cache_used':False}
    if DENIED.search(query):
        return {**base,'status':'denied'}
    if query_kind(query)=='official':
        return {**base,'status':'official_source_required'}
    requested_groups=set(re.findall(r'(?<!\d)\d{2,4}-\d{1,4}(?!\d)',query))
    course_match=re.search(r'\b([1-8])\s*(?:[-–]?\s*(?:й|го|му|м|ый|ой))?\s*курс',query,re.I)
    if requested_groups and (not allowed_groups or not requested_groups <= set(allowed_groups)):
        return {**base,'status':'scope_denied'}
    if course_match and allowed_courses and course_match[1] not in {str(c) for c in allowed_courses}:
        return {**base,'status':'scope_denied'}
    if not allowed_groups and not allowed_courses:
        return {**base,'status':'scope_required'}
    day=_query_date(query.casefold(),now)
    if day=='invalid':
        return {**base,'status':'clarify_date'}
    qterms=terms(query)
    if len(qterms)>24:
        return {**base,'status':'clarify_question'}
    epoch, rows=store.facts(source_ids)
    deadline=time.monotonic()+.3
    decoded=[(row,json.loads(row['fact_json'])) for row in rows]
    known_subjects={fact['subject'] for _,fact in decoded}
    subject_scores={}
    for subject in known_subjects:
        if time.monotonic()>deadline:
            return {**base,'status':'search_limit'}
        subject_scores[subject]=concept_matches(qterms,subject)
    kind_scores={kind:concept_matches(qterms,kind) for kind in ('экзамен','зачет','пересдача','лекция','семинар','занятие','консультация','дедлайн','собрание','практика')}
    requested_subjects={s for s,score in subject_scores.items() if score>=.85}
    requested_kinds={kind for kind,score in kind_scores.items() if score>=.85}
    # Unknown subjects must not be replaced by a popular event with another
    # subject. Subject-less questions may still ask the general event schedule.
    if not requested_subjects and re.search(r'\bпо\s+[а-яё]',query,re.I):
        return base
    if not requested_subjects and not requested_kinds:
        return base
    explicit_subjects={subject for subject in requested_subjects
                       if subject_scores[subject]>=.99}
    if explicit_subjects:
        requested_subjects=explicit_subjects
    candidates={}
    for row,fact in decoded:
        if time.monotonic()>deadline:
            return {**base,'status':'search_limit'}
        if allowed_groups and fact['group'] not in allowed_groups:
            continue
        if allowed_courses and fact['course'] not in {str(c) for c in allowed_courses}:
            continue
        if requested_groups and fact['group'] not in requested_groups:
            continue
        if course_match and fact['course']!=course_match[1]:
            continue
        if not day and fact['day'] < now.date().isoformat():
            continue
        kind_score=kind_scores[fact['kind']]
        subject_score=subject_scores[fact['subject']]
        # If a different specific subject/type was requested, don't return a
        # vaguely related "exam" for another subject just because it ranks well.
        if requested_subjects and fact['subject'] not in requested_subjects:
            continue
        if requested_kinds and fact['kind'] not in requested_kinds:
            continue
        if max(kind_score,subject_score)<.75:
            continue
        # Rank typed subject/event matches; conversational words, cancellation
        # and transfer questions do not have to be literal words in the fact.
        score=kind_score+2*subject_score
        candidates.setdefault(row['event_key'],[]).append((row,fact,score))
    outputs=[]
    for event_key, entries in candidates.items():
        if day and not any(f['day']==day for _,f,_ in entries):
            continue
        entries.sort(key=lambda i:(i[0]['sent_at'],i[0]['message_id']),reverse=True)
        latest, fact, score=entries[0]
        # A later cancellation wins. Two incompatible surviving announcements
        # need clarification; popularity/FTS rank never resolves the conflict.
        cancelled=[e for e in entries if e[1]['status']=='cancelled']
        cancellation=cancelled[0] if cancelled else None
        if cancellation and cancellation[0]['sent_at'] >= latest['sent_at']:
            latest,fact,score=cancellation
            state='cancelled'
        else:
            after=[e for e in entries if not cancellation or e[0]['sent_at']>cancellation[0]['sent_at']]
            state='conflict' if len({(e[1]['day'],e[1]['hour'],e[1]['room']) for e in after if e[1]['status']=='scheduled'})>1 else fact['status']
        text=(f"{fact['kind'].capitalize()}, {fact['subject']}; группа {fact['group']}, курс {fact['course']}; "
              f"дата {fact['day']}; время {fact['hour']}; аудитория {fact['room']}.")
        if state=='cancelled':
            text='Отменено. '+text
        elif state=='conflict':
            text='Источники противоречат друг другу; дату, время и аудиторию нельзя подтверждать. '+text
        header=f"Организационное объявление, источник {latest['source_id']}, {latest['sent_at'][:10]}, сообщение {latest['message_id']}.\n"
        # Source title is owner-only display data, not a context field.
        outputs.append({'source_id':latest['source_id'],'message_id':latest['message_id'],
                        'date':latest['sent_at'],'source_hash':latest['source_hash'],'epoch':epoch,
                        'status':state,'fact':fact,'text':text,'rendered':header+text,
                        'source_link':latest['origin_link'],'score':score,
                        'evidence_ids':[(i[0]['source_id'],i[0]['message_id']) for i in entries]})
    outputs.sort(key=lambda i:(-i['score'],i['fact']['day'],i['source_id'],i['message_id']))
    result=[]
    used=0
    for item in outputs:
        added=len(item['rendered'])+(2 if result else 0)
        if used+added>max_chars:
            continue
        result.append(item)
        used+=added
        if len(result)>=limit:
            break
    _require(owner_guard() is True,'academic_owner_denied')
    # Invalidate an answer already prepared if a source is disabled/changed or
    # an edit/delete arrives before returning it to the guarded runtime.
    # Collection of unrelated raw messages never invalidates typed evidence.
    # The integration bridge separately binds recipient grants and actual rows.
    def projection(items):
        return tuple((r['source_id'],r['message_id'],r['source_hash'],r['fact_json'],r['sent_at']) for r in items)
    _require(projection(store.facts(source_ids)[1])==projection(rows),'academic_evidence_changed')
    state='conflict' if any(i['status']=='conflict' for i in result) else 'cancelled' if result and all(i['status']=='cancelled' for i in result) else 'evidence' if result else 'no_answer'
    return {**base,'status':state,'results':tuple(result),'rendered':'\n\n'.join(i['rendered'] for i in result),'epoch':epoch}
