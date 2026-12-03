"""Read-only schedule from the owner's approved LKO export for their own group."""
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from contact_directory import ContactDirectory
from group_schedule_source import MOSCOW
from group_schedule_install import MAX_CATALOG, unpack

MAX_BYTES = MAX_CATALOG
_MONTHS = ('января','февраля','марта','апреля','мая','июня','июля','августа','сентября','октября','ноября','декабря')
_DAY = re.compile(r'\b(послезавтра|завтра|сегодня|\d{4}-\d\d-\d\d|\d{1,2}\.\d{1,2}(?:\.\d{4})?|'
                  r'\d{1,2} (?:'+'|'.join(_MONTHS)+r')(?: \d{4})?|'
                  r'понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье)\b')
_WEEKDAYS = ('понед','вторн','сред','четвер','пятниц','суббот','воскрес')
_EXAM = re.compile(r'\b(?:экзамен\w*|зач[её]т\w*|аттестац\w*|цт)\b')
_PAIR = r'пар(?:а|у|е|ы|ой|ам|ами|ах)?'
_LESSON = re.compile(r'\b(?:расписани\w*|'+_PAIR+r'|заняти\w*|лекци\w*|практик\w*|семинар\w*|аудитори\w*|кабинет\w*)\b')
_ASK = re.compile(r'\b(?:когда|куда|где|что|каки\w*|како\w*|кто|сколько|во сколько|у кого|расписани\w*|напомни)\b')
_OTHER = re.compile(r'\b(?:свобод\w*|встре\w*|перенес\w*|перенос\w*|можешь|напиши|передай|отправ\w*|договор\w*|отмен\w*|пересда\w*|отработ\w*|билеты|вопросы|материал\w*|дума\w*|говорят|отзыв\w*|принимает|спрашивает|готов\w*|почему|как сдавать|допуск\w*|ты|вы)\b')
_SUBJECTS = {
    'топограф': ('топк','топограф','оперативн'), 'патофизиол': ('патфиз','патофиз'),
    'патологическая анатомия': ('патан','патанат','патологическая анатомия','патологической анатом'),
    'пропедевтик': ('пропед','пвб'), 'гигиен': ('гигиен',), 'фармаколог': ('фарм',),
    'доказательная медицин': ('докмед','доказательн'), 'общественное здоров': ('озз','обществен'),
    'общая хирург': ('общая хирург','общей хирург','общую хирург','общхир'),
    'биохим': ('биохим',), 'физическ': ('физр','физкульт','физическ'),
    'деятельность медицинской сестры': ('сестринск','сестрин','медсестр','деятельност'),
    'хирургические манипуляции': ('манипуляц','хирургические манипуляц','хирургическим манипуляц'),
}

def subjects_in(text):
    words = ' '+text.casefold().replace('ё','е')
    return {stem for stem, aliases in _SUBJECTS.items() if any(' '+alias in words for alias in aliases)}

def membership(key, directory):
    category = os.getenv('STUDY_OWN_GROUP_CATEGORY_ID','').strip()
    if category:
        revision, groups = directory.academic_membership(key.owner_id,key.chat_id,(category,))
        if category in groups:
            return category, revision
    return None

_GROUP = re.compile(r'(?<!\d)(\d{3})\s*(?:[-–—/]\s*|\s+)?(\d{2,3})(?!\d)')
_OUR_NUMBERS = {'701-151','701-76'}
_OTHER_GROUP = re.compile(r'\b(?:друг\w*|соседн\w*)\s+групп|\bгрупп\w*\s+(?:друг\w*|соседн\w*)')
_PREAMBLE = re.compile(r'^(?:(?:бро|брат|привет|здравствуй(?:те)?|добрый день|добрый вечер|доброе утро|'
                       r'виктор|витя|вить|пожалуйста|слушай|подскажи(?:те)?|'
                       r'скажи(?:те)?|напомни(?:те)?|мож(?:ешь|ете) (?:подсказать|напомнить|сказать|показать))'
                       r'\b[\s!.,—–-]*)+')
_FIRST = re.compile(r'\b(?:перв(?:ая|ой|ую)|1[- ]?я)\s+'+_PAIR+r'\b')
_TIMETABLE_WORD = re.compile(
    r'каки[ех]|како[йем]|кака[яую]|сколько|когда|где|куда|что|ч[её]|кто|во|в|с|к|на|у|по|нас|нам|мы|'
    r'парам|парами|парах|пара|пары|пар|пару|паре|первая|первую|первой|я|занятия|занятий|занятие|занятиям|'
    r'расписание|расписанию|время|начало|начинается|начинаются|заканчивается|заканчиваются|'
    r'лекция|лекции|семинар|семинары|экзамен|зачет|практика|аудитория|аудитории|кабинет|адрес|корпус|'
    r'преподаватель|ведет|преподает|вести|укажи|будет|будут|есть|ли|идем|идти|едем|ехать|'
    r'следующий|групп[аыеу]?|нашей|наша|для|этой|моя|моей|другой|других|соседней|пожалуйста|а|так|там|за')

def _query(text):
    if not isinstance(text,str) or len(text)>240:
        return ''
    q=_PREAMBLE.sub('',' '.join(text.casefold().replace('ё','е').split()))
    if 'по учебе' in q and _DAY.search(q) and re.search(r'\bчто\b',q):
        candidate=re.sub(r'\bпо учебе\b','по расписанию',q)
        # "Что завтра по учёбе?" is a day-agenda question. Homework or a
        # separate personal request in the same message retains its own route.
        if _explicit_timetable(candidate):
            return candidate
    return q

def _group_numbers(q):
    return {first+'-'+second for first, second in _GROUP.findall(q)}

def _asks(q):
    if _ASK.search(q):
        return True
    remainder=_DAY.sub('',q)
    return bool(re.fullmatch(r'\s*(?:на\s+)?(?:по\s+парам|пары)\s*[?.!]*',remainder))

def _explicit_timetable(q):
    if not q or _OTHER.search(q) or not _asks(q) or len(_DAY.findall(q))>1:
        return False
    if not _LESSON.search(q) and not _EXAM.search(q):
        return False
    rest=_GROUP.sub(' ',_DAY.sub(' ',q))
    if re.search(r'[^а-я0-9\s,!?\.\-]',rest) or re.search(r'\d',_FIRST.sub(' ',rest)):
        return False
    return all(_TIMETABLE_WORD.fullmatch(w) or subjects_in(w) for w in re.findall(r'[а-я]+',rest))

@lru_cache(maxsize=2)
def _parse(blob):
    return tuple(table for table, _ in unpack(json.loads(blob.decode('utf-8-sig'))))

def read_table(day=None):
    value=os.getenv('STUDY_GROUP_TIMETABLE','').strip()
    if not value:
        return None
    path=Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError('Invalid group schedule file')
    with path.open('rb') as source:
        blob=source.read(MAX_BYTES+1)
    if len(blob)>MAX_BYTES:
        raise ValueError('Group schedule too large')
    day = day or datetime.now(MOSCOW).date()
    tables = _parse(blob)
    def distance(table):
        return max((table.semester_start-day).days,(day-table.semester_end).days,0)
    return min(tables,key=distance), hashlib.sha256(blob).digest()

def _date_for(token, today, covered=None):
    offsets={'сегодня':0,'завтра':1,'послезавтра':2}
    if token in offsets:
        return today+timedelta(days=offsets[token])
    for i, prefix in enumerate(_WEEKDAYS):
        if token.startswith(prefix):
            return today+timedelta(days=(i-today.weekday())%7)
    if '-' in token:
        return date.fromisoformat(token)
    if ' ' in token:
        day,month,*year=token.split()
        month=_MONTHS.index(month)+1
    else:
        day,month,*year=token.split('.')
    if not year and covered:
        start,end=covered
        possible=[]
        for y in range(max(start.year,today.year-1),min(end.year,today.year+1)+1):
            try:
                candidate=date(y,int(month),int(day))
            except ValueError:
                continue
            if start <= candidate <= end:
                possible.append(candidate)
        if len(possible)==1:
            return possible[0]
    return date(int(year[0]) if year else today.year,int(month),int(day))

def _matches(lesson, subjects):
    return not subjects or any(t in lesson.title.casefold().replace('ё','е') for t in subjects)

def _time_tag(row):
    return f'{row.date:%d.%m}, {row.start:%H:%M}–{row.end:%H:%M} · {row.title}'

def _lesson_text(row):
    location='онлайн' if row.delivery_mode=='remote' else ', '.join(dict.fromkeys(x for x in (row.building,row.address) if x))
    details=[_time_tag(row),row.type,('преподаватель: '+row.teacher) if row.teacher else 'преподаватель не указан',
             location or 'место не указано',('ауд. '+row.room) if row.room else None,
             ('подгруппа '+row.subgroup) if row.subgroup else None,
             ('отменено' if row.status=='cancelled' else 'изменено' if row.status=='changed' else None)]
    return ' · '.join(v for v in details if v)

def teachers_for(key, subject):
    terms=subjects_in(subject)
    if not terms or not membership(key,ContactDirectory()):
        return ()
    data=read_table()
    today=datetime.now(MOSCOW).date()
    if not data or not data[0].semester_start <= today <= data[0].semester_end:
        return ()
    lessons=[r for r in data[0].lessons if r.group=='Наша группа' and r.teacher and
             r.status!='cancelled' and _matches(r,terms)]
    return tuple(dict.fromkeys(r.teacher for r in sorted(lessons,key=lambda r:abs((r.date-today).days))))

@dataclass(frozen=True)
class TimetableResult:
    text: str
    current: object
    standalone: bool

def timetable_for(key, text, directory, *, moment=None):
    q=_query(text)
    if _OTHER_GROUP.search(q) or _group_numbers(q)-_OUR_NUMBERS:
        return None
    if not 0<len(q)<=200 or not _asks(q) or _OTHER.search(q) or not os.getenv('STUDY_GROUP_TIMETABLE'):
        return None
    dates=_DAY.findall(q)
    exam=_EXAM.search(q)
    subjects=subjects_in(q)
    instructor=re.search(r'\b(?:кто\s+(?:у нас\s+)?(?:ведет|преподает)|кто.*будет вести|у кого у нас)\b',q)
    if len(dates)>1 or not (exam or _LESSON.search(q) or instructor and (dates or subjects)
            or dates and re.search(r'куда.*(?:идем|ехать)|что у нас|что сегодня|что завтра',q)):
        return None
    grant = membership(key,directory)
    if not grant:
        return None
    clock=lambda:moment if moment is not None else datetime.now(MOSCOW)
    today=clock().astimezone(MOSCOW).date()
    try:
        current_data=read_table(today)
        if not current_data:
            return None
        active=current_data[0]
        when=_date_for(dates[0],today,(active.semester_start,active.semester_end)) if dates else today
    except ValueError:
        return None
    data=current_data if active.semester_start <= when <= active.semester_end else read_table(when)
    if not data:
        return None
    table,signature=data
    if re.search(r'\bпо\s+(?!(?:расписани\w*|парам|занятиям)\b)',q) and not subjects:
        return None
    lessons=[r for r in table.lessons if r.group=='Наша группа' and _matches(r,subjects)]
    if instructor and subjects and not dates and not exam:
        future=[r for r in lessons if r.date >= today and r.status!='cancelled']
        if future:
            when=future[0].date
    upcoming=bool(exam and not dates)
    if upcoming:
        tag=exam[0][:3]
        lessons=[r for r in lessons if r.date>=today and tag in (r.type or '').casefold().replace('ё','е')]
        if lessons:
            when=lessons[0].date
    lessons=[r for r in lessons if r.date==when and (not exam or exam[0][:3] in (r.type or '').casefold().replace('ё','е'))]
    if lessons and _FIRST.search(q):
        active=[r for r in lessons if r.status!='cancelled']
        first=min(r.start for r in active or lessons)
        lessons=[r for r in active or lessons if r.start==first]
    group='группы 701-151'
    if not table.semester_start <= when <= table.semester_end:
        body=f'На {when:%d.%m.%Y} у меня нет расписания {group}. Загруженный период заканчивается {table.semester_end:%d.%m.%Y}.'
    elif not lessons:
        body=('В загруженном расписании группы нет подходящей записи об этом экзамене или зачёте.'
              if exam else f'В расписании {group} на {when:%d.%m.%Y} подходящих занятий не указано.')
    else:
        rows=[]
        used=0
        for lesson in lessons:
            line=_lesson_text(lesson)
            if used+len(line)+1 > 2700:
                rows.append(f'Ещё занятий в расписании: {len(lessons)-len(rows)}. Можно уточнить предмет.')
                break
            rows.append(line)
            used+=len(line)+1
        body=f'По расписанию {group} на {when:%d.%m.%Y} (МСК):\n'+'\n'.join(rows)
    body+=f'\nИсточник — ЛКО, выгрузка от {table.updated_at:%d.%m.%Y}.'
    def current():
        latest=read_table(when)
        return bool(latest and latest[1]==signature and clock().astimezone(MOSCOW).date()==today
                    and membership(key,directory)==grant)
    simple_words = (r'когда|где|куда|сегодня|завтра|послезавтра|какой|какие|какая|каком|какое|'
                    r'сколько|во|в|на|у|по|нас|мы|идем|идти|едем|что|кто|ведет|преподает|вести|укажи|'
                    r'пары|пара|пару|паре|расписание|расписанию|занятия|занятие|'
                    r'аудитория|аудитории|кабинет|преподаватель|лекция|практика|экзамен|зачет|'
                    r'будет|будут|следующий|группы|нашей|адрес|корпус|подскажи|пожалуйста')
    tokens=re.findall(r'[а-я]+',_DAY.sub(' ',q))
    ordinary=all(re.fullmatch(simple_words,t) or subjects_in(t) for t in tokens)
    return TimetableResult(body,current,_explicit_timetable(q) or (ordinary and not re.search(r'[^а-я0-9\s!?.,-]',q)))

def direct_timetable(key, text, directory, *, moment=None):
    """An exact standalone question never falls back to a personal calendar or other chat."""
    if not os.getenv('STUDY_GROUP_TIMETABLE'):
        return None
    q=_query(text)
    if not _explicit_timetable(q):
        return None
    if _OTHER_GROUP.search(q) or _group_numbers(q)-_OUR_NUMBERS:
        return TimetableResult('Для этой группы у меня пока нет подтверждённого расписания. Можешь прислать её расписание?', lambda:True, True)
    try:
        grant = membership(key,directory)
    except (ValueError,OSError,sqlite3.Error):
        grant = None
    if not grant:
        if _group_numbers(q):
            return TimetableResult('Расписание этой группы пока недоступно в этом чате',lambda:True,True)
        return TimetableResult('Какой у тебя номер группы? Уточни, чтобы я мог проверить нужное расписание', lambda:True, True)
    try:
        result=timetable_for(key,text,directory,moment=moment)
    except (ValueError,OSError):
        result=None
    return result or TimetableResult('Сейчас не получилось проверить расписание в выгрузке ЛКО. Попробуй позже',lambda:True,True)
