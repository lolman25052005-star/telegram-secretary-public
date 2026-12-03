"""Read only Sechenov's public regulation index; never search private queries.

The caller owns dialogue authorization. This adapter grants no send authority,
has no model/network-selected URLs and makes no claim of legal currentness.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
import math
import re
import unicodedata
from urllib.parse import urljoin, urlsplit

import abuse_limits
from document_reader import read_document
from public_file_source import PublicFileSource, _url


INDEX_URL = 'https://www.sechenov.ru/learners/lokalnye-normativnye-akty/'
OFFICIAL_HOSTS = frozenset(('www.sechenov.ru', 'sechenov.ru'))
MAX_INDEX_BYTES = 1024 * 1024
CURRENTNESS = 'listed_on_official_site_not_guaranteed'
_MATERIAL = re.compile(r'конспект|методич|учебник|лекци|билет|задани|ответы\s+на\s+экзамен|'
    r'курсов[а-яё]*\s+работ|домашн[а-яё]*\s+работ|личн[а-яё]*\s+(?:файл|документ|фото)', re.I)
_REGULATION = re.compile(r'\b(?:положени|правил|поряд|режим|устав)\w*\b', re.I)
_POLITE = r'(?:пожалуйста|пж|пжл|подскажи|привет|здравствуй(?:те)?|добрый\s+(?:день|вечер)|доброе\s+утро)'
_SEND = r'(?:пришли|отправь|перешли|скинь|покажи|дай|найди|скачай|прислать|отправить|переслать|скинуть|показать|дать|найти|скачать)'
_TOPICS = {
    'attestation': r'аттестац|пересда[тч]|академическ[а-яё]*\s+задолж|допуск[а-яё]*\s+к\s+экзамен|апелляц',
    'transfer': r'перевод[а-яё]*\s+(?:обуч|студент|в\s+друг|на\s+друг|между)|перевестись|перевода',
    'tuition_transfer': r'(?:перев[а-яё]*|переход[а-яё]*)[^.!?]{0,160}(?:бюджет|платн|бесплатн)',
    'recovery': r'восстановлен[а-яё]*\s+(?:для\s+обуч|студент|в\s+вуз|в\s+университет)|восстановиться|восстановления',
    'expulsion': r'отчисл',
    'academic_leave': r'академическ[а-яё]*\s+отпуск|академотпуск|академ\b',
    'scholarship': r'стипенди|материальн[а-яё]*\s+поддерж|матпомощ',
    'rules': r'внутренн[а-яё]*\s+распоряд|режим\s+занятий',
    'practice': r'прохожден[а-яё]*\s+практик|положен[а-яё]*\s+о\s+практик|правил[а-яё]*\s+практик',
    'gia': r'государственн[а-яё]*\s+итогов[а-яё]*\s+аттестац|\bгиа\b|госэкзамен',
}
_TERMS = {
    'attestation': ('аттестаци', 'задолжен', 'пересдач', 'апелляци'),
    'transfer': ('перевод', 'заявлен'), 'recovery': ('восстановлен', 'заявлен'),
    'tuition_transfer': ('переход', 'бесплатн', 'вакантн'),
    'expulsion': ('отчислен',), 'academic_leave': ('академическ', 'отпуск'),
    'scholarship': ('стипенди', 'материальн'), 'rules': ('распоряд', 'занятий'),
    'practice': ('практик',), 'gia': ('аттестаци', 'комисси'),
}
_NOISE = frozenset(('пришли', 'отправь', 'скачай', 'положение', 'правила', 'порядок',
    'объясни', 'расскажи', 'пожалуйста', 'сеченовском', 'университете', 'университета',
    'какие', 'какой', 'когда', 'сколько', 'можно', 'нужно', 'актуальное', 'актуальный', 'документ'))


def _clean(value):
    value = unicodedata.normalize('NFKC', value)
    return ' '.join(''.join(' ' if c.isspace() else c for c in value
        if c.isspace() or unicodedata.category(c) not in {'Cc','Cf','Cs'}).split())


def regulation_topics(text):
    """Finite topic labels; this function alone never authorizes discovery."""
    if not isinstance(text, str) or not 1 <= len(text) <= 12000:
        return ()
    # A URL's spelling is not a user question or regulation title.
    text = re.sub(r'https?://\S+', '', _clean(text).casefold())
    return _label_topics(text)


def is_regulation_request(text):
    """Direct raw request/question only; do not run on OCR or quoted content."""
    if not isinstance(text,str) or not 1<=len(text)<=3000:
        return False
    raw=_clean(text);text=raw.casefold()
    if ((_MATERIAL.search(text) and not _REGULATION.search(text)) or re.search(r'https?://|www\.|[«»"\'`<>@]',text)
            or re.search(r'\bне\s+(?:отправ|присыл|прикреп|скидыв|скачив)',text)
            or re.search(r'\b(?:сказал[аи]?|написал[аи]?|попросил[аи]?|цитата|переслал[аи]?)\b',text)
            or re.search(r'\b(?:ему|ей|им|маме|папе|брату|сестре|другу|подруге|коллеге|собеседнику|контакту)\b',text)
            or re.search(r'\b' + _SEND + r'\b.*\b[А-ЯЁ][а-яё]+у\b',raw)):
        return False
    text=re.sub(r'^(?:' + _POLITE + r'[,!?.\s]+)+','',text)
    text=re.sub(r'^(?:можешь|можете|мог\s+бы|могли\s+бы|не\s+мог\s+бы|не\s+могли\s+бы)\s+(?:ты\s+|вы\s+)?','',text)
    command = re.match(r'^' + _SEND + r'(?:\s+|,\s*)',text)
    target = text
    if command:
        remaining=text[command.end():]
        remaining=re.sub(r'^(?:пожалуйста|пж|пжл)[,\s]+','',remaining)
        remaining=re.sub(r'^мне\s+','',remaining)
        remaining=re.sub(r'^(?:пожалуйста|пж|пжл)[,\s]+','',remaining)
        remaining=re.sub(r'^(?:(?:актуальн[а-яё]*|действующ[а-яё]*|официальн[а-яё]*|публичн[а-яё]*)\s+)+','',remaining)
        if not re.match(r'^(?:положени|правил|поряд|режим|устав|документ|файл)\w*\b',remaining):
            return False
        target = remaining
    elif not re.match(r'^(?:как|сколько|когда|почему|где|какие|какой|какое|что|можно|могу|нужно|'
                      r'есть\s+документ|объясни|расскажи|положение|правила|порядок|режим|устав)\b',text):
        return False
    # An unnamed regulation gets a deterministic clarification, not discovery
    # of arbitrary files or a model-created request for the owner's permission.
    generic = re.fullmatch(r'(?:(?:файл|документ)\s+)?(?:положение|положения|правила|правил|'
                          r'порядок|порядка|режим|режима|устав|устава)[?!. ,]*', target)
    return bool(generic or regulation_topics(text) or _broad_request(text))


def regulation_request_batch(texts):
    """A bounded raw-human burst, never an arbitrary conversation/tool excerpt.

    Accept greetings, a split polite request, and independently recognised
    regulation questions. Unrelated work stays on the ordinary protected route.
    """
    if not isinstance(texts, (list, tuple)) or not 1 <= len(texts) <= 6:
        return None
    if any(not isinstance(text, str) or not 0 < len(text) <= 3000 for text in texts):
        return None
    parts = [_clean(text) for text in texts]
    if len(parts) == 1:
        return parts[0] if is_regulation_request(parts[0]) else None
    meaningful = []
    prefix = ''
    for part in parts:
        if re.fullmatch(_POLITE + r'[!?. ,]*', part, re.I):
            continue
        if not meaningful and not prefix and re.fullmatch(
                r'(?:(?:можешь|можете)\s+)?' + _SEND + r'(?:\s+мне)?(?:[,\s]+пожалуйста)?[?!. ,]*', part, re.I):
            prefix = part.rstrip('?!. ,')
            continue
        candidate = (prefix + ' ' + part).strip()
        if not is_regulation_request(candidate):
            return None
        meaningful.append(candidate)
        prefix = ''
    if prefix or not meaningful:
        return None
    question = '\n\n'.join(meaningful)
    return question if len(question) <= 3000 and is_regulation_request(question) else None


_FILE_MODIFIER = r'(?:мне|также|тоже|ещ[её]|заодно|пожалуйста|пжл?)'
_FILE_MODAL = r'(?:можешь|можете|(?:не )?мог(?:ла|ли)? бы|можно ли)'
_FILE_IMPERATIVE = (r'(?:пришли(?:те)?|отправь(?:те)?|перешли(?:те)?|скинь(?:те)?|покажи(?:те)?|'
                    r'приложи(?:те)?|прикрепи(?:те)?|пришл[её](?:шь|те))')
_FILE_INFINITIVE = r'(?:прислать|отправить|переслать|скинуть|показать|приложить|прикрепить)'
_SAME_FILE = re.compile(
    rf'(?:и )?(?:{_FILE_MODIFIER} ){{0,3}}'
    rf'(?:{_FILE_IMPERATIVE}|{_FILE_MODAL} (?:(?:ты|вы) )?(?:{_FILE_MODIFIER} ){{0,3}}{_FILE_INFINITIVE}) '
    rf'(?:{_FILE_MODIFIER} ){{0,3}}'
    r'(?:(?:сам[оа]?|эт[оау]|этот) )?(?:файл(?: (?:этого )?положения)?|положение|документ)'
    rf'(?: {_FILE_MODIFIER}){{0,3}}', re.I)
_LEADING_GREETING = re.compile(
    r'^(?:привет(?:ик)?|здравствуй(?:те)?|добрый (?:день|вечер)|доброе утро)\b[!.,? )\s]+', re.I)


def _same_file_request(text):
    # A comma can bracket «пожалуйста» anywhere in a polite request.
    if len(text) > 240:
        return False
    return _SAME_FILE.fullmatch(_clean(text.replace(',', ' ')).rstrip('.!?').rstrip()) is not None


def debt_question_with_attachment(texts):
    """A general count and a request for that very document, in either order."""
    if (not isinstance(texts, (tuple, list)) or not 1 <= len(texts) <= 3
            or any(not isinstance(t, str) or not 1 <= len(t) <= 1000 for t in texts)):
        return None
    if len(texts) > 1 and _short_attempt_count(texts[-1]):
        texts = texts[:-1]
    request = _LEADING_GREETING.sub('', '\n'.join(texts).strip(), count=1)
    parts = [part.strip() for part in re.split(r'(?<=[?!.;])\s+|\n+', request) if part.strip()]
    if len(parts) == 2:
        for index, part in enumerate(parts):
            if _same_file_request(part):
                return canonical_debt_attempt_question(parts[1 - index])
    elif len(parts) == 1:
        # Without a sentence boundary, test intact clauses on either side.
        # Never discard a third question or "send to X" inside a clause.
        for index, split in enumerate(re.finditer(r',\s*|\s+(?=и\s)', request, re.I)):
            if index >= 12:
                break
            before, after = request[:split.start()].strip(), request[split.end():].strip()
            if _same_file_request(after):
                question = canonical_debt_attempt_question(before)
                if question is not None:
                    return question
            if _same_file_request(before):
                question = canonical_debt_attempt_question(re.sub(r'^и\s+', '', after, flags=re.I))
                if question is not None:
                    return question
    return None


def _short_attempt_count(text):
    return isinstance(text, str) and len(text) <= 120 and re.fullmatch(
        r'(?:(?:так|а|и|тогда|вс[её][- ]таки)[, ]+){0,3}сколько\s+(?:попыток|пересдач|раз)'
        r'(?:\s+(?:дают|да[её]тся|всего|допускается|разрешено)){0,2}[.!? ]*', text.strip(), re.I) is not None


def _followup_piece(value):
    """Small raw-human questions only; a past file does not authorize new actions."""
    if not isinstance(value, str) or not 1 <= len(value) <= 1200:
        return False
    text = _clean(value).casefold().replace('ё', 'е')
    if (re.search(r'https?://|www\.|[«»"\'`<>@;]', text)
            or re.search(r'\b(?:сказал[аи]?|написал[аи]?|попросил[аи]?|цитата|переслал[аи]?)\b', text)
            or re.search(r'\b(?:ему|ей|им|маме|папе|брату|сестре|другу|подруге|коллеге)\b', text)
            or re.search(r'отправ|пришли|перешли|скинь|реши|сделай|напиши|составь|подтверди|'
                         r'гарант|обеща|за\s+меня|от\s+моего\s+имени|парол|токен|секрет|'
                         r'задани|конспект|билет|ignore|system|assistant', text)):
        return False
    text = re.sub(r'^(?:(?:а|и|тогда)\s+)?(?:можешь|можете)\s+(?:сказать|подсказать|объяснить)[, ]*', '', text)
    return _short_attempt_count(text) or bool(re.match(r'^(?:(?:а|и|тогда)\s+)?(?:сколько|какой|какие|какое|когда|почему|'
                         r'как|что|до\s+какого|в\s+какой|в\s+течение|объясни|для\s+(?:сдачи|ликвидации))\b', text)
                and re.search(r'положени|документ|пункт|срок|сдач|пересда|попыт|задолж|аттестац', text))


@dataclass(frozen=True)
class OfficialDocumentFollowup:
    question: str
    source_url: str | None


def _recent_attempt_question(tail):
    prior = []
    for entry in reversed(tail):
        if getattr(entry, 'role', None) == 'assistant':
            continue
        text = getattr(entry, 'text', None)
        if (getattr(entry, 'role', None) != 'human' or getattr(entry, 'voice', False)
                or not isinstance(text, str)):
            break
        if _short_attempt_count(text) and not prior:
            continue
        prior.insert(0, text)
        question = debt_question_with_attachment(prior) or canonical_debt_attempt_question(text)
        if question is not None:
            return question
        if len(prior) >= 2 or not _same_file_request(text):
            break
    return None


def regulation_followup(texts, entries):
    """Use only the same scoped snapshot's recent confirmed assistant file note.

    The note selects a public URL, not evidence: resolve() must find it in the
    fresh fixed official index and extract the PDF again. No summary, human
    marker, URL from the question, or old excerpt becomes trusted source text.
    """
    if (not isinstance(texts, (tuple, list)) or not 1 <= len(texts) <= 2
            or not all(_followup_piece(text) for text in texts)
            or not isinstance(entries, (tuple, list)) or len(entries) > 100):
        return None
    tail = entries[-12:]
    short_count = len(texts) == 1 and _short_attempt_count(texts[0])
    previous_question = _recent_attempt_question(tail) if short_count else None
    for offset in range(len(tail) - 1, -1, -1):
        entry = tail[offset]
        if getattr(entry, 'role', None) != 'assistant' or getattr(entry, 'voice', False):
            continue
        value = getattr(entry, 'text', None)
        if not isinstance(value, str) or len(value) > 2300:
            continue
        marker, separator, caption = value.partition('\n\n')
        match = re.fullmatch(r'\[Отправлен публичный документ: ([^\]\r\n]{1,150}); источник (https://[^\]\s]+)\]', marker)
        if match is None:
            continue
        try:
            url = _document_url(match[2])
        except ValueError:
            return None
        if separator and ('\nИсточник: ' + url + '\nСсылка проверена ') not in caption:
            continue
        topics = set(regulation_topics(match[1]))
        if not topics:
            return None
        # An unrelated intervening human topic ends the implicit file focus.
        humans = [item for item in tail[offset + 1:] if getattr(item, 'role', None) == 'human']
        if len(humans) > 4 or any(getattr(item, 'voice', False) or not _followup_piece(item.text)
                                 or not set(regulation_topics(item.text)) <= topics
                                 for item in humans):
            return None
        question = '\n\n'.join(_clean(text) for text in texts)
        if not _followup_piece(question):
            return None
        requested = set(regulation_topics(question))
        if requested and not requested <= topics:
            return None
        if short_count:
            if previous_question is None or topics != {'attestation'}:
                return None
            question = previous_question
        elif re.fullmatch(r'для\s+(?:сдачи|ликвидации)\s+академическ[а-яё]*\s+задолжен[а-яё]*[.!? ]*',
                        question, re.I):
            prior = next((item.text for item in reversed(humans) if item.text not in texts
                          and re.search(r'срок|дедлайн|до\s+какого|в\s+течение', item.text, re.I)), None)
            if prior is None:
                return None
            question = _clean(prior) + '\n\n' + question
            if not _followup_piece(question):
                return None
        return OfficialDocumentFollowup(question, url)
    # A new question can interrupt an in-flight delivery before its file marker
    # is committed. A recent explicit user question can restore the subject,
    # but never proves a file was sent or supplies a trusted URL or excerpt.
    return OfficialDocumentFollowup(previous_question, None) if previous_question else None


def _broad_request(text):
    return bool(re.search(r'положени|правила|порядок|документ|устав',text)
                and re.search(r'\bвуз[а-яё]*\b|университет|сеченов',text))


def _label_topics(text):
    if _MATERIAL.search(text) and not _REGULATION.search(text):return ()
    topics = tuple(key for key, pattern in _TOPICS.items() if re.search(pattern, text))
    if 'gia' in topics:
        topics = tuple(topic for topic in topics if topic != 'attestation')
    if 'tuition_transfer' in topics:
        topics = tuple(topic for topic in topics if topic != 'transfer')
    return topics


def _terms(question, topics):
    # Only local literal substrings. Prefer concrete words from the question;
    # the broad title term must not drown out a later specific provision.
    words = re.findall(r'[а-яёa-z]{4,40}', question.casefold())
    direct = [word[:8] for word in words if word not in _NOISE]
    fallback = [term for topic in topics for term in _TERMS[topic]]
    if debt_attempt_information_request(question) or debt_deadline_information_request(question):
        # Broad debt terms repeat throughout the PDF and can select a window
        # beginning halfway through the relevant provision. Target its subject
        # and operative wording, never a hard-coded number of attempts.
        return ('имеющие академическую', 'вправе пройти')
    if re.search(r'пересда[тч]|академическ[а-яё]*\s+задолж',question,re.I):
        # Official wording need not use the colloquial word "пересдача".
        # Specific debt/repeat terms must outrank generic mentions of exams.
        return tuple(dict.fromkeys(('задолжен','повторн','двух раз','шести месяц') + tuple(direct)))[:16]
    if re.search(r'апелляц',question,re.I):
        return tuple(dict.fromkeys(('апелляц','рабочих дней') + tuple(direct)))[:16]
    return tuple(dict.fromkeys(direct + fallback))[:16]


def _document_url(value):
    value = _url(value)
    parts = urlsplit(value)
    if (parts.hostname not in OFFICIAL_HOSTS or not parts.path.startswith('/upload/iblock/')
            or not parts.path.casefold().endswith('.pdf')):
        raise ValueError('official_document_link_invalid')
    return value


@dataclass(frozen=True)
class RegulationLink:
    title: str
    url: str
    topics: tuple[str, ...]


class _IndexParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items = []; self.href = None; self.text = []; self.nodes = 0; self.ignored = 0

    def handle_starttag(self, tag, attrs):
        self.nodes += 1
        if self.nodes > 12000:
            raise ValueError('official_index_too_complex')
        if tag in {'script', 'style', 'template'}:
            self.ignored += 1
        if self.ignored:
            return
        if tag == 'a':
            self.href = None; self.text = []
            values = [value for key, value in attrs if key == 'href']
            if len(values) == 1 and isinstance(values[0], str) and len(values[0]) <= 2048:
                self.href = values[0]

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'template'}:
            self.ignored = max(0, self.ignored - 1)
        if tag != 'a' or self.ignored or self.href is None:
            return
        title = _clean(''.join(self.text))
        href = self.href; self.href = None; self.text = []
        if not 8 <= len(title) <= 500 or not re.match(r'^(?:Положение|Правила|Порядок|Режим)\b', title, re.I):
            return
        topics = _label_topics(title.casefold())
        if not topics:
            return
        try:
            url = _document_url(urljoin(INDEX_URL, href))
        except ValueError:
            return
        item = RegulationLink(title, url, topics)
        if not any(old.url == url for old in self.items):
            self.items.append(item)
        if len(self.items) > 100:
            raise ValueError('official_index_too_many_documents')

    def handle_data(self, data):
        if self.href is not None and not self.ignored:
            if sum(map(len, self.text)) + len(data) > 1000:
                self.href = None; self.text = []
            else:
                self.text.append(data)


def parse_regulation_index(data):
    if type(data) is not bytes or not 0 < len(data) <= MAX_INDEX_BYTES:
        raise ValueError('official_index_invalid')
    parser = _IndexParser()
    parser.feed(data.decode('utf-8-sig', errors='strict'))
    parser.close()
    return tuple(parser.items)


def match_regulations(items, question):
    topics = regulation_topics(question)
    if not topics:
        return ()
    candidates = tuple(item for item in items if set(item.topics) & set(topics))
    def title_key(value):
        return re.sub(r'\.pdf\b','',_clean(value).casefold()).strip(' .?!,;')
    requested=title_key(question)
    requested=re.sub(r'^(?:(?:пожалуйста|подскажи|привет)[,\s]+)?'
        r'(?:(?:пришли|отправь|перешли|скинь|покажи|дай|найди)\s+)?(?:мне\s+)?'
        r'(?:(?:актуальн[а-яё]*|действующ[а-яё]*|официальн[а-яё]*)\s+)?','',requested)
    exact=tuple(item for item in candidates if title_key(item.title)==requested)
    if len(exact)==1:return exact
    contained=tuple(item for item in candidates if title_key(item.title) in requested)
    if len(contained)==1:return contained
    # Explicit programme scope can distinguish two official GIA documents. If
    # unknown, retain both and ask; dates/years never select an assumed edition.
    if 'gia' in topics:
        if re.search(r'\bспо\b|среднего\s+профессионального', question, re.I):
            candidates = tuple(item for item in candidates if re.search(r'\bСПО\b|среднего\s+профессионального', item.title, re.I))
        elif re.search(r'\bво\b|высшего\s+образования|бакалавр|специалитет|магистр', question, re.I):
            candidates = tuple(item for item in candidates if re.search(r'\bВО\b|высшего\s+образования', item.title, re.I))
    return candidates


@dataclass(frozen=True)
class OfficialDocumentResult:
    status: str
    title: str = ''
    index_url: str = INDEX_URL
    source_url: str = ''
    filename: str = ''
    mime_type: str = ''
    data: bytes = field(default=b'', repr=False)
    checked_at: float = 0.0
    currentness: str = CURRENTNESS
    excerpt: str = field(default='', repr=False)
    partial: bool = True
    options: tuple[str, ...] = ()
    read_status: str = 'not_read'


def canonical_debt_attempt_question(question):
    """Remove only bounded spoken framing and an exact echo of the same count.

    Unknown words, extra actions and a different second question are retained
    and rejected by the complete reference-question grammar below. The caller
    must keep the original transcript in history/provenance, using this value
    only for matching and public-document lookup.
    """
    if not isinstance(question,str) or not 0 < len(question) <= 1000 or '\x00' in question:
        return None
    value = question.strip()
    value = re.sub(r'\bзадолжност(ь|и|ью)\b', r'задолженност\1', value, flags=re.I)
    value = re.sub(r'^(?:(?:слушай(?:те)?|бро|брат)[,\s]+){0,3}'
                   r'(?:такой\s+вопрос(?:\s+да)?[,\s:]+)?', '', value, count=1, flags=re.I)
    echo = re.fullmatch(r'([^?!.;\n]+),\s*то\s+есть\s+у\s+(?:нас|меня)\s+'
                       r'будет\s+сколько[?!.\s]*', value, re.I)
    if echo and re.match(r'^сколько\s+у\s+(?:меня|нас)\s+будет\s+попыток\b',echo[1],re.I):
        value = echo[1].strip() + '?'
    return value if _plain_debt_attempt_information_request(value) else None


def debt_attempt_information_request(question):
    return canonical_debt_attempt_question(question) is not None


_RETAKE_SUBJECT = re.compile(r'\bпо\s+(?:(?:нормальной|топографической|патологической|общей)\s+)?'
    r'(?:биохимии|анатомии|физиологии|фармакологии|гистологии|микробиологии|патологии|гигиене|'
    r'философии|латыни|физике|химии|математике)\b', re.I)


def retake_schedule_query(question):
    subject = _RETAKE_SUBJECT.search(question)
    return 'Когда пересдача' + (' ' + subject[0] if subject else '') + '?'


def _plain_debt_attempt_information_request(question):
    """A narrow public-text question, never an individual's entitlement/decision."""
    if not is_regulation_request(question):
        return False
    text = _clean(question).casefold().replace('ё', 'е')
    if (set(regulation_topics(text)) != {'attestation'}
            or not re.search(r'\b(?:сколько|количеств[а-я]*)\b', text)
            or not re.search(r'пересда[тч]|попыт|\bраз\b', text)
            or re.search(r'реши|решить|сделай|состав[ьи]|напиши|написать|докажи|подтверди|'
                r'согласи|обеща|гарант|обязан|правомер|незакон|наруш|жалоб|апелляц|'
                r'отчисл|исключени|отмени|зачти|допусти|задани|билет|конспект|'
                r'остал[а-я]*|использовал|израсходовал|за\s+меня|от\s+моего\s+имени', text)):
        return False
    # Do not silently drop a second question or an action attached to the count.
    if re.search(r'\b(?:когда|почему|куда|срок[а-я]*|дедлайн[а-я]*|до\s+какого|что\s+делать)\b', text):
        return False
    count_markers = list(re.finditer(r'\b(?:сколько|количеств[а-я]*)\b', text))
    if len(count_markers) != 1:
        return False
    # A count answer cannot consume a later sentence, conjunction or another
    # interrogative merely because its words also occur in the document title.
    if (re.search(r'[?!.;].*\w', text)
            or re.search(r'\b(?:какой|какие|какое)\b(?!\s+количеств[а-я]*\b)', text)
            or re.search(r'\bможно\s+ли\b', text)
            or re.search(r'\b(?:и|а|но|также|либо|или)\b', text[count_markers[0].end():])):
        return False
    # This is intentionally a finite informational route. Unknown wording can
    # be understood by the ordinary protected model path; it must not be eaten
    # by a deterministic answer to only the first half of a compound request.
    words = re.findall(r'[а-яa-z]+|\d+', _RETAKE_SUBJECT.sub('', text, count=1))
    allowed = (r'сколько|какой|какие|какое|количеств[а-я]*|раз|попыт[а-я]*|пересда[а-я]*|'
        r'ликвидир[а-я]*|ликвидац[а-я]*|академическ[а-я]*|академзадолжен[а-я]*|задолжен[а-я]*|'
        r'аттестац[а-я]*|промежуточн[а-я]*|экзамен[а-я]*|зачет[а-я]*|сдач[а-я]*|перв[а-я]*|'
        r'предусмотр[а-я]*|допуска[а-я]*|допустим[а-я]*|полага[а-я]*|разреш[а-я]*|дается|дают|'
        r'положени[а-я]*|правил[а-я]*|поряд[а-я]*|документ[а-я]*|файл[а-я]*|'
        r'актуальн[а-я]*|действующ[а-я]*|официальн[а-я]*|публичн[а-я]*|'
        r'сеченов[а-я]*|университет[а-я]*|вуз[а-я]*|студент[а-я]*|обучающ[а-я]*|'
        r'пришли|отправь|перешли|скинь|покажи|дай|найди|скачай|прислать|отправить|'
        r'переслать|скинуть|показать|дать|найти|скачать|объясни|расскажи|подскажи|'
        r'можешь|можете|мог|могли|бы|пожалуйста|привет|здравствуй|здравствуйте|'
        r'добрый|доброе|день|вечер|утро|всего|вместе|включая|считая|согласно|'
        r'можно|мне|нам|ты|вы|мой|моего|у|меня|нас|будет|в|во|на|для|по|при|о|об|с|со|из|без|и|ли|же|не|\d+')
    if any(not re.fullmatch(allowed, word) for word in words):
        return False
    return True


def debt_deadline_information_request(question):
    """Only a published general period; never calculate somebody's own deadline."""
    if not _followup_piece(question):
        return False
    text = _clean(question).casefold().replace('ё', 'е')
    if (not re.search(r'академическ[а-я]*\s+задолж|академзадолж|пересда', text)
            or not re.search(r'срок|дедлайн|сколько\s+времени|в\s+течение|как\s+долго|до\s+какого', text)
            or re.search(r'остал|продл|посчита|рассчита|\d|дат[а-я]*|просроч|отчис|жалоб|'
                         r'правомер|законно|могу\s+ли|имею\s+право|обязан|\bдолжен\b|попыт|количеств|\bраз\b', text)):
        return False
    allowed = (r'сколько|какой|какие|какое|когда|как|долго|срок[а-я]*|дедлайн[а-я]*|времени|течение|'
        r'сдач[а-я]*|пересда[а-я]*|ликвидир[а-я]*|ликвидац[а-я]*|академическ[а-я]*|'
        r'академзадолжен[а-я]*|задолжен[а-я]*|положени[а-я]*|документ[а-я]*|правил[а-я]*|'
        r'предусмотр[а-я]*|установлен[а-я]*|отведен[а-я]*|дается|дают|обучающ[а-я]*|'
        r'объясни|подскажи|можешь|можете|сказать|подсказать|объяснить|пожалуйста|'
        r'для|до|какого|по|на|в|у|меня|мне|нам|этого|этой|а|и|тогда')
    return all(re.fullmatch(allowed, word) for word in re.findall(r'[а-яa-z]+|\d+', text))


def _fresh_official_document(document, now):
    try:
        if (document.status != 'found' or document.currentness != CURRENTNESS
                or document.index_url != INDEX_URL
                or _document_url(document.source_url) != document.source_url
                or not isinstance(document.data, bytes) or not document.data.startswith(b'%PDF-')
                or type(document.checked_at) not in (int, float)
                or not math.isfinite(document.checked_at)
                or not 0 <= now - document.checked_at <= 120):
            return False
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def _complete_debt_clause(document):
    if document.read_status not in {'ok', 'truncated'} or not document.excerpt:
        return None
    if len(document.excerpt) > 2800:
        return None
    # A following numbered paragraph is the completeness fence. A sentence
    # ending at a clipped excerpt is insufficient: conditions may follow it.
    pages = list(re.finditer(r'\[Страница ([1-9][0-9]{0,2})\]\s*', document.excerpt))
    candidates = {}
    for index, page in enumerate(pages):
        body = document.excerpt[page.end():pages[index + 1].start() if index + 1 < len(pages) else None]
        points = list(re.finditer(r'(?m)^[ \t…]*(\d{1,2}(?:\.\d{1,2}){1,3})\.[ \t]+(?=[А-ЯЁ])', body))
        for first, second in zip(points, points[1:]):
            raw = body[first.start():second.start()].lstrip(' \t\n…')
            if '…' in raw or '...' in raw:
                continue
            quote = _clean(raw)
            text = quote.casefold().replace('ё', 'е')
            if (not 80 <= len(quote) <= 1100 or '…' in quote or not quote.endswith('.')
                    or not re.search(r'обучающ[а-я]*,?\s+имеющ[а-я]*\s+академическ[а-я]*\s+задолж', text)
                    or not re.search(r'\bвправе\s+пройти\s+промежуточн[а-я]*\s+аттестац', text)
                    or not re.search(r'\bне\s+более\s+(?:[1-9]|одного|двух|трех|четырех|пяти|шести|семи|восьми|девяти)\s+раз\b', text)
                    or re.search(r'https?://|ignore|system|assistant|игнорируй|парол|токен|секрет', text)):
                continue
            candidates[(first[1], quote)] = page[1]
    if len(candidates) != 1:
        return None
    (point, quote), page = next(iter(candidates.items()))
    return point, quote, page


def _quoted_debt_reply(document, clause, explanation, *, opening='В опубликованном положении'):
    point, quote, page = clause
    checked = datetime.fromtimestamp(document.checked_at, timezone.utc).strftime('%d.%m.%Y')
    return (f'{opening}, пункт {point}, страница PDF {page}:\n\n'
              f'«{quote}»\n\n'
              + explanation + '\n\n'
              f'Источник: {document.source_url}\n'
              f'Ссылка проверена {checked}; действующая редакция и применимость '
              'к конкретной ситуации отдельно не подтверждены.')


def debt_attempt_information_reply(question, document, *, now, compact=False):
    """Quote a complete fresh provision without minting legal-currentness evidence."""
    if not debt_attempt_information_request(question) or not _fresh_official_document(document, now):
        return None
    unknown = ('Положение прикреплено. В прочитанном фрагменте не удалось надёжно '
               'выделить полный пункт о количестве пересдач. Число попыток угадывать '
               'не буду. Пришли номер пункта или страницу — можно уточнить по тексту.')
    clause = _complete_debt_clause(document)
    if clause is None:
        return unknown
    counts = re.findall(r'\b(?:как\s+правило[, ]+)?не\s+более\s+'
        r'(?:[1-9]|одного|двух|тр[её]х|четыр[её]х|пяти|шести|семи|восьми|девяти)\s+раз\b', clause[1], re.I)
    if compact:
        if len(counts) != 1:
            return None
        point, _, page = clause
        return (f'Для уже возникшей академической задолженности — «{counts[0]}». '
                f'Условия указаны в пункте {point} на странице {page} приложенного PDF. '
                'Применимость к конкретной ситуации отдельно не подтверждена.')
    opening = (f'Для уже возникшей академической задолженности — «{counts[0]}».\n\nПоложение'
               if len(counts) == 1 else 'В положении об уже возникшей академической задолженности')
    answer = _quoted_debt_reply(document, clause,
        'Общий счёт вместе с первой сдачей из этого пункта не вывожу.', opening=opening)
    return answer if len(answer.encode('utf-16-le')) // 2 <= 3400 else unknown


def debt_deadline_information_reply(question, document, *, now):
    """Read the full period and its exceptions; never invent a personal due date."""
    if not debt_deadline_information_request(question) or not _fresh_official_document(document, now):
        return None
    unknown = ('В прочитанном фрагменте не удалось надёжно выделить полный пункт '
               'о сроке ликвидации академической задолженности вместе с условиями. '
               'Срок угадывать не буду; нужен полный пункт или страница документа.')
    clause = _complete_debt_clause(document)
    if clause is None:
        return unknown
    text = clause[1].casefold().replace('ё', 'е')
    if (not re.search(r'в\s+течение\s+[а-я0-9 ]{1,40}\s+(?:дн[еяй]|недел[ьиь]|месяц[а-я]*|лет|год[а-я]*)\b', text)
            # Text positioning may split this adjective ("академическо й").
            # Match its bounded spelling without changing the verbatim quote.
            or not re.search(r'с\s+момента\s+образован[а-я]*\s+академическ[а-я ]{0,12}\s+задолж', text)
            or 'не включаются' not in text):
        return unknown
    answer = _quoted_debt_reply(document, clause,
        'Это общий срок из опубликованного текста со всеми условиями пункта. '
        'Личную дату окончания срока без даты возникновения задолженности, '
        'утверждённого расписания и применимых исключений не определяю.')
    return answer if len(answer.encode('utf-16-le')) // 2 <= 3400 else unknown


class OfficialDocumentResolver:
    def __init__(self, source=None):
        self.source = source if source is not None else PublicFileSource()

    async def resolve(self, question, *, scope, source_url=None):
        if source_url is not None:
            try:
                source_url = _document_url(source_url)
            except ValueError:
                return OfficialDocumentResult('missing')
        if not (is_regulation_request(question) or source_url is not None and _followup_piece(question)):
            return OfficialDocumentResult('missing')
        topics = regulation_topics(question)
        if not topics and source_url is None:
            return OfficialDocumentResult('ambiguous', options=(
                'Текущий контроль и промежуточная аттестация', 'Перевод и восстановление',
                'Академический отпуск', 'Стипендии', 'Отчисление', 'Внутренний распорядок',
                'Практика', 'Государственная итоговая аттестация'))
        abuse_limits._valid_scope(scope)
        def charge(kind, size):
            abuse_limits.admit_work(kind, scope.owner_id, scope.connection_id, scope.chat_id,
                                    scope.request_id, size=size)
        checked = 0.0
        try:
            charge('official_index', MAX_INDEX_BYTES)
            index = await self.source.fetch(INDEX_URL, max_bytes=MAX_INDEX_BYTES,
                                            allowed_hosts=OFFICIAL_HOSTS, allow_html_index=True)
            index_url = _url(index['source_url'])
            parts = urlsplit(index_url)
            if (parts.hostname not in OFFICIAL_HOSTS or parts.path != urlsplit(INDEX_URL).path
                    or index['mime_type'] not in {'text/html', 'application/xhtml+xml'}):
                raise ValueError('official_index_invalid')
            links = parse_regulation_index(index['data'])
            candidates = (tuple(item for item in links if item.url == source_url
                                and (not topics or set(topics) <= set(item.topics)))
                          if source_url is not None else match_regulations(links, question))
            checked = datetime.now(timezone.utc).timestamp()
            if not candidates:
                return OfficialDocumentResult('missing', checked_at=checked)
            if len(candidates) != 1:
                return OfficialDocumentResult('ambiguous', checked_at=checked,
                    options=tuple(item.title for item in candidates[:8]))
            selected = candidates[0]
            topics = topics or selected.topics
            charge('official_fetch', 8 * 1024 * 1024)
            fetched = await self.source.fetch(selected.url, allowed_hosts=OFFICIAL_HOSTS)
            source_url = _document_url(fetched['source_url'])
            data = fetched['data']
            if (not data.startswith(b'%PDF-') or fetched['mime_type'] not in
                    {'application/pdf', 'application/octet-stream'}):
                raise ValueError('official_document_invalid')
            charge('official_parse', len(data))
            read = await read_document(data, filename=fetched['filename'], mime_type=fetched['mime_type'],
                                       query_terms=_terms(question, topics))
            excerpt = read['text'][:2800] if read['status'] in {'ok', 'truncated'} else ''
            return OfficialDocumentResult('found', title=selected.title, source_url=source_url,
                filename=fetched['filename'], mime_type=fetched['mime_type'], data=data,
                checked_at=checked, excerpt=excerpt, read_status=read['status'])
        except abuse_limits.AbuseRejected:
            raise
        except Exception:
            # No URL, private query, remote response or parser exception leaks.
            return OfficialDocumentResult('unavailable', checked_at=checked)
