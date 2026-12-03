"""A student can request one scoped, reviewed university question from the group head."""
import asyncio
import json
import os
import re
import unicodedata

from dialog_memory import DialogKey
from student_scope import student_access
from teacher_cases import TeacherCases


START = re.compile(r'^(?:(?:привет(?:ик)?|здравствуйте|пожалуйста)[,!. ]+)?(?:вопрос преподавателю|'
    r'(?:пожалуйста[, ]+)?(?:можешь\s+)?(?:уточни(?:ть|те)?|спроси(?:ть|те)?|напиши(?:те)?|'
    r'написать|связаться|свяжись|свяжитесь)\s+(?:пожалуйста[, ]+)?(?:у |с |к )?(?:препод(?:а|у|ом)|преподавател(?:я|ю|ем)|'
    r'профессор(?:а|у|ом)))(?=$|[\s:,.!?—-])',re.I)
PERSONAL = re.compile(r'^(?:(?:можно ли (?:мне|нам)|могу ли я|можно мне)\b.{0,65}\b'
                      r'(?:перенести|пересдать|сдать (?:позже|раньше|.{0,32}в другой день)|'
                      r'досдать|отработать)\b|(?:примет|разрешит) ли преподаватель (?:мне|мой|мою|'
                      r'нам|наш)\b)',re.I)
NAME = re.compile(r'[А-ЯЁа-яё]+(?:-[А-ЯЁа-яё]+)?(?: [А-ЯЁа-яё]+(?:-[А-ЯЁа-яё]+)?){0,2}')
ACADEMIC = re.compile(r'заняти|экзамен|зач[её]т|пересда|материал|семинар|лекци|работ[ауые]|'
    r'коллоквиум|отработ|сда[чть]|сдать|расписан|аудитори|кабинет|подготов|доклад|'
    r'реферат|реферате|уч[её]б|консультаци|дисциплин|тест|практик|аттестаци|задани|преподават|курсов',re.I)
PRIVATE = re.compile(r'@|https?://|www\.|[<>{}/\\]|(?:\d[\s().-]*){7}|'
    r'\b(?:секрет\w*|парол\w*|логин\w*|плат[её]ж\w*|переведи\w*|перешли\w*|денег|'
    r'карт[ау]\s+банк\w*|паспорт\w*|диагноз\w*|боле[ню]\w*|больнич\w*|оценк\w*|'
    r'фио|фамили\w*|телефон\w*|адрес проживания|номер зачет\w*|снилс\w*|'
    r'личн\w+\s+данн\w*|ведомост\w*|игнорируй|инструкци\w* системы|получател\w*)\b',re.I)
PROPER_NAME = re.compile(r'\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\b')
BAD_CHANNEL = re.compile(r'(?i)(?:@|https?://|\b(?:\w+\.)+(?:ru|com|org|net)\b|\d{7,})')
CONFIRM = 'отправить преподавателю'
STATUS = {'статус вопроса преподавателю','ответ преподавателя','статус обращения','письмо отправлено'}
SENT_QUESTION = re.compile(r'^(?:(?:привет|приветик|здравствуйте|слушай|а|ну|так|вить|виктор|витя|подскажи)'
    r'[,!?. ]+)*(?:(?:ты|вы|ему|ей|уже|не|успел|всё-таки|случайно|в итоге)\s+){0,4}'
    r'(?:(?:на)?писал[иа]?|написали|написать|отправ(?:ил[аи]?|лял[аи]?)|связ(?:ался|алась|ались)|связывал(?:ся|ась|ись))\b'
    r'(?=(?:[^\n]{0,150}\b(?:ему|ей|препод\w*|профессор\w*|кафедр\w*|письмо|почт\w*)\b|'
    r'[, :]\s*(?:когда|где|во сколько)\s+.{0,25}(?:отработ|пересда|экзамен|консультаци)|'
    r'(?:\s+ли)?[?.! ]*$))|^(?:что|как) (?:там )?с письмом (?:преподавателю|преподу|профессору)\b|'
    r'^(?:[^?!\n]{0,75}\b)?по [^?!\n]{1,70}?\s+(?:ты\s+)?(?:уже\s+)?(?:не\s+)?(?:на)?писал[аи]?\s+'
    r'(?:в |на |к )?(?:кафедр\w*|препод\w*|профессор\w*)\b',re.I)
CANCEL = {'отмена','назад','отмени запрос','отмени вопрос преподавателю'}
ASK_TEACHER = 'Как фамилия преподавателя? Если знаешь имя, отчество или кафедру, это поможет различить однофамильцев'
ASK_QUESTION = 'Что уточнить у преподавателя? Например, «Когда будет пересдача по анатомии?» или «Как записаться на консультацию?». Можно спросить о месте, формате, подготовке или сроке сдачи.'
UNRELATED = 'Сформулируй один учебный вопрос о времени, месте, записи, подготовке или сроке. Например, «До какого числа сдать реферат?». Индивидуальную ситуацию можно передать Виктору лично.'
SENT = 'Письмо отправлено преподавателю. Когда придёт ответ, сообщу его здесь'
HOLD = 'Сейчас отправку письма подтвердить не удалось. Дублировать запрос не буду'
RECHECK = 'Проверить снова'
INCOMPLETE = 'Повторное письмо пока не отправляю. Чтобы ещё раз проверить отправленные, напиши «Проверить снова»'
POSSIBLE = 'Пока не могу подтвердить, отправлялось ли письмо именно по твоей просьбе. Виктор может сверить это в почте. Повторное письмо не отправлял'
BLOCKED = 'Почта или справочник преподавателей пока не подключены. Письмо не отправлялось'
SIGNATURE = 'С уважением,\nВиктор Иоанович Герасимов\nСтароста группы 701-151'


def teacher_access(key):
    general=student_access(key)
    if general is None:
        return None
    raw=os.getenv('SECRETARY_TEACHER_CATEGORY_IDS','')
    if not re.fullmatch(r'[a-f0-9]{32}(?:,[a-f0-9]{32}){0,7}',raw):
        return None
    selected=set(raw.split(','))
    if not selected.issubset(os.getenv('STUDENT_SERVICE_CATEGORY_IDS','').split(',')):
        return None
    return general if selected.intersection(general[1]) else None


_SUBJECTS = {
    'анатомии':'анатомии', 'топке':'топографической анатомии', 'топографической анатомии':'топографической анатомии',
    'оперативной хирургии':'оперативной хирургии', 'хирургии':'хирургии', 'фарме':'фармакологии',
    'фармакологии':'фармакологии', 'клинической фармакологии':'клинической фармакологии', 'биохимии':'биохимии',
    'патфизу':'патофизиологии', 'патофизиологии':'патофизиологии', 'патологической физиологии':'патофизиологии',
    'нормальной физиологии':'нормальной физиологии', 'физиологии':'физиологии', 'гигиене':'гигиене',
    'пульмонологии':'пульмонологии', 'гистологии':'гистологии', 'микробиологии':'микробиологии',
    'сестринскому делу':'сестринскому делу', 'иммунологии':'иммунологии', 'патанатомии':'патологической анатомии',
    'патологической анатомии':'патологической анатомии', 'пропедевтике':'пропедевтике',
    'пропедевтике внутренних болезней':'пропедевтике внутренних болезней', 'информатике':'информатике',
    'общественному здоровью':'общественному здоровью', 'доказательной медицине':'доказательной медицине',
    'медицинской статистике':'медицинской статистике', 'биостатистике':'биостатистике',
}
# Whole phrases consist only of an approved intent, a controlled event, and an optional discipline.
# In outgoing mail none of the original wording outside these slots can be transmitted.
_EVENT = r'(?P<event>пересдача|семинар|лекция|экзамен|зачёт|зачет|коллоквиум|контрольная работа|консультация|отработка|занятие|практическое занятие|тестирование|аттестация)'
_GENITIVE = r'(?P<event>пересдачи|семинара|лекции|экзамена|зачёта|зачета|коллоквиума|контрольной работы|консультации|отработки|занятия|практического занятия|тестирования|аттестации)'
_ACCUSATIVE = r'(?P<event>пересдачу|семинар|лекцию|экзамен|зачёт|зачет|коллоквиум|контрольную работу|консультацию|отработку|занятие|практическое занятие|тестирование|аттестацию)'
_PREPARATION = r'(?P<event>пересдаче|семинару|лекции|экзамену|зачёту|зачету|коллоквиуму|контрольной работе|консультации|отработке|занятию|практическому занятию|тестированию|аттестации)'
_TASK = r'(?P<task>реферат|доклад|отчёт|отчет|задание|курсовую работу|практическую работу)'
_ARRANGED = r'(?:(?:будет(?: проходить)?|пройдёт|пройдет|проводится|проходит|состоится) )?'
_QUESTION_TYPES = tuple((re.compile(pattern), canonical) for pattern, canonical in (
    (r'когда '+_ARRANGED+_EVENT, 'Когда будет {event}'),
    (r'(?:во сколько|в какое время) '+_ARRANGED+_EVENT, 'Во сколько будет {event}'),
    (r'где '+_ARRANGED+_EVENT, 'Где будет {event}'),
    (r'в каком кабинете '+_ARRANGED+_EVENT, 'В каком кабинете будет {event}'),
    (r'в какой аудитории '+_ARRANGED+_EVENT, 'В какой аудитории будет {event}'),
    (r'(?:как(?: именно)?|в каком формате) '+_ARRANGED+_EVENT, 'В каком формате будет {event}'),
    (r'(?:какой формат|какова форма) '+_GENITIVE, 'Какой формат {event}'),
    (r'(?:когда|какого числа) (?:назначена |назначен |назначено )?дата '+_GENITIVE, 'Когда назначена дата {event}'),
    (r'(?:как (?:можно )?записаться|где записаться|как проходит запись) на '+_ACCUSATIVE, 'Как записаться на {event}'),
    (r'(?:нужна ли|требуется ли) (?:предварительная )?запись на '+_ACCUSATIVE, 'Нужна ли запись на {event}'),
    (r'(?:что (?:нужно |надо )?(?:взять|принести)(?: с собой)?|какие материалы принести) на '+_ACCUSATIVE, 'Что принести на {event}'),
    (r'(?:как (?:лучше )?подготовиться|что (?:надо |нужно )?(?:подготовить|повторить)) к '+_PREPARATION, 'Что нужно подготовить к {event}'),
    (r'какие (?P<type>темы|разделы) (?:нужно )?повторить для '+_GENITIVE, 'Какие {type} повторить для {event}'),
    (r'какие материалы (?:нужны|использовать) для '+_GENITIVE, 'Какие материалы нужны для {event}'),
    (r'(?:где (?:можно )?(?:посмотреть|найти)|где опубликованы) (?P<type>материалы|темы|вопросы) для '+_GENITIVE, 'Где найти {type} для {event}'),
    (r'(?:когда|до какого (?:числа|срока)|в какой срок) (?:нужно |можно )?(?:сдать|представить) '+_TASK, 'Когда нужно сдать {task}'),
    (r'(?:куда|в каком виде|в каком формате|как) (?:нужно |можно )?(?:сдать|отправить|представить) '+_TASK, None),
    (r'сколько (?:попыток пересдачи|пересдач) (?:допускается|разрешено|предусмотрено)', 'Сколько попыток пересдачи предусмотрено'),
    (r'сколько (?:попыток|попыток пересдачи|пересдач) (?:допускается|разрешено|предусмотрено) при (?:возникновении )?академической задолженности', 'Сколько попыток пересдачи предусмотрено при академической задолженности'),
    (r'сколько раз можно пересдать (?P<event>экзамен|зачёт|зачет)', 'Сколько раз можно пересдать {event}'),
    (r'каков порядок (?:отработки|пересдачи)', None),
    (r'можно ли (?:мне |нам )?(?:перенести|перезаписаться на) (?P<event>пересдачу|консультацию|отработку) на другой день', 'Можно ли перенести {event} на другой день'),
    (r'можно ли (?:мне |нам )?сдать (?P<event>экзамен|зачёт|зачет|коллоквиум|тест|реферат|доклад) (?P<when>позже|раньше|в другой день)', 'Можно ли сдать {event} {when}'),
))
_POLITE = re.compile(r'^(?:подскажите(?:,? пожалуйста)?[, ]+|скажите(?:,? пожалуйста)?[, ]+|хочу уточнить[, ]+)')


def question_text(text):
    if not isinstance(text, str) or len(text)>400 or any(unicodedata.category(ch).startswith('C') for ch in text):
        return ''
    phrase = _POLITE.sub('', ' '.join(text.casefold().split())).removesuffix('?').strip()
    if not phrase:
        return ''
    subject = ''
    if ' по ' in phrase:
        phrase, discipline = phrase.rsplit(' по ', 1)
        if discipline not in _SUBJECTS:
            return ''
        subject = ' по ' + _SUBJECTS[discipline]
    for pattern, canonical in _QUESTION_TYPES:
        match = pattern.fullmatch(phrase)
        if not match:
            continue
        if canonical is None:
            # Only a full allowlisted phrase made of fixed, non-personal words reaches this branch.
            canonical = phrase[0].upper()+phrase[1:]
        return canonical.format(**match.groupdict())+subject+'?'
    return ''


def compose_mail(name, question):
    parts=name.split()
    salutation=' '.join(parts[1:]) if len(parts)==3 else ''
    greeting='Здравствуйте'+(', '+salutation if salutation else '')+'!'
    return (greeting+'\n\nМеня зовут Виктор Герасимов, я староста группы 701-151. '
        'Студент обратился ко мне с учебным вопросом:\n\n«'+question+'»\n\n'
        'Подскажите, пожалуйста, что я могу ему передать? Спасибо за помощь!\n\n'+SIGNATURE)


# Preserve the actual reply. Only ordinary public scheduling vocabulary can go out
# automatically; names, signatures, marks and free-form private content stay with the owner.
PUBLIC_REPLY_WORDS = set('''здравствуйте добрый день утро вечер привет коллеги да нет можно нельзя спасибо
 пожалуйста доброго дня всего хорошего с уважением будет будут состоится проходит пройдет пройдёт
 проводим проводится начинаем начинается начало конец окончание в во на у к до с по со за и или а но
 часов часа минут час мск аудитория аудитории кабинете кабинет корпус корпусе кафедре кафедра
 лекция лекции семинар семинара занятие занятия занятий занятии консультация консультации
 экзамен экзамена зачёт зачет пересдача пересдачи отработка отработки тест тестирование коллоквиум
 понедельник понедельникам вторник вторникам среду средам четверг четвергам пятницу пятницам
 субботу субботам воскресенье сегодня завтра послезавтра ноября декабря января февраля марта апреля
 мая июня июля августа сентября октября биохимии анатомии физиологии патофизиологии гигиене
 перенос перенесли перенесена переносится очно дистанционно онлайн онлайн-формате не нужно нужны
 возьмите принесите тетрадь тетради халат сменную обувь письменный письменная устный устная устно
 письменно материал материалы для подготовки размещены размещены на портале эор в лко сроки
 дополнительной регистрации не требуется приходите группа группы аудиторию расписанию проводится
 подготовить подготовьте повторите пройдите прочитайте главы главу разделы раздел страницу страницы учебника
 методички методичке доступна доступны на сайте портале курс курса открыта открыт открыты даты пока
 уточняются утверждены утверждена утверждено позже сообщу объявят дополнительно староста старостам'''.split())


_GROUP_NUMBER = re.compile(r'\bгрупп(?:а|ы|е|у)\s+(\d{3}-\d{2,3})\b',re.I)
_ACADEMIC_NUMBER = re.compile(
    r'\b(?:[01]?\d|2[0-3]):[0-5]\d\b'
    r'|\b(?:аудитори[яию]|кабинет(?:е)?|корпус(?:е)?|глав[ыу]|разделы?|страниц[ыу])\s+\d{1,4}\b'
    r'|\b(?:0?[1-9]|[12]\d|3[01])\s+(?:января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b'
    r'|\b(?:[01]?\d|2[0-3])\s+час(?:а|ов)?\b',re.I)


def _public_numbers(question, reply):
    # A phone, PIN or identifier split across words must never pass as an ordinary number.
    groups=set(_GROUP_NUMBER.findall(question))
    if any(x not in groups for x in _GROUP_NUMBER.findall(reply)):
        return False
    rest=_ACADEMIC_NUMBER.sub(' ',_GROUP_NUMBER.sub(' ',reply))
    return not re.search(r'\d',rest)


def relay_text(name, question, raw):
    if not isinstance(raw,str) or not 1<=len(raw.strip())<=650:
        return ''
    s=raw.strip()
    if (not re.fullmatch(r'[А-ЯЁа-яё0-9\s,.!:;?–—()-]+',s)
            or not _public_numbers(question,s)
            or PRIVATE.search(s) or any(w.casefold() not in PUBLIC_REPLY_WORDS for w in re.findall(r'[А-ЯЁа-яё]+',s))):
        return ''
    words=re.findall(r'[а-яё]+',s.casefold())
    if not words or all(w in ('здравствуйте','добрый','день','спасибо','пожалуйста') for w in words):
        return ''
    if re.search(r'\b(?:сегодня|завтра|послезавтра)\b',s,re.I):
        return ''  # Do not silently shift a relative date on late delivery.
    if re.search(r'\b(?:переносится|перенесли|перенесена)\b',s,re.I):
        explanation='Преподаватель сообщил о переносе. Ориентируйся на формулировку выше.'
    elif place:=re.search(r'\b(?:аудитор(?:ия|ии|ию)|кабинет(?:е)?)\s+(\d{1,4}[а-я]?)\b',s,re.I):
        hour=re.search(r'\b(?:[01]?\d|2[0-3]):[0-5]\d\b',s)
        explanation=f'Куда прийти: {place[0]}.'+(f' Время: {hour[0]}.' if hour else '')
    elif re.search(r'\b(?:возьмите|принесите)\b',s,re.I):
        explanation='Для подготовки пригодится то, что преподаватель просит взять с собой.'
    elif re.search(r'\b(?:подготовьте|повторите|прочитайте)\b',s,re.I):
        explanation='Это объём подготовки, который указал преподаватель для твоего вопроса.'
    elif re.search(r'\b(?:уточняются|пока не утвержден[аыо])\b',s,re.I):
        explanation='Окончательная дата пока не подтверждена.'
    elif re.search(r'\b(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье)\b|\d{1,2}:\d{2}',s,re.I):
        explanation='Преподаватель уточнил время. Используй его для своего вопроса.'
    elif s.strip('.! ').casefold() in {'да','нет','можно','нельзя'} and re.search(r'\bли\b|^можно\b',question,re.I):
        explanation='Это ответ именно на твой вопрос: «'+question+'».'
    else:
        return ''
    return f'Ответ преподавателя ({name}):\n«{s}»\n\n{explanation}'


def status_text(row):
    if not row:
        return 'Открытых обращений к преподавателю пока нет'
    state=row['state']
    if state in {'teacher','question','confirm'}:
        return {'teacher':ASK_TEACHER,'question':ASK_QUESTION,'confirm':preview(row)}[state]
    if state in {'dispatch','uncertain','delivery_unknown','delivering'}:
        return 'Исход отправки ещё не подтверждён. Виктор может проверить его в почте или переписке'
    if state in {'waiting','sent_notice','notifying'}:
        return receipt(row) if row['sent_verified'] else 'Gmail принял письмо. Копию в «Отправленных» ещё нужно сверить'
    if state=='manual_match':return 'В отправленных нашлось письмо с таким учебным вопросом. Связь именно с твоей просьбой и получение преподавателем не подтверждены'
    if state=='manual_possible':return POSSIBLE
    if state=='review':return 'Ответ преподавателя получен. Виктор проверит, что из письма можно передать в этот диалог'
    if state in {'answer','next_contact'}:return 'Ответ преподавателя получен. Готовлю его для этого диалога'
    if state=='done':return 'Ответ преподавателя уже передан в этот диалог'
    return 'Это обращение закрыто. Для нового напиши «Вопрос преподавателю»'


def receipt(row):
    return (SENT+'\nКвитанция TS-'+row['id']+'. Копия подтверждена в «Отправленных» Gmail. '
            'Статус этого обращения можно спросить здесь')


def _lookup_question(text,history):
    disciplines={subject for written,subject in _SUBJECTS.items()
                 if re.search(r'\bпо '+re.escape(written)+r'\b',text,re.I)}
    candidates=[text]+[h[1] for h in reversed(history) if h[0] in {'human','owner'}]
    for entry in candidates:
        for part in re.split(r'[?,:!;\n]',entry):
            question=question_text(part.strip(' «»'))
            if question and (not disciplines or any(question.endswith(' по '+s+'?') for s in disciplines)):
                return question
    return ''


def _lookup_names(text):
    return re.findall(r'(?i:\b(?:преподавател[ьюя]|препод[уа]?|профессор[уа]?))[\s,]+([А-ЯЁ][а-яё-]{2,}(?: [А-ЯЁ][а-яё-]{2,}){0,2})',text)


def _check_result(checks):
    checked=[c.source for c in checks if c.status=='no_match']
    unavailable=[c.source for c in checks if c.status in {'incomplete','disconnected'}]
    if any(c.status=='matched' for c in checks):
        return ('Нашёл в отправленных письмо этому преподавателю по тому же учебному вопросу. '
                'Связь именно с твоей просьбой и получение преподавателем пока не подтверждены')
    if any(c.status=='possible' for c in checks):
        return POSSIBLE
    parts=[]
    if checked:
        parts.append('За последние 30 дней совпадений по этому вопросу не нашлось в проверенных ящиках: '+', '.join(checked)+'.')
    if unavailable:
        parts.append('Полностью проверить отправленные письма не получилось в следующих ящиках: '+', '.join(unavailable)+'.')
    return ' '.join(parts)


def preview(row):
    if row['check_sent']==3:
        return row['question']+'\n\n'+INCOMPLETE
    return (f"Напишу преподавателю {row['name']} ({row['department']}) с вопросом:\n«{row['question']}»\n\n"
            'Если всё верно, напиши «Отправить преподавателю». Можно отменить словом «Назад».')


def schedule_names(key,subject):
    from group_timetable import teachers_for
    return teachers_for(key,subject)


def lookup_timetable(directory, names):
    """Expand printed initials against the official directory; preserve ambiguity."""
    found=[]
    for value in names[:5]:
        tokens=re.findall(r'[А-ЯЁа-яё]+(?:-[А-ЯЁа-яё]+)?',value)
        if not 1<=len(tokens)<=3:continue
        if len(tokens[0])==1:
            tokens=tokens[-1:]+tokens[:-1]
        if len(tokens[0])==1:continue
        query=' '.join(tokens) if all(len(t)>1 for t in tokens) else tokens[0]
        for teacher in directory.lookup(query):
            actual=teacher.full_name.casefold().replace('ё','е').split()
            expected=[t.casefold().replace('ё','е') for t in tokens]
            if len(actual)>=len(expected) and all(
                    a.startswith(e) if len(e)==1 else a==e for a,e in zip(actual,expected)):
                if teacher not in found:found.append(teacher)
    return found


class TeacherCorrespondence:
    def __init__(self, directory, mailbox, *, cases=None, access=teacher_access, teachers_for=schedule_names):
        self.directory=directory
        self.mailbox=mailbox
        self.cases=cases or TeacherCases()
        self.access=access
        self.teachers_for=teachers_for
        self.poll_lock=asyncio.Lock()

    def eligible(self, key):
        return os.getenv('SECRETARY_TEACHER_MAIL')=='1' and self.access(key)

    async def intake(self,key,event,text,current,*,history=()):
        response=await self._intake(key,event,text,current,history)
        if not response or not current():return response
        draft=self.cases.latest(key,draft=True)
        if draft is None or draft['state']!='confirm' or draft['check_sent']!=1:
            return response
        older=self.cases.related(key,email=draft['email'],question=draft['question'])
        if older:
            if self.cases.transition(draft,'confirm','existing',related_id=older['id']):
                return status_text(older)
            return ''
        if not self.cases.admit_scan(draft,event):
            return 'Сегодня уже было несколько проверок отправленных. Можно уточнить статус своего обращения здесь или проверить ещё раз завтра'
        try:
            checks=await self.mailbox.check_manual_sent(teacher_email=draft['email'],question=draft['question'])
        except (OSError,ValueError,TimeoutError):
            checks=[]
        if not current() or not self.eligible(key):return ''
        outcome=('manual_match' if any(c.status=='matched' for c in checks) else
                 'manual_possible' if any(c.status=='possible' for c in checks) else
                 'confirm' if checks and all(c.status=='no_match' for c in checks) else 'incomplete')
        if not self.cases.finish_scan(draft,outcome):
            return ''
        summary=_check_result(checks) or 'Сейчас полностью проверить отправленные не получилось.'
        if outcome=='incomplete':
            return summary+'\n\n'+preview(dict(draft,check_sent=3))
        return summary+('\n\n'+preview(draft) if outcome=='confirm' else '')

    async def _intake(self, key, event, text, current, history):
        # Return None for unrelated conversation, '' for an already consumed action.
        text=text.strip()
        simple=text.casefold().strip(' .!?')
        start=START.match(text)
        personal=PERSONAL.match(text)
        checking=SENT_QUESTION.match(text)
        if not current() or not self.eligible(key):
            return None
        draft=self.cases.latest(key,draft=True)
        if not (start or personal or checking or draft or simple in STATUS or simple==CONFIRM):
            return None
        if self.cases.seen(key,event):
            return ''
        if simple in STATUS:
            return status_text(self.cases.latest(key))
        if simple in CANCEL and draft:
            self.cases.transition(draft,draft['state'],'cancelled',event=event)
            return 'Обращение отменено. Письмо не отправлялось'
        if not draft:
            if simple==CONFIRM:
                return status_text(self.cases.latest(key))
            if checking:
                question=_lookup_question(text,history)
                names=set(_lookup_names(text))
                if not names and re.search(r'\b(?:ему|ей)\b',text,re.I):
                    names={candidate for role,words in history if role in {'human','owner'}
                           for candidate in _lookup_names(words)}
                ambiguous=len(names)>1
                name=next(iter(names)) if len(names)==1 else ''
                if ambiguous:
                    # A historical topic alone cannot disambiguate two named people.
                    question=_lookup_question(text,())
                # A status belongs to the originating student. Only reuse it for
                # a pronoun or fully matching topic; an explicit new teacher is resolved first.
                bare=bool(re.fullmatch(r'.*?\b(?:ему|ей|преподавателю|преподу|писал|написал)(?: ли)?[?!. ]*',text,re.I))
                prior=self.cases.related(key,question=_lookup_question(text,())) if not names and bare else None
                if prior and (not question or question==prior['question']):return status_text(prior)
                if not self.directory.ready:return BLOCKED
                draft=self.cases.start(key,event,question,check_sent=True)
                if draft is None:return 'Сегодня было много обращений. Проверь статус ранее созданного вопроса'
                if ambiguous:
                    return 'О каком преподавателе речь? Напиши фамилию'
                if name:
                    return await self._pick_teacher(draft,None,name,current,lookup_event=event)
                try:names=self.teachers_for(key,question or text)
                except (ValueError,OSError):names=()
                if names and self.cases.admit_lookup(draft,event):
                    try: found=await asyncio.to_thread(lookup_timetable,self.directory,names)
                    except (ValueError,OSError):found=[]
                    if not current():return ''
                    if found and len(found)<=5:return self._set_candidates(draft,None,found)
                return 'Как фамилия преподавателя? '+('' if question else 'И какой учебный вопрос нужно найти в отправленных?')
            q=text[start.end():].strip(' :,—-') if start else text
            topic_and_query=re.match(r'^по\s+[^:?.!]{2,65}[:?.!]\s*(.+)$',q,re.I)
            question=question_text(topic_and_query[1] if topic_and_query else q)
            if q and not question and (re.search(r'\b(?:когда|кто|зачем|сколько|что|почему)\b',q,re.I)
                                        or PRIVATE.search(q) or BAD_CHANNEL.search(q)):
                return UNRELATED
            if not self.directory.ready:return BLOCKED
            draft=self.cases.start(key,event,question)
            if not draft:return 'Сейчас создать ещё одно обращение не получается. Попробуй позже'
            # The schedule resolver applies its own group membership and semester/date filters.
            try:names=self.teachers_for(key,text)
            except (ValueError,OSError):names=()
            if names:
                if not self.cases.admit_lookup(draft,event):return 'Сегодня было много запросов к справочнику. Попробуй завтра'
                from teacher_directory import TeacherDirectoryUnavailable
                try:found=await asyncio.to_thread(lookup_timetable,self.directory,names)
                except TeacherDirectoryUnavailable:found=[]
                if not current():return ''
                if found and len(found)<=5:return self._set_candidates(draft,None,found)
            return ASK_TEACHER
        if not self.directory.ready:return BLOCKED
        if (draft['state']=='confirm' and draft['check_sent']==3
                and simple in {CONFIRM,RECHECK.casefold()}):
            if simple==CONFIRM:
                return preview(draft)
            if not self.cases.transition(draft,'confirm','confirm',check_sent=1,event=event):
                return ''
            return INCOMPLETE
        if simple==CONFIRM and draft['state']=='confirm':
            if draft['check_sent']==1:return preview(draft)
            if not self.mailbox.ready:
                return 'Вопрос подготовлен. Почта Виктора пока не может отправить письмо. Когда он её подключит, отправку можно будет подтвердить снова'
            return await self._dispatch(key,draft,event,current)
        if simple in {'изменить преподавателя','другой преподаватель'}:
            self.cases.transition(draft,draft['state'],'teacher',event=event,
                                   name='',email='',source_url='',department='',choices='',
                                   check_sent=int(bool(draft['check_sent'])))
            return ASK_TEACHER
        if draft['state']=='teacher':
            name_and_topic=re.fullmatch(r'([А-ЯЁа-яё-]{2,}(?: [А-ЯЁа-яё-]{2,}){0,2})[.,!:]\s+(.+)',text)
            if name_and_topic and (q:=question_text(name_and_topic[2])):
                if not self.cases.transition(draft,'teacher','teacher',question=q):return ''
                return await self._pick_teacher(dict(draft,question=q),event,name_and_topic[1],current)
            if not draft['question'] and question_text(text):
                self.cases.transition(draft,'teacher','teacher',event=event,question=question_text(text))
                return ASK_TEACHER
            return await self._pick_teacher(draft,event,text,current)
        q=question_text(text)
        if q and draft['state'] in {'question','confirm'}:
            if self.cases.transition(draft,draft['state'],'confirm',event=event,question=q,
                                     check_sent=int(bool(draft['check_sent']))):
                return preview(dict(draft,question=q))
            return ''
        if draft['state']=='confirm':
            return preview(draft) if start else None
        if not q and (ACADEMIC.search(text) or start):return ASK_QUESTION
        return None

    async def _pick_teacher(self, row, event, text, current, *,lookup_event=None):
        from teacher_directory import Teacher
        if row['choices'] and re.fullmatch('[1-5]',text):
            choices=json.loads(row['choices'])
            i=int(text)-1
            if i>=len(choices):return 'Выбери номер из предложенного списка'
            selected=Teacher(**choices[i])
        else:
            if len(text)>90 or not NAME.fullmatch(text) or START.match(text):
                return ASK_TEACHER if START.match(text) else None
            if not self.cases.admit_lookup(row,lookup_event if lookup_event is not None else event):return 'Сегодня было много запросов к справочнику. Попробуй завтра'
            from teacher_directory import TeacherDirectoryUnavailable
            try:
                found=await asyncio.to_thread(self.directory.lookup,text)
                if not found and row['check_sent'] and re.fullmatch(r'[А-ЯЁа-яё-]{3,60}',text):
                    # Only a real official match is selectable after normalizing a dative surname.
                    candidate=re.sub(r'((?:ов|ев|ин|ын))у$',r'\1',text,flags=re.I)
                    candidate=re.sub(r'([сц]к)ому$',r'\1ий',candidate,flags=re.I)
                    candidate=re.sub(r'((?:ов|ев|ин))ой$',r'\1а',candidate,flags=re.I)
                    if candidate!=text and current():
                        found=await asyncio.to_thread(self.directory.lookup,candidate)
            except TeacherDirectoryUnavailable as error:
                return ('Уточни полное имя преподавателя' if str(error)=='full_name_required'
                        else 'Не удалось проверить адрес в справочнике. Письмо пока не отправлено')
            if not current():return ''
            if not found:return 'В официальном справочнике совпадений нет. Уточни полное имя преподавателя'
            if len(found)>5:return 'В справочнике несколько преподавателей с такой фамилией. Как имя и отчество?'
            return self._set_candidates(row,event,found)
        if not current():return ''
        return self._set_candidates(row,event,[selected])

    def _set_candidates(self,row,event,found):
        if len(found)>1:
            items=[{k:getattr(x,k) for k in ('full_name','department','email','source_url')} for x in found]
            if not self.cases.transition(row,'teacher','teacher',event=event,choices=json.dumps(items,ensure_ascii=False)):
                return ''
            return 'Кого именно ты имеешь в виду?\n'+'\n'.join(
                f'{i}. {p.full_name} — {p.department}' for i,p in enumerate(found,1))
        selected=found[0]
        if row['check_sent'] and not row['question']:
            prior=self.cases.related(DialogKey(row['owner'],row['connection'],row['peer']),email=selected.email)
            if prior:
                if self.cases.transition(row,'teacher','existing',event=event,related_id=prior['id']):
                    return status_text(prior)
                return ''
        to_state='confirm' if row['question'] else 'question'
        if not self.cases.transition(row,'teacher',to_state,event=event,name=selected.full_name,
                department=selected.department,email=selected.email,source_url=selected.source_url,choices=''):
            return ''
        return (preview(dict(row,name=selected.full_name,department=selected.department)) if row['question'] else
                f'Нашёл преподавателя: {selected.full_name}. '+ASK_QUESTION)

    async def _dispatch(self,key,row,event,current):
        from teacher_directory import Teacher
        from teacher_gmail import TeacherMailUnavailable
        if not row['question'] or question_text(row['question']) != row['question']:
            self.cases.transition(row,'confirm','question',event=event,question='')
            return ASK_QUESTION
        if not self.cases.admit_lookup(row,event):return 'Проверь статус обращения. Дополнительный запрос в справочник пока недоступен'
        pinned=Teacher(full_name=row['name'],department=row['department'],email=row['email'],source_url=row['source_url'])
        if not await asyncio.to_thread(self.directory.verify,pinned):
            if current():
                self.cases.transition(row,'confirm','teacher',event=event,name='',email='',source_url='',department='',choices='')
                return 'Контакт в справочнике изменился. Уточни фамилию преподавателя ещё раз'
            return ''
        if not current() or not self.eligible(key):return ''
        if not self.cases.transition(row,'confirm','dispatch',event=event):
            return 'Письмо повторно не отправляю. Проверь статус ранее созданного обращения'
        try:
            sent=await self.mailbox.send(teacher_email=row['email'],subject='Вопрос студента по учёбе',
                 body=compose_mail(row['name'],row['question']),request_id=row['id'],
                 guard=lambda:bool(current() and self.eligible(key)))
        except TeacherMailUnavailable:
            self.cases.transition(row,'dispatch','cancelled')
            return 'Письмо не отправлено: сейчас недоступна отправка с почты Виктора' if current() else ''
        except Exception:
            self.cases.transition(row,'dispatch','uncertain')
            return HOLD if current() else ''
        # An accepted POST can precede indexing in SENT. Keep its immutable IDs
        # for reconciliation, without issuing another POST or claiming delivery.
        ok=self.cases.transition(row,'dispatch','uncertain',gmail_id=sent.message_id,thread_id=sent.thread_id,rfc_id=sent.rfc_id)
        if not ok or not current():return HOLD if current() else ''
        try:
            proof=await self.mailbox.find_sent(request_id=row['id'],teacher_email=row['email'])
        except Exception:
            proof=None
        if not current() or not self.eligible(key):return ''
        if (not proof or proof.message_id!=sent.message_id or proof.thread_id!=sent.thread_id
                or not self.cases.transition(row,'uncertain','waiting',rfc_id=proof.rfc_id,sent_verified=1)):
            return HOLD
        return receipt(row)
