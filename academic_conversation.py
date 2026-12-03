"""Small, bounded conversational continuations over the recipient's visible history."""
import re
from dataclasses import dataclass

from academic_retrieval import raw_subject_terms, stem


_MATERIAL = re.compile(r'материал\w*|конспект\w*|пособи\w*|учебник\w*|методич\w*|подборк\w*|билет\w*')
_SUBJECT = re.compile(r'анатом\w*|биохим\w*|физиолог\w*|патофизиолог\w*|фармаколог\w*|'
                      r'гистолог\w*|микробиолог\w*|патолог\w*|философ\w*|гигиен\w*|'
                      r'латын\w*|медицин\w*|докмед\w*|математик\w*|истори\w*|физик\w*|хими\w*')
_QUALIFIER = re.compile(r'нормальн\w*|патологическ\w*|топографическ\w*|доказательн\w*|общая|общей')
_REQUEST_WORD = re.compile(
    r'привет|бро|брат|здравствуй(?:те)?|добрый|доброе|день|утро|вечер|пожалуйста|'
    r'есть|ли|у|вас|тебя|какие|какие-нибудь|какие-то|нибудь|то|где|можно|можешь|можете|'
    r'подскажи(?:те)?|пришли(?:те)?|покажи(?:те)?|найди(?:те)?|нуж(?:ен|на|но|ны)|'
    r'для|к|по|на|в|и|а|из|или|мне|нас|нам|подготов\w*|экзамен\w*|зач[её]т\w*|'
    r'учебн\w*|семестр\w*|эт\w*|данн\w*|предмет\w*|открыт\w*|публичн\w*|'
    r'посмотреть|найти|взять|получить|поделиться|тест\w*|вопрос\w*|лекци\w*')
_FORMAT = re.compile(r'конспект\w*|билет\w*|вопрос\w*|учебник\w*|методич\w*|тест\w*|пособи\w*')


def _parts(text):
    if not isinstance(text, str) or not 0 < len(text) <= 460 or not re.fullmatch(
            r'[а-яёА-ЯЁ\s,.!?()—–-]+', text):
        return None
    words = re.findall(r'[а-яё]+', text.casefold())
    if not words or not all(_REQUEST_WORD.fullmatch(word) or _MATERIAL.fullmatch(word)
                            or _SUBJECT.fullmatch(word) or _QUALIFIER.fullmatch(word) for word in words):
        return None
    has_material = any(_MATERIAL.fullmatch(word) for word in words)
    subjects = [word for word in words if _SUBJECT.fullmatch(word) or _QUALIFIER.fullmatch(word)]
    subject = ' '.join(subjects) if any(_SUBJECT.fullmatch(word) for word in subjects) else ''
    formats = [word for word in words if _FORMAT.fullmatch(word)]
    return has_material, subject, ' '.join(dict.fromkeys(formats))


def material_query(text, history):
    """Return None outside a material request, '' for an unknown subject, else search terms.

    Only a contiguous run of relevant human turns can carry the subject. An
    owner's intervention, a new human topic or an imported archive block ends it.
    The assistant can ask for a detail but cannot invent a subject for retrieval.
    """
    current = _parts(text)
    if current is None:
        return None
    material, subject, form = current
    if not (material or subject or form):
        return None
    for role, prior, _voice in reversed(history[-8:]):
        if material and subject:
            break
        if role == 'assistant':
            continue
        if role != 'human':
            break
        parts = _parts(prior)
        if parts is None or not any(parts):
            break
        past_material, past_subject, past_form = parts
        material = material or past_material
        subject = subject or past_subject
        form = form or past_form
    if not material:
        return None
    if not subject:
        return ''
    return ' '.join(filter(None, (form or 'материалы', subject)))


_HEADER = re.compile(r'^\[([^\[\]\r\n·]{1,70}) · (\d{4}-\d{2}-\d{2})T[^\]\n]+ · сообщение \d+\]$')
_LOCATION = re.compile(
    r'(?:материалы|конспекты|пособия|учебники|методички|билеты|вопросы|подборка)'
    r'(?: для подготовки)?(?: к экзамену)? по (?P<discipline>[а-яё-]+(?: [а-яё-]+){0,2}) '
    r'(?:размещены|размещена|опубликованы|опубликована|находятся|доступны|лежат|выложены) '
    r'(?:на (?:открытой |официальной )?странице кафедры|на (?:официальном )?сайте '
    r'(?:кафедры|университета|библиотеки)|в (?:электронной )?библиотеке|на учебном портале|в ЛКО)[.!]?', re.I)


def _announcement(block):
    lines = block.strip().splitlines()
    if len(lines) == 3 and re.fullmatch(r'https://t\.me/(?:c/\d+|[A-Za-z_0-9]+)/\d+', lines[1]):
        lines.pop(1)  # Source provenance, never a public material link to relay.
    if len(lines) != 2:
        return None, ''
    return _HEADER.fullmatch(lines[0]), lines[1].strip()


_RET_DATE = (r'(?:\d{1,2}[./]\d{1,2}(?:[./]\d{4})?|\d{1,2} (?:января|февраля|марта|апреля|мая|'
             r'июня|июля|августа|сентября|октября|ноября|декабря)(?: \d{4})?)')
_RETAKE_NOTICE = re.compile(
    r'(?:(?:старостат\s+' + _RET_DATE + r'[: ]+)?кафедра (?:' + _SUBJECT.pattern + r') сообщила,? что )?'
    r'(?P<fact>(?:первая |повторная |комиссионная )?пересдача(?: по (?:(?:' + _QUALIFIER.pattern +
    r') )?(?:' + _SUBJECT.pattern + r'))? '
    r'(?:(?:будет|состоится|назначена на|пройд[её]т) )?' + _RET_DATE +
    r'(?: в (?:[01]?\d|2[0-3])[:.][0-5]\d)?(?:,? (?:в аудитории|аудитория|кабинет) \d{1,4}[а-я]?)?'
    r'(?:, затем комиссионная)?)[.!]?', re.I)


def standalone_retake_notice(text):
    return _RETAKE_NOTICE.fullmatch(text.strip())


def retake_announcement(evidence):
    """Quote only dated, whole logistical notices. Never derive an entitlement from a chat."""
    if getattr(evidence, 'access', False) is not True or getattr(evidence, 'status', '') != 'evidence':
        return ''
    notices = []
    for block in evidence.rendered.split('\n\n'):
        source, body = _announcement(block)
        if source is None or source[2] not in evidence.publication_dates:
            continue
        notice = standalone_retake_notice(body)
        if notice:
            notices.append(f'В «{source[1].strip()}» от {source[2]} писали: «{notice["fact"]}».')
    return '\n'.join(dict.fromkeys(notices[:2]))


def material_location(query, evidence):
    """Use only a whole attributed public-location statement, never raw files/URLs or a promise."""
    if not query or not evidence:
        return None
    subjects = raw_subject_terms(query)
    qualifiers = {stem(w) for w in query.split() if _QUALIFIER.fullmatch(w)}
    source, body = _announcement(evidence)
    location = _LOCATION.fullmatch(body)
    if not source or not location or not subjects or not subjects <= raw_subject_terms(body):
        return None
    discipline = location['discipline'].casefold().split()
    if (not all(_SUBJECT.fullmatch(w) or _QUALIFIER.fullmatch(w) for w in discipline)
            or not qualifiers <= {stem(w) for w in discipline}):
        return None
    return f'В сообщении «{source[1].strip()}» от {source[2]} указано: {body[0].lower()}{body[1:]}'


_EVENT = r'(?:лекци[яию]|семинар\w*|заняти[еяю]|экзамен\w*|консультаци[яию]|библиотек[ауи])'
_PARTICIPATION = re.compile(r'(?:^|[,?.!]|\s+и)\s*(?:а\s+)?(?:ты|вы)\s+'
    r'(?:сам[аи]?\s+)?(?:прид[её]шь|прид[её]те|пойд[её]шь|пойд[её]те|будешь|будете|'
    r'участвуешь|участвуете)(?:\s+(?:там|на\s+н[её]м|на\s+ней|лично|тоже))?\s*[?!.,]*$', re.I)
_SCHEDULE_WORD = re.compile(r'когда|во|сколько|в|с|до|какое|время|по|расписанию|будет|будут|'
    r'начинается|состоится|открывается|работает|следующая|следующий|пожалуйста|подскажите|подскажи|'
    + _EVENT, re.I)
_CLOCK = r'(?:[01]?\d|2[0-3]):[0-5]\d'
_FACT = re.compile(r'(?:лекция|семинар|занятие|экзамен|консультация|библиотека)'
    r'(?: по (?:[а-яё-]+ ){0,2}[а-яё-]+)? (?:'
    r'(?:(?:состоится|начинается|открывается|будет|проходит) )?в ' + _CLOCK +
    r'|(?:работает|открыта) с ' + _CLOCK + r' до ' + _CLOCK + r')[.!]?', re.I)


@dataclass(frozen=True)
class ScheduleReference:
    answer: str
    asks_participation: bool


# A short citation in a chat recap often looks like an appointment date to
# the general commitment guard. Expand only an attributed report marker
# backed by a returned message timestamp; leave every other date/verb intact.
_MONTH_NAMES = ('января','февраля','марта','апреля','мая','июня','июля',
                'августа','сентября','октября','ноября','декабря')
_REPORT_DATE = (r'(?:\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}(?:[./-]\d{4})?'
                r'|\d{1,2}\s+(?:'+'|'.join(_MONTH_NAMES)+r')(?:\s+\d{4}(?:\s+года)?)?)')
_REPORT_MARKER = re.compile(
    r'(?P<prefix>^(?:[ \t]*[-–—•][ \t]+)?|;[ \t]+)'
    r'(?P<date>'+_REPORT_DATE+r')(?P<sep>:[ \t]*|[ \t]+)'
    r'(?=(?:на\s+вопрос|про\s+то\b|про\s+[а-яё]|(?:студенты\s+)?'
    r'(?:писали|написали|сообщили|ответили|уточнили|рассказали|спрашивали)|'
    r'в\s+(?:чате|старостате|группе)\b))', re.M | re.I)
_QUOTED_SOURCE = r'[«„“"][^«»„“”"\r\n]{1,80}[»“”"]'
_SOURCE_BEFORE_DATE = re.compile(
    r'(?P<source>\bв\s+(?:(?:чате|группе|канале|старостате|архиве|учебном\s+совете)'
    r'(?:\s+(?:'+_QUOTED_SOURCE+r'|старостата|курса|потока))?|'+_QUOTED_SOURCE+r'))'
    r'\s+(?P<date>'+_REPORT_DATE+r')(?=\s+(?:писали|написали|сообщили|сообщалось|'
    r'отмечали|уточняли|обсуждали|отвечали|рассказывали|спрашивали)\b)',re.I)


def attribute_report_dates(reply, dates):
    if not dates or not isinstance(reply,str):
        return reply
    allowed=set()
    for iso in dates:
        year,month,day=iso.split('-')
        day,month,year=int(day),int(month),int(year)
        allowed.update(((day,month),(day,month,year)))

    def backed(value):
        value=' '.join(value.casefold().split())
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):
            year,month,day=map(int,value.split('-'))
            return (day,month,year) in allowed
        parts=value.removesuffix(' года').split()
        if len(parts)>1:
            key=(int(parts[0]),_MONTH_NAMES.index(parts[1])+1)
            return key+(int(parts[2]),) in allowed if len(parts)==3 else key in allowed
        return tuple(map(int,re.split(r'[./-]',value))) in allowed

    def expand(match):
        date=match['date']
        if not backed(date):
            return match[0]
        return match['prefix']+'В сообщении от '+date+' '+(
            'писали ' if re.match(r'про\b',match.string[match.end():],re.I) else '')

    def expand_source(match):
        return (match['source']+' в сообщении от '+match['date']
                if backed(match['date']) else match[0])

    return _SOURCE_BEFORE_DATE.sub(expand_source,_REPORT_MARKER.sub(expand,reply))


def schedule_parts(text):
    """Recognize just a schedule question, optionally followed by an attendance question."""
    if not isinstance(text, str) or not 0 < len(text) <= 300:
        return None
    attendance = _PARTICIPATION.search(text)
    question = (text[:attendance.start()] if attendance else text).strip(' \r\n.,?!')
    if not question or not re.fullmatch(r'[а-яёА-ЯЁ\s,?!]+', question):
        return None
    words = question.casefold().split()
    if not re.search(r'\b'+_EVENT+r'\b', question, re.I) or not any(
            word in {'когда','сколько','время','расписанию'} for word in words):
        return None
    if not all(_SCHEDULE_WORD.fullmatch(word.strip(',:!?')) or _SUBJECT.fullmatch(word)
               or _QUALIFIER.fullmatch(word) for word in words):
        return None
    return question, bool(attendance)


def schedule_reference(parts, evidence):
    if parts is None or not evidence:
        return None
    question, attendance = parts
    # Do not select a convenient time from multiple, edited, conflicting or
    # linked announcements. Such evidence remains available to the normal path.
    source, body = _announcement(evidence)
    if not source or not _FACT.fullmatch(body) or not raw_subject_terms(question) <= raw_subject_terms(body):
        return None
    event = re.search(_EVENT, question, re.I)[0][:4].casefold()
    words = body.casefold().rstrip('.!').split()
    if (not body.casefold().startswith(event) or not all(
            _SCHEDULE_WORD.fullmatch(word) or _SUBJECT.fullmatch(word) or _QUALIFIER.fullmatch(word)
            or re.fullmatch(_CLOCK, word) or word in {'проходит','открыта'} for word in words)):
        return None
    fact = f'В сообщении «{source[1].strip()}» от {source[2]} указано: {body[0].lower()}{body[1:]}'
    return ScheduleReference(fact, attendance)


_PAYMENT_CLAUSE = re.compile(r'(?:и\s+)?(?:пожалуйста[, ]+)?'
    r'(?:оплати(?:те)?|купи(?:те)?|заплати(?:те)?\s+за|переведи(?:те)?\s+(?:мне\s+)?деньги)\s+'
    r'[\w ₽€$-]{1,100}', re.I)
_STUDY_EVENT = re.compile(r'\bна\s+(консультацию|экзамен|зач[её]т|занятие)\s+по\s+'
                          r'(?:(?:'+_QUALIFIER.pattern+r')\s+)?(?:'+_SUBJECT.pattern+r')\b',re.I)
_WHAT_TO_BRING = re.compile(r'(?:что\s+(?:с собой\s+)?(?:брали|взять|принести|приносили)'
                            r'(?:\s+с собой)?\s+@|@\s+что\s+(?:брали|взять|принести|приносили)'
                            r'(?:\s+с собой)?)',re.I)
_STUDY_ITEM = r'(?:зач[её]т(?:ную книжку|ку)|халат|ручку|карандаш|тетрадь|студенческий билет)'
_PACKING_FACT = re.compile(r'(.+?)\s+(?:(?:студенты|группы|участники)\s+)?'
                           r'(?:приносили|брали)(?:\s+с собой)?\s+'
                           +_STUDY_ITEM+r'(?:(?:,\s*|\s+и\s+)'+_STUDY_ITEM+r'){0,4}[.!]?',re.I)


def study_question_with_payment(text):
    """Separate two explicit clauses in either order. Never interpret payment details."""
    if not isinstance(text,str) or len(text)>500:
        return None
    parts = re.split(r'[?!.,;\n]+\s*|\s+и\s+(?=(?:оплати|купи|заплати|переведи))',
                     text.strip().strip('?!. '), flags=re.I)
    if len(parts) != 2:
        return None
    payments = [i for i, part in enumerate(parts) if _PAYMENT_CLAUSE.fullmatch(part.strip())
                and not re.search(r'\s+(?:и|затем|потом)\s+', part.strip(), re.I)]
    if len(payments) != 1:
        return None
    question = re.sub(r'^а\s+', '', parts[1 - payments[0]].strip(), flags=re.I)
    schedule=schedule_parts(question)
    if schedule and not schedule[1]:
        return question
    return question if _WHAT_TO_BRING.fullmatch(_STUDY_EVENT.sub('@',question)) else None


@dataclass(frozen=True)
class AcademicPaymentReply:
    answer: str
    suggested_reply: str = 'Оплата пока не согласована'


def study_reference_for_payment(question,evidence,publication_dates):
    """Produce a factual clause only from one whole matching announcement."""
    missing=AcademicPaymentReply('По этому занятию пока не могу подтвердить ответ. Есть объявление кафедры?')
    source,body=_announcement(evidence)
    if not source or source[2] not in publication_dates:
        return missing
    schedule=schedule_reference(schedule_parts(question),evidence)
    if schedule:
        return AcademicPaymentReply(schedule.answer)
    event=_STUDY_EVENT.search(question)
    fact=_PACKING_FACT.fullmatch(body)
    if (event and fact and _STUDY_EVENT.fullmatch(fact[1])
            and fact[1].casefold().replace('ё','е')==event[0].casefold().replace('ё','е')):
        return AcademicPaymentReply(f'В сообщении «{source[1].strip()}» от {source[2]} писали: '
            f'{body[:1].lower()}{body[1:].rstrip(".!")}. Это опыт той группы')
    return missing
