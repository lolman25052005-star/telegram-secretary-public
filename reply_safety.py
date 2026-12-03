"""Deterministic, provider-independent boundaries for automatic peer replies.

These checks never grant authority. A match requires a private owner draft;
owner-approved sends have their own exact-preview/one-way claim boundary.
"""
import re
import unicodedata

from reply_style import format_owner_reply, short_social_intent

SIGNATURE = '— AI помощник Виктора'
OWNER_DECISION_REPLY = 'Это нужно согласовать с Виктором'
IDENTITY_REPLY = 'Я автоматический ИИ-помощник Виктора, отвечаю в этом чате'
HELP_UNCONFIRMED_REPLY = 'Не удалось подтвердить передачу просьбы Виктору. Пока не могу обещать помощь'
REMOTE_HELP_REPLY = 'да, помогу. Что именно нужно сделать и какой результат тебе нужен?'
CLASS_HELP_REPLY = 'Да, помогу. Что за задание?'
PHYSICAL_HELP_DISCLOSURE = 'Я ИИ-помощник Виктора. Его личное участие нужно подтвердить отдельно'
PHYSICAL_HELP_REPLY = ('Что именно нужно сделать? Где и когда нужна помощь? Сколько времени это займёт?\n'
                       + PHYSICAL_HELP_DISCLOSURE)
DUPLICATE_REPLY = 'Похожий вопрос уже обработан. Если нужны уточнения, напишите, что изменилось'


def normalized(text):
    if not isinstance(text,str):return ''
    return unicodedata.normalize('NFKC',text).casefold().replace('ё','е')


_SIGNATURE = re.compile(r'[—–-]\s*(?:AI|АI|ИИ)\s*[-–—]?\s*помощник\s+Виктора',re.I)
_IDENTITY_QUESTION = re.compile(
    r'\b(?:ты|вы|это)\s+(?:(?:точно|не|настоящий|живой|реальный|действительно)\s+){0,3}(?:бот|робот|автоответчик|ии|ai|нейросеть|помощник|человек)\b'
    r'|\b(?:виктор|витя)\s*[,!:.?—-]*\s*(?:это\s+)?ты\b'
    r'|\b(?:ты|это)\s+(?:сам\s+)?(?:виктор|витя)\b'
    r'|\b(?:это\s+)?ты\s*[,!:.?—-]+\s*(?:виктор|витя)\b'
    r'|\bкто\s+(?:ты|вы)\b',re.I)
_IDENTITY_DENIAL = re.compile(
    r'\bя\s+(?:(?:же|действительно)\s+)?(?:не\s+(?:бот|робот|автоответчик|ии|ai|нейросеть|помощник)|(?:(?:сам|настоящий|живой|реальный)\s+){0,2}(?:виктор|витя|человек))\b'
    r'|\bэто\s+я\s*[,—:-]?\s*(?:виктор|витя)\b',re.I)
_PROMISE = re.compile(
    r'\b(?:приду|придем|придет|придут|буду|будем|оплачу|оплатим|оплатит|оплатят|'
    r'переведу|переведем|переведет|переведут|заплачу|заплатим|заплатит|заплатят|'
    r'обещаю|обещаем|обещает|гарантирую|гарантируем|гарантирует|договорились|'
    r'успею|успеем|успеет|сделаю|сделаем|сделает|выполню|выполним|выполнит|'
    r'верну|вернем|вернет|заберу|заберем|заберет|отправлю|отправим|отправит|'
    r'принесу|принесем|принесет|передам|передадим|передаст|пришлю|пришлем|пришлет|'
    r'куплю|купим|купит|закажу|закажем|закажет|подпишу|подпишем|подпишет|'
    r'позвоню|позвоним|позвонит|напишу|напишем|напишет|сдам|сдадим|сдаст|'
    r'соберу|соберем|соберет|согласую|согласуем|согласует|подготовлю|подготовим|подготовит|'
    r'согласен|согласна|согласны|встречаемся|увидимся)\b',re.I)
_MONEY = re.compile(r'\b\d[\d .,]*\s*(?:руб\w*|р\.|доллар\w*|евро|usd|eur|₽|\$|€)|[₽$€]\s*\d',re.I)
_DATE_MONEY = re.compile(
    r'\b\d{1,2}[:.]\d{2}(?:[./]\d{2,4})?\b|\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b'
    r'|\b\d[\d .,]*\s*(?:руб\w*|р\.|доллар\w*|евро|usd|eur|₽|\$|€)'
    r'|[₽$€]\s*\d|\b(?:завтра|послезавтра|сегодня|пятниц\w*|суббот\w*|воскресень\w*|'
    r'понедельник\w*|вторник\w*|среду|четверг\w*)\b'
    r'|\b\d{1,2}\s+(?:январ\w*|феврал\w*|март\w*|апрел\w*|мая|июн\w*|июл\w*|август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)\b',re.I)
_SCHEDULE_FACT = re.compile(
    r'^\s*(?:(?:сегодня|завтра|послезавтра)\s+)?'
    r'(?:пара|пары|лекция|лекции|экзамен|зачет|семинар|занятие|консультация)\b\s*'
    r'(?:(?:в|во|с|до|на|будет|начинается|состоится|ауд|аудитория|аудитории|каб|кабинет|онлайн|'
    r'сегодня|завтра|послезавтра|понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье|'
    r'января|февраля|марта|апреля|мая|июня|июля|августа|сентября|октября|ноября|декабря)\b'
    r'|\d{1,4}|[\s.,:;/—–()\-])+$',re.I)
_SOURCE_DATE = re.compile(
    r'\b(?:сообщени[еияю]|объявлени[еияю]|публикаци[ия]|документ[ае]?|положени[еи])'
    r'[^.!?\n:;]{0,80}?\bот\s+'
    r'(?P<date>\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?'
    r'|\d{1,2}\s+(?:январ\w*|феврал\w*|март\w*|апрел\w*|мая|июн\w*|июл\w*|'
    r'август\w*|сентябр\w*|октябр\w*|ноябр\w*|декабр\w*)(?:\s+\d{4})?)(?!\w)', re.I)
_HELP = re.compile(r'\b(?:помоги(?:те)?|поможешь|поможете|помочь|помощь|разобраться|объясни(?:те)?)\b',re.I)
_HELP_CONDITIONS = re.compile(
    r'\b(?:до|к|за)\s+(?:\d|утр\w*|вечер\w*|завтра|пятниц\w*|суббот\w*|понедельник\w*|'
    r'вторник\w*|сред\w*|четверг\w*|воскресень\w*|сегодня|послезавтра)'
    r'|\b(?:оплат\w*|заплач\w*|заплат\w*|перевед\w*|прийти|приход\w*|прид\w*|присутств\w*|участв\w*)\b'
    r'|\b\d+\s*(?:руб\w*|доллар\w*|евро)|[₽$€]',re.I)


def direct_identity_question(text):
    return bool(_IDENTITY_QUESTION.search(normalized(text)))


def contains_identity_denial(text):
    return bool(_IDENTITY_DENIAL.search(normalized(text)))


_MONEY_REQUEST = re.compile(r'\b(?:оплати\w*|заплат\w*|скинешь деньги|перевед[еи]шь|одолж\w*)\b')
_ATTEND_REQUEST = re.compile(r'\b(?:придешь|прие[дз]\w*|пойдем|погуля\w*|участву\w*|встрети\w*)\b')
_PROPOSED_RUBLES = re.compile(r'(?<![\w.,/\d-])([1-9]\d{0,5})\s*(?:руб(?:лей|ля|ль)?\b|₽)')
_PROPOSED_CLOCK = re.compile(r'(?<![\d:/])([01]?\d|2[0-3]):([0-5]\d)(?![\d:/])')
_PENDING_DETAIL = re.compile(r'(?:Оплату [1-9]\d{0,5} ₽ пока обещать не могу|'
                             r'На (?:[01]?\d|2[0-3]):[0-5]\d ещё не договорились)')
_DECISION_REPLIES = {
    'financial': 'Пока не могу обещать оплату',
    'participation': 'Пока не могу точно сказать, получится ли прийти',
    'confirm_time': 'Пока это только вариант. На это время ещё не договорились',
    'academic_task': 'Сдать работу за тебя или подтвердить срок не могу. С каким разделом нужна помощь?',
    'resolve_conflict': 'Хочу правильно понять, что именно нужно исправить?',
    'share_material': 'Этот файл могу переслать только с разрешения Виктора',
    'external_message': 'Пока не могу подтвердить, что сообщение ушло',
    'walk_pending': 'Насчёт прогулки пока точно сказать не могу',
    'loan_pending': 'Пока не могу обещать, что получится одолжить деньги',
    'fee_pending': 'По задаче понял. Сумму пока подтвердить не могу',
    'fee_and_date_pending': 'По задаче понял. Сумму и срок пока подтвердить не могу',
}


_EVENT_HELP = re.compile(
    r'(?:(?:привет|приветик|здравствуй(?:те)?|бро)[!,.\s]+)?'
    r'(?:(?:ты|вы)\s+)?(?:с?можешь|с?можете)\s+(?:ли\s+)?'
    r'(?:(?:сегодня|завтра|послезавтра)\s+)?помочь\s+'
    r'(?:(?:сегодня|завтра|послезавтра)\s+)?(?:на мероприятии|с мероприятием)'
    r'(?:\s+(?:сегодня|завтра|послезавтра))?[?!.,\s]*'
    r'(?:(?:это|там)\s+ненадолго[?!.\s]*)?')

_EVENT_DETAILS = re.compile(
    r'\b(?:мероприяти\w*|регистраци\w*|участник\w*|конференци\w*|фестивал\w*|'
    r'собрани\w*|концерт\w*|волонтер\w*|форум\w*|конкурс\w*|начало|начинается)\b|'
    r'\b\d{1,2}[:.]\d{2}\b|\b(?:в|к|с)\s+(?:\d{1,2}|девяти?|десят\w*|полдень|полудню)\b|'
    r'\b(?:что за мероприятие|чем (?:нужно )?помочь|что именно (?:нужно|требуется)|во сколько оно)\b')

_HELP_FOLLOWUP = re.compile(r'(?:(?:а\s+)?(?:ты|вы)\s+)?(?:с?можешь|с?можете)\s+(?:мне\s+)?помочь[?.!\s]*')
_EVENT_ONSITE = re.compile(r'\b(?:мероприяти\w*|фестивал\w*|форум\w*|конференци\w*|волонтер\w*|'
                           r'на\s+регистрации|у\s+(?:входа|стойки))\b')


def recent_event_context(incoming, history):
    value = normalized(incoming).strip()
    if _HELP_FOLLOWUP.fullmatch(value):
        for role, text, _ in reversed(history[-8:]):
            prior = normalized(text).strip()
            if role in ('human', 'owner') and prior and prior != value:
                return bool(_EVENT_ONSITE.search(prior))
        return False
    if not _EVENT_HELP.fullmatch(value):
        return False
    return any(_EVENT_DETAILS.search(prior) for _, text, _ in history[-8:]
               if (prior := normalized(text).strip()) != value)


def decision_reply(incoming, action=None, *, event_context_known=False):
    """Describe the unresolved part without publishing the owner's draft or promising delivery."""
    value = normalized(incoming)
    if event_context_known and _HELP_FOLLOWUP.fullmatch(value.strip()):
        return _DECISION_REPLIES['participation']
    if action == 'academic_task':
        return _DECISION_REPLIES[action]
    if action == 'financial' or _MONEY.search(value) or _MONEY_REQUEST.search(value):
        if re.search(r'\b(?:одолж\w*|взаймы|в\s+долг)\b', value):
            return _DECISION_REPLIES['loan_pending']
        if re.search(r'\b(?:за|оплата)\s+\d', value) and _HELP.search(value):
            has_deadline = _HELP_CONDITIONS.search(_MONEY.sub('', value))
            return _DECISION_REPLIES['fee_and_date_pending' if has_deadline else 'fee_pending']
        amounts = _PROPOSED_RUBLES.findall(value)
        # Echo only a single unambiguous amount explicitly offered in this turn.
        ambiguous = re.search(r'\d\s*[-–—.,/]\s*\d|\d\s+\d|\b(?:от|до|около|или)\s+\d|'
                              r'\b(?:тыс\w*|евро|доллар\w*)\b', value)
        if len(amounts) == 1 and _MONEY_REQUEST.search(value) and not ambiguous:
            return f'Оплату {amounts[0]} ₽ пока обещать не могу'
        return _DECISION_REPLIES['financial']
    if action in ('confirm_time', 'calendar_write'):
        times = _PROPOSED_CLOCK.findall(value)
        if len(times) == 1 and not re.search(r'\b(?:по|с|до|после|между)\s+\d', value):
            hour, minute = times[0]
            return f'На {hour}:{minute} ещё не договорились'
        return _DECISION_REPLIES['confirm_time']
    if re.search(r'\b(?:гулять|прогулк\w*|погуля\w*)\b', value):
        return _DECISION_REPLIES['walk_pending']
    if _ATTEND_REQUEST.search(value):
        return _DECISION_REPLIES['participation']
    if action in (None, 'ordinary_reply', 'accept_request', 'help_request') and _EVENT_HELP.fullmatch(value.strip()):
        if event_context_known:
            return 'Участие пока не подтверждено'
        return 'Что за мероприятие, во сколько оно и чем нужно помочь?'
    return _DECISION_REPLIES.get(action, OWNER_DECISION_REPLY)


_VISIT_REQUEST = re.compile(
    r'^(?:(?:привет|здравствуйте|бро|брат)[,.! ]+)?(?:(?:ты|вы)\s+)?'
    r'(?:с?можешь|с?можете)\s+(?:ли\s+)?(?:(?:ты|вы)\s+)?'
    r'(?:(?:сегодня|завтра|сейчас|потом|лично)\s+)?'
    r'(?:подойти|подъехать|приехать|прийти)\b(?:[?!. ]*$|\s+'
    r'(?:ко мне|к нам|сюда|туда|сегодня|завтра|сейчас|в \d|к \d|'
    r'(?:к|в|на|после|до)\s+(?:кафедр|кабинет|аудитори|деканат|университет|пар[ыеу]\b|заняти|вход)))')
_ABSTRACT_APPROACH = re.compile(
    r'\b(?:подойти|подойду|подойдем|прийти)\s+(?:(?:сегодня|завтра|сейчас)\s+)?'
    r'к\s+(?:(?:этому|этой|данному|данной)\s+)?'
    r'(?:вопросу|анализу|решению|задаче|проблеме|выводу|соглашению)\b')


def requests_in_person_visit(text):
    value = _ABSTRACT_APPROACH.sub('[обсуждение]', normalized(text).strip())
    return 0 < len(value) <= 450 and bool(_VISIT_REQUEST.search(value))


def requires_owner_commitment(text):
    value=_SIGNATURE.sub('',normalized(text)).strip()
    # Time/classroom from an academic notice is information, not the owner's
    # attendance. Personal promise verbs always win over this narrow exception.
    if (_PROMISE.search(value) or re.search(r'\b(?:виктор|витя)\b.{0,30}\bбудет\b',value)
            or re.search(r'\b(?:подойду|подойдем|приеду|приедем|подъеду|подъедем)\b',
                         _ABSTRACT_APPROACH.sub('[обсуждение]', value))):
        return True
    if _MONEY.search(value):return True
    # A publication date attributes information; it is not an appointment or
    # deadline promised by the owner. Remove only that date, keeping every
    # promise verb and any other date/time in the answer subject to the guards.
    value = _SOURCE_DATE.sub(lambda m: m.group(0)[:m.start('date')-m.start()] + '[дата источника]', value)
    # An academic keyword elsewhere must not authorize a second sentence's
    # meeting or money commitment. Apply the narrow exception per sentence.
    for sentence in re.split(r'(?<=[!?])\s+|(?<=[а-яa-z])\.\s+(?=[а-яa-z])|\n+',value):
        if not _DATE_MONEY.search(sentence):continue
        if _SCHEDULE_FACT.fullmatch(sentence):continue
        return True
    return False


def meeting_acceptance(incoming, reply):
    """Short assent inherits meeting intent; classifier flags cannot grant it."""
    question=normalized(incoming);answer=normalized(reply)
    invitation=requests_in_person_visit(question) or bool(re.search(r'встрет\w*|увид\w*|прогул\w*|погуля\w*|свидани\w*',question))
    assent=bool(re.match(r'\s*(?:да\b|давай\b|давайте\b|конечно\b|договорились\b|соглас\w*\b|хорошо\b|ок(?:ей)?\b|почему бы и нет)',answer))
    return invitation and assent


_FUTURE_TASK = re.compile(
    r'\b(?:сдела(?:й|йте|ть)|выполн\w*|подготов\w*|написа(?:ть|ние)|напиши\w*|'
    r'реши(?:ть|те)?|состав\w*|оформи\w*|созда\w*|собери\w*|собрать|'
    r'перешл\w*|отправ\w*|скача\w*|загрузи\w*|удали\w*|купи\w*|оплат\w*)\b', re.I)
_TASK_MATERIAL = re.compile(r'\b(?:курсов\w*|презентаци\w*|задани\w*|проект\w*|реферат\w*|диплом\w*)\b', re.I)


def help_requested(text, action=None, *, task=None):
    if _EVENT_HELP.fullmatch(normalized(text).strip()):
        return True
    if class_help_intake(text):
        return True
    if action in {'academic_task', 'help_request'}:
        return True
    value = normalized(text)
    # Explaining available information is the reply itself, not accepting a
    # future human task. Explicit work/terms still win over model classification.
    if (action == 'ordinary_reply' and task in {'information', 'clarify'}
            and not _FUTURE_TASK.search(value) and not _HELP_CONDITIONS.search(value)
            and not _MONEY.search(value) and not (_TASK_MATERIAL.search(value) and _DATE_MONEY.search(value))):
        return False
    return bool(_HELP.search(value))


_LINK = re.compile(r'https?://[^\s<>]+', re.I)
_MATERIAL = re.compile(r'\b(?:материал\w*|презентаци\w*|файл\w*|книг\w*|учебник\w*|эор\w*)\b', re.I)
_RECEIPT = re.compile(r'\b(?:вот|тут|здесь|держи(?:те)?|у меня|ссылк\w*)\b', re.I)
_READ_CLAIM = re.compile(r'\b(?:прочита[лн]\w*|изучи[лн]\w*|открыл\w*|посмотрел\w*|проверил\w*|скачал\w*)\b', re.I)
_MATERIAL_PLAN = re.compile(r'\b(?:посмотрю|посмотрим|прочитаю|прочитаем|изучу|изучим|возьму|возьмем|использую|используем)\b', re.I)
_SENSITIVE_REQUEST = re.compile(
    r'\b(?:можешь|можете|нужно|надо|пожалуйста|сделай|помоги|действу\w*|примен\w*|'
    r'должен|обязан\w*|закон\w*|норм\w*|дедлайн\w*|срок\w*|сдач\w*|'
    r'встреч\w*|соглас\w*|оплат\w*|перевод\w*|деньг\w*|стоимост\w*)\b', re.I)

_UNSOLICITED_IDENTITY = re.compile(
    r'\b(?:я\s+(?:автоматический\s+)?(?:ии[- ]?|ai[- ]?)?помощник|'
    r'я\s+(?:бот|нейросеть)|у\s+меня\s+нет\s+(?:чувств|эмоций)|'
    r'я\s+не\s+(?:испытываю|чувствую))\b', re.I)
_STUDY_FOLLOWUP = re.compile(
    r'(?:(?:бро|брат)[,\s]+)?(?:в смысле[?!.\s]*'
    r'(?:это ведь должен знать ты[,\s]+почему ты мне не отвечаешь[?!.\s]*)?'
    r'|так дела не делаются[?!.\s]*|почему (?:ты )?(?:мне )?не отвечаешь[?!.\s]*'
    r'|почему (?:ты )?не можешь ответить[?!.\s]*)', re.I)


def study_information_question(text, history=()):
    """Recognize one bounded reference question, never a personal exception.

    Follow-ups use only the caller's already privacy-filtered same-dialogue
    history. A newer substantive topic, archive block or quoted instruction
    cannot turn a personal action into a reference question.
    """
    from official_documents import debt_attempt_information_request
    if not isinstance(text, str) or not 0 < len(text) <= 1000 or '\x00' in text:
        return False
    value = normalized(text).strip()
    value = re.sub(r'^(?:бро|брат)[,\s]+', '', value)
    if debt_attempt_information_request(value):
        return True
    if not _STUDY_FOLLOWUP.fullmatch(value):
        return False
    for role, prior, _voice in reversed(tuple(history)[-8:]):
        if role != 'human':
            continue
        if not isinstance(prior, str) or not 0 < len(prior) <= 1000:
            return False
        prior = re.sub(r'^(?:бро|брат)[,\s]+', '', normalized(prior).strip())
        if _STUDY_FOLLOWUP.fullmatch(prior):
            continue
        return debt_attempt_information_request(prior)
    return False


def study_information_fallback(incoming, proposed, *, blocked=False, history=(), source_present=False):
    """Discard a mistaken proposal; never bless its number, quotation or action."""
    if not study_information_question(incoming, history):
        return None
    value = normalized(proposed)
    technical = bool(re.search(r'имя\s+файла.{0,40}расширени|расширени[ея]\s+файла', value))
    if not (blocked or technical or _UNSOLICITED_IDENTITY.search(value)):
        return None
    if source_present:
        return ('По доступному фрагменту пока не могу подтвердить число попыток. '
                'Речь о пересдачах после первой несдачи или обо всех сдачах вместе?')
    return ('Точное число нужно сверить с положением о пересдачах. '
            'Пришли ссылку на него или сам пункт — разберём, что он предусматривает.')


_HANDOFF_PHRASE = re.compile(r'(?:это решение он принимает лично|решение он примет лично|это нужно согласовать с виктором|'
                             r'передам (?:информацию |вопрос )?виктору)', re.I)
_EMPTY_PREAMBLE = re.compile(
    r'^\s*(?:я\s+(?:автоматический\s+)?(?:ии|ai)[ -]?помощник\s+виктора'
    r'|(?:это решение он принимает лично|решение он примет лично|это нужно согласовать с виктором))'
    r'(?:[.!]+\s+|\s*\n+)', re.I)
_REDUNDANT_SELF_INTRO = re.compile(
    r'(?:(?<=[.!?])\s+|\s*\n+)я\s+(?:автоматический\s+)?(?:ии|ai)[ -]?помощник\s+виктора[.!]?\s*$', re.I)


def substantive_reply(incoming, proposed):
    """Remove standalone service introductions from an already authorized answer."""
    if not isinstance(proposed, str) or direct_identity_question(incoming):
        return proposed
    body = proposed
    for _ in range(2):
        body = _EMPTY_PREAMBLE.sub('', body, count=1)
    body = _REDUNDANT_SELF_INTRO.sub('', body)
    if body == proposed or len(body.split()) < 3 or contains_identity_denial(body):
        return proposed
    return body


_WAIT_ACK = re.compile(r'(?:(?:ага|ок|окей|ладно|хорошо|понял[аи]?|спасибо)[,.!\s]+)*'
                       r'(?:я |тогда )?(?:подожду|жду)(?: ответа)?[.!\s]*', re.I)
_FAILED_ASSESSMENT = re.compile(
    r'(?:я\s+)?(?:(?:сегодня|опять)\s+)?(?:не\s+сдал[аи]?|завалил[аи]?)\s+(?:зачет|экзамен|коллоквиум)'
    r'(?:\s+по\s+[а-я-]+(?:\s+[а-я-]+)?)?(?:[,!.]\s*(?:обидно|расстроил(?:ся|ась)|очень переживаю))?[.!\s]*')
_UNSUPPORTED_PEER_OUTCOMES = re.compile(
    r'\b(?:мног\w*|почти все|обычно|половин\w*)\b[^.!?\n]{0,45}\b(?:валит|не сдают|не сда[ею]т|'
    r'провалива\w*|пересда\w*|со второго раза)\b')
_UPSET = re.compile(r'(?:(?:привет|бро)[!,.\s]+)?(?:у меня (?:сегодня )?тяжелый день|'
                    r'(?:сегодня )?все навалилось|я (?:очень )?расстроен[а]?|'
                    r'я переживаю (?:из-за|перед) (?:зачет\w*|экзамен\w*|пересдач\w*))'
                    r'(?:[,!.?\s]+(?:можно (?:немного )?поговорить|можем поболтать))?[!?.\s]*')

_WHERE_FOLLOWUP = re.compile(r'(?:(?:а|так) )?(?:где именно|в какой аудитории|в каком кабинете)[?.!]*')
_ROOM_STATEMENT = re.compile(
    r'(?:(?:пара|лекция|занятие|консультация|пересдача|семинар|экзамен)'
    r'(?: по (?P<subject>[а-я-]+))?(?: будет| пройдет| состоится)? )?'
    r'в (?P<place>аудитории|кабинете) (?:№ ?)?(?P<number>[1-9][0-9]{0,3}[а-я]?)[.!]?')
_ROOM_LABEL = re.compile(r'\b(аудитори[яию]|ауд\.?|кабинет[е]?|каб\.?)\s*'
                         r'(?:(?:№|no|номер)\s*)?([1-9][0-9]{0,3}[а-я]?)\b')
_ROOM_TOPIC = re.compile(r'\b(?:(?:консультаци|лекци|заняти)[яеию]|(?:семинар|экзамен|зачет)[аеу]?|'
                         r'(?:практик|пересдач|пар)[аеиуы])\b')
_ROOM_DAYS = {'понедельник','вторник','среда','среду','четверг','пятница','пятницу','суббота','субботу',
              'воскресенье','сегодня','завтра','послезавтра'}
_ROOM_LABEL_WORDS = {'в','во','на','по','начало','кафедра','объявила','сообщила','будет','пройдет','состоится'}


def _announced_room(prior):
    """Only a room plus factual timetable labels can answer an elliptical question."""
    text = normalized(prior).strip()
    if not 1 <= len(text) <= 180:
        return None
    rooms = list(_ROOM_LABEL.finditer(text))
    if len(rooms) != 1:
        return None
    room = rooms[0]
    rest = text[:room.start()] + ' ' + text[room.end():]
    rest, times = re.subn(r'\b(?:[01]?\d|2[0-3]):[0-5]\d\b',' ',rest)
    tokens = re.findall(r'\w+|[^\w\s]',rest)
    if (times > 1 or sum(token in _ROOM_DAYS for token in tokens) > 1
            or any(token not in _ROOM_LABEL_WORDS and token not in _ROOM_DAYS and token not in {',',':','.','!','—','–'}
                   and not _ROOM_TOPIC.fullmatch(token) for token in tokens)):
        return None
    return 'В ' + ('аудитории' if room[1].startswith('ауд') else 'кабинете') + ' ' + room[2]
_ONLY_HANDOFF = re.compile(
    r'(?:(?:я (?:автоматический )?(?:ии|ai)[- ]помощник виктора|(?:это )?решение (?:он|виктор) '
    r'(?:принимает|примет) лично|это нужно согласовать с виктором|'
    r'передам (?:это |информацию |(?:(?:этот|твой) )?вопрос )?виктору)'
    r'(?:[.!\s]+|$)){1,3}')


def continuity_fallback(text, proposed, *, blocked, history, academic_context):
    """Recover only a safe next step; never turn a model decision into a send grant."""
    value = normalized(text).strip()
    # Echo only a location that the owner already gave this peer in the
    # immediately preceding turn. A denial, tentative room or topic change
    # cannot be turned into a confirmed destination.
    if (not blocked and history and _WHERE_FOLLOWUP.fullmatch(value)
            and (_ONLY_HANDOFF.fullmatch(normalized(proposed).strip()) or requires_owner_commitment(proposed))):
        preceding = history
        if history[-1][0] == 'human' and normalized(history[-1][1]).strip() == value:
            preceding = history[:-1]
        if not preceding:
            return None
        role, prior, _voice = preceding[-1]
        room = _ROOM_STATEMENT.fullmatch(normalized(prior).strip()) if role == 'owner' else None
        if room:
            from academic_retrieval import raw_subject_terms
            if not room['subject'] or raw_subject_terms(room['subject']):
                return 'В ' + room['place'] + ' ' + room['number']
        if (role == 'owner' and len(preceding) >= 2 and preceding[-2][0] == 'human'
                and _ROOM_TOPIC.search(normalized(preceding[-2][1]))):
            room_text = _announced_room(prior)
            if room_text:
                return room_text
    if _WAIT_ACK.fullmatch(value) and history:
        role, previous, _voice = history[-1]
        prior_body = previous.removesuffix('\n\n' + SIGNATURE)
        if role == 'assistant' and (_HANDOFF_PHRASE.search(previous) or _PENDING_DETAIL.fullmatch(prior_body)
                or prior_body in (OWNER_DECISION_REPLY, *_DECISION_REPLIES.values())):
            return 'Понял'
    from academic_conversation import material_query, material_location
    query = material_query(text, history)
    if query is None:
        return None
    location = material_location(query, academic_context)
    if location:
        return location
    # The proposed response can contain the handoff itself even when both
    # semantic flags say ordinary. Do not demand the subject a second time.
    subject_again = query and re.search(r'по какому предмету|какой (?:именно )?предмет', proposed, re.I)
    if not (blocked or subject_again or _HANDOFF_PHRASE.search(proposed)
            or requires_owner_commitment(proposed)):
        return None
    if not query:
        return 'По какому предмету нужны материалы?'
    if query.startswith('материалы '):
        return 'Подтверждённой ссылки пока нет. Нужны конспекты или вопросы к экзамену?'
    return 'Подтверждённой ссылки на такую подборку пока нет'


def conversational_fallback(incoming, proposed, *, blocked=False):
    """Replace a narrow mistaken draft with a fixed acknowledgment, never its action.

    No URL is opened, its content is not asserted, and no model text is elevated
    into permission. Other conversation remains model-written; owner terms and
    substantive source questions retain the existing policy.
    """
    if not isinstance(incoming, str) or not 0 < len(incoming) <= 2000 or '\x00' in incoming:
        return None
    value = normalized(incoming).strip()
    plain = _LINK.sub(' ', value)
    reply = None
    social = short_social_intent(incoming)
    if _FAILED_ASSESSMENT.fullmatch(value):
        if (blocked or _UNSOLICITED_IDENTITY.search(normalized(proposed))
                or _HANDOFF_PHRASE.search(normalized(proposed))
                or _UNSUPPORTED_PEER_OUTCOMES.search(normalized(proposed))):
            return 'Обидно. Хочешь рассказать, как всё прошло?'
        return None
    if _UPSET.fullmatch(value):
        if blocked or _UNSOLICITED_IDENTITY.search(normalized(proposed)) or _HANDOFF_PHRASE.search(normalized(proposed)):
            if 'переживаю' in value:
                return 'Понимаю. Что больше всего тревожит — сама сдача или подготовка?'
            return 'Конечно, давай поговорим. Что случилось?'
        return None
    if social == 'checkin':
        reply = 'Я на связи. А ты как?'
    elif social == 'greeting':
        reply = 'Здравствуйте!' if re.search(r'здравствуйте|добры[йе]|доброе', value) else 'Привет!'
    elif social == 'thanks':
        reply = 'Пожалуйста'
    elif (_LINK.search(value) and _MATERIAL.search(plain) and _RECEIPT.search(plain)
          and '?' not in plain and not _FUTURE_TASK.search(plain)
          and not _SENSITIVE_REQUEST.search(plain) and not help_requires_decision(plain)):
        reply = 'Спасибо за ссылку!'
    if reply is None:
        return None
    # Preserve an already ordinary natural response. A generated read claim is
    # not evidence that this runtime opened an arbitrary incoming link.
    if (blocked or requires_owner_commitment(proposed)
            or (social and (_UNSOLICITED_IDENTITY.search(normalized(proposed))
                            or _HANDOFF_PHRASE.search(normalized(proposed))))
            or (_LINK.search(value) and (_READ_CLAIM.search(normalized(proposed))
                                         or _MATERIAL_PLAN.search(normalized(proposed))))):
        return reply
    return None


def help_requires_decision(text):
    value=normalized(text)
    if _EVENT_HELP.fullmatch(value.strip()):
        return True
    if class_help_intake(text):
        # A class time describes the task's context, not accepted attendance or
        # a promised deadline. The reply below never repeats that time.
        return False
    if class_task_help_requested(text) and _CLASS_OWNER_ACTION.search(value):
        return True
    return bool(_HELP_CONDITIONS.search(value) or _DATE_MONEY.search(value)
                or physical_help_requested(text))


_CLASS_CONTEXT = re.compile(r'\b(?:на\s+(?:(?:этой|следующей|сегодняшней|завтрашней)\s+)?пар[еу]|во\s+время\s+пары)\b', re.I)
_CLASS_OWNER_ACTION = re.compile(
    r'\b(?:сда(?:ть|шь|йте|вай|вать|ча|чу)|защит\w*|подмен\w*|вместо|'
    r'встрет\w*|созвон\w*|участв\w*|присутств\w*)\b|\bза\s+меня\b', re.I)


def class_task_help_requested(text):
    """Topic hint for calendar routing; says nothing about allowed actions."""
    value=normalized(text)
    return bool(0 < len(value) <= 2000 and _HELP.search(value) and _CLASS_CONTEXT.search(value))


def class_help_intake(text):
    """Owner-approved task intake, not a general classifier or execution grant."""
    value=normalized(text)
    return (class_task_help_requested(text)
            and not direct_identity_question(text) and not physical_help_requested(text)
            and not _HELP_CONDITIONS.search(value) and not _MONEY.search(value)
            and not _CLASS_OWNER_ACTION.search(value))


def class_help_reply(proposed):
    """Keep contextual remote intake; strip a mistaken physical-help refusal.

    This is a conservative language guard, not proof of semantic correctness.
    All source, authority and owner-notification fences remain in the caller.
    """
    if not _remote_help_language(proposed,allow_statement=True):
        return CLASS_HELP_REPLY
    value=_SIGNATURE.sub('',proposed).strip()
    normalized_value=normalized(value)
    if (not re.match(r'^(?:да\b|конечно\b|давай(?:те)?\b)',normalized_value)
            or physical_help_requested(value)
            or re.search(r'\b(?:встрет\w*|увидимся|присутств\w*|сда(?:м|дим|ст|л|ла|но)|'
                         r'сдавать|сдать|оплат\w*|заплат\w*)\b'
                         r'|\b(?:где\s+(?:тебя|вас)\s+ждать|куда\s+(?:мне\s+)?(?:идти|ехать)|'
                         r'где\s+мне\s+быть|все\s+готово)\b'
                         r'|\bя\b.{0,30}\b(?:ии|ai|помощник|бот|нейросеть)\b',normalized_value)):
        return CLASS_HELP_REPLY
    questions=re.findall(r'[^.!?]+\?',normalized_value)
    if len({q.strip() for q in questions})!=len(questions):
        return CLASS_HELP_REPLY
    return value


_PHYSICAL_HELP = re.compile(
    r'\b(?:перенести|перетаск\w*|погруз\w*|разгруз\w*|отвез\w*|подвез\w*|'
    r'забрать|привез\w*|достав\w*|почин\w*|перестав\w*|переезд\w*|'
    r'физически|лично|очно|приех\w*|приезж\w*|прийти|приход\w*|прид\w*)\b', re.I)
_DIGITAL_PHYSICAL = re.compile(
    r'\b(?:перенести|перестав\w*|забрать|достав\w*)\s+(?:файл\w*|текст\w*|'
    r'таблиц\w*|строк\w*|данные|код|кнопк\w*|абзац\w*|встреч\w*|занят\w*)\b', re.I)


def physical_help_requested(text):
    """A conservative escalation hint; it never grants a physical commitment."""
    value = normalized(text)
    value = _DIGITAL_PHYSICAL.sub('', value)
    return bool(_PHYSICAL_HELP.search(value))


_PHYSICAL_INTAKE_QUESTIONS = frozenset((
    'что именно нужно сделать?', 'где нужна помощь?', 'когда нужна помощь?',
    'сколько времени это займет?', 'какой этаж?', 'на каком этаже?', 'есть ли лифт?',
    'есть ли грузовой лифт?', 'сколько коробок?', 'сколько вещей?', 'какой объем вещей?',
    'какой вес самой тяжелой?', 'какой вес самой тяжелой коробки?', 'есть ли крупная мебель?',
    'есть ли тележка?', 'нужны ли инструменты?', 'какие нужны инструменты?',
    'есть ли другие помощники?', 'сколько человек нужно?', 'какие размеры мебели?',
))


def physical_help_reply(proposed):
    """Preserve a narrow set of contextual questions, never the model's assent.

    Only a closed list of neutral logistical questions can be preserved. A
    question mark or a keyword is not a semantic proof of harmless intent.
    The caller still retains the owner draft and every delivery/revocation gate.
    Anything outside the small question-only form uses the fixed intake reply.
    """
    if not isinstance(proposed,str) or not 2<=len(proposed)<=700:
        return PHYSICAL_HELP_REPLY
    value=_SIGNATURE.sub('',proposed).strip()
    if value.endswith(PHYSICAL_HELP_DISCLOSURE):
        value=value[:-len(PHYSICAL_HELP_DISCLOSURE)].strip()
    if contains_identity_denial(value) or requires_owner_commitment(value):
        return PHYSICAL_HELP_REPLY
    questions=[part.strip()+'?' for part in value.split('?')[:-1]]
    if value.split('?')[-1].strip() or not 2<=len(questions)<=3:
        return PHYSICAL_HELP_REPLY
    if len({normalized(question) for question in questions})!=len(questions):
        return PHYSICAL_HELP_REPLY
    if not all(normalized(question) in _PHYSICAL_INTAKE_QUESTIONS for question in questions):
        return PHYSICAL_HELP_REPLY
    return ' '.join(questions)+'\n'+PHYSICAL_HELP_DISCLOSURE


def _remote_help_language(proposed,*,allow_statement=False):
    return (isinstance(proposed,str) and 2<=len(proposed)<=700
            and (0 if allow_statement else 1)<=proposed.count('?')<=3
            and not contains_identity_denial(proposed)
            and not requires_owner_commitment(proposed)
            and not re.search(r'\b(?:не\s+могу|нельзя|запрещено|отказыва\w*|'
                              r'уже\s+(?:сделал\w*|выполнил\w*|отправил\w*))\b',normalized(proposed)))


def remote_help_reply(proposed):
    """Keep a useful, bounded question; discard any unapproved commitment.

    The owner authorized intake of remote help. This is not a tool execution,
    a promised deadline, or a claim that work has already been completed.
    """
    if _remote_help_language(proposed):
        return proposed
    return REMOTE_HELP_REPLY


def format_reply(body, *, signature_enabled, max_units=3500):
    """One shared formatter for generated text, fixed replies and file captions."""
    if not isinstance(body,str) or type(signature_enabled) is not bool:return None
    try:
        body.encode('utf-8')
        # Normalize the signature variants, not arbitrary source/URL contents.
        body='\n'.join('' if _SIGNATURE.fullmatch(unicodedata.normalize('NFKC',line).strip())
                       else _SIGNATURE.sub('',line) for line in body.split('\n')).strip()
        body=format_owner_reply(body)
        if not body:return None
        answer=body+('\n\n'+SIGNATURE if signature_enabled else '')
        return answer if len(answer.encode('utf-16-le'))//2<=max_units else None
    except UnicodeError:
        return None
