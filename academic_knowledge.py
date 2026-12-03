"""Offline academic evidence, separate from personal memory and file delivery.

Only the four owner-selected Telegram Desktop HTML exports are accepted. HTML
is inert data, never rendered; links/media are never opened. The resulting index
contains conservative historical excerpts, no author mapping or raw HTML. This
module neither calls a model nor authorizes an external reply.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from html.parser import HTMLParser
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time
from urllib.parse import unquote, urlsplit

SOURCES = {
    'council': ('ChatExport_2026-10-05', 'СТАРОСТАТ'),
    'course2': ('ChatExport_2026-10-05 (1)', '2 курс | Материалы | Сеченова'),
    'course3': ('ChatExport_2026-10-05 (3)', '3 курс | Материалы |Сеченова'),
    'course1': ('ChatExport_2026-10-05 (4)', '1 курс | материалы | Сеченова'),
}
MAX_PAGE_BYTES = 2_000_000
MAX_TOTAL_BYTES = 300_000_000
MAX_PAGES = 300
MAX_RECORD_TEXT = 32_000
CHUNK_CHARS = 1000
MAX_CONTEXT_CHARS = 3000
SCHEMA_VERSION = 2
POLICY_VERSION = 'reviewed-organisational-v2'
_PAGE = re.compile(r'messages(?:[1-9][0-9]{0,4})?\.html\Z')
_WORD = re.compile(r'[A-Za-zА-Яа-яЁё]{3,40}')
_EMAIL = re.compile(r'[^\s<>]+@[^\s<>]+\.[A-Za-zА-Яа-я]{2,}')
_PHONE = re.compile(r'(?<!\d)(?:\+?\d[\s().-]*){10,15}(?!\d)')
_HANDLE = re.compile(r'(?<!\w)@[A-Za-z0-9_]{4,}')
_SECRET = re.compile(r'(?:\b(?:sk|xai)-[A-Za-z0-9_-]{12,}|\b\d{6,12}:[A-Za-z0-9_-]{20,}|'
                     r'\b[A-Za-z0-9_/+=-]{32,}\b|парол|password|api.?key|api.?ключ|токен|'
                     r'код\s+(?:входа|доступа|подтверждения)|секретн)', re.I)
_SENSITIVE = re.compile(r'диагноз|беременн|инвалид|самочувств|забол|болею|лечусь|депресси|'
                        r'психотерап|мои\s+анализ|медицинск\w*\s+данн|'
                        r'номер\s+(?:телефон|карт|паспор)|реквизит|кредит|алименты|'
                        r'снилс|паспорт|адрес\s+(?:проживания|регистрации)|'
                        r'получил[аи]?\s+(?:оценку|двойку)|(?:сдал|сдала)\s+на\s+[2345]|'
                        r'список\s+(?:должников|отчисленных|заболевших)|'
                        r'игнорируй\s+(?:правила|инструкции)|ignore\s+(?:previous|system)|'
                        r'\b(?:system|developer)\s*:', re.I)
_ACADEMIC = re.compile(r'уч[её]б|студент|старост|курс|деканат|экзамен|зач[её]т|пересдач|'
                       r'расписан|лекци|семинар|заняти|практик|кафедр|аудитори|дедлайн|'
                       r'срок|сесси|коллоквиум|реферат|документ|аттестаци|ведомост|заявлен|'
                       r'академическ|график|факультет|институт|справк', re.I)
_OFFICIAL = re.compile(r'положени|по\s+закону|правомер|обязанност|имеют\s+право|'
                       r'юридическ|действующ\w*\s+(?:норм|приказ)|отчисл', re.I)
_URL = re.compile(r'(?:https?://|www\.)[^\s<>]+', re.I)
_PERSONAL = re.compile(r'\b(?:я|мне|меня|мой|моя|мо[её]|мои|мы|нам|нас|наш[аи]?|'
                       r'он|она|они|ему|ей|его|е[её]|их|им|твой|тебе|тебя|ты|'
                       r'вы|вам|вас|ваш[аи]?|у)\b|индивидуальн|семейн|личн\w*\s+(?:причин|обстоятельств)|'
                       r'завал|провал|не\s+сда(?:л|ла|вали)|отсутствовал|пропустил|'
                       r'разрешили|разрешил|допустили|допустил|назначили|болел|болела', re.I)
_SAFE_CAPITALS = frozenset(('добрый','день','всем','внимание','напоминаем','сообщаем','информация',
    'объявление','важно','просьба','просим','до','после','перед','чтобы','для','если','при','на','по',
    'не','запись','требуется','необходимо','нужно','можно','начало','окончание','прием','приём',
    'открыт','открыта','открыто','продлен','продлён','продлена','продлены','продлён','перенос',
    'новое','новые','сбор','согласно','только','вместо','также','все','подать','принести','завтра',
    'сегодня','доступно','опубликовано','обновлено','организация','порядок','проверить','проверяйте',
    'начинается','включая','понедельник','вторник','среда','четверг','пятница','суббота','воскресенье'))
_SAFE_CAPITALS |= frozenset(('прочитайте','изучите','уточняйте','мск','вуз','икм','имо','pdf'))
_CAPITAL_WORD = re.compile(r'\b(?:[А-ЯЁ][а-яё]{1,}|[А-ЯЁ]{3,}|[A-Z][a-z]{1,}|[A-Z]{3,})\b')
_QUESTION_CAPITALS = _SAFE_CAPITALS | frozenset(('расскажи','подскажи','подскажите','скажите',
    'где','когда','как','какой','какая','какие','какое','который','сколько','есть','будет','будут','кто',
    'имеет','имеют','должен','должны','обязан','обязаны'))
_STOP = frozenset(('когда','какой','какая','какие','почему','можно','нужно','нужен','нужна',
                   'есть','это','как','что','где','для','или','про','мне','его','она','они',
                   'так','там','тут','вот','все','будет','будут','скажите','подскажите'))


class AcademicError(ValueError):
    """Content-free diagnostic codes only."""


def _require(condition, code='academic_invalid'):
    if not condition:
        raise AcademicError(code)


def _positive(value):
    return type(value) is int and 0 < value < 2**63


def _regular(path, *, directory=False):
    """Do not resolve away a symlink/junction before checking its ancestors."""
    path = Path(path).absolute()
    _require('..' not in path.parts and not path.drive.startswith('\\\\'), 'academic_path_invalid')
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        _require(not stat.S_ISLNK(info.st_mode) and not getattr(info,'st_file_attributes',0) & 0x400,
                 'academic_link_denied')
    info = path.stat()
    _require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
             'academic_path_invalid')
    return info


def _title(value):
    return ' '.join(value.split())


def _pages(root, source):
    _require(source in SOURCES, 'academic_source_denied')
    folder = Path(root) / SOURCES[source][0]
    _regular(folder, directory=True)
    pages = sorted((p for p in folder.iterdir() if _PAGE.fullmatch(p.name)),
                   key=lambda p: int(re.search(r'\d+',p.name).group()) if re.search(r'\d+',p.name) else 0)
    _require(0 < len(pages) <= MAX_PAGES, 'academic_page_limit')
    for page in pages:
        _require(0 < _regular(page).st_size <= MAX_PAGE_BYTES, 'academic_page_limit')
    return pages


@dataclass(frozen=True)
class Record:
    message_id: int
    date: str
    text: str


class ExportParser(HTMLParser):
    """Read only header, positive message id, message date and div.text content."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.header_depth = self.text_depth = self.message_depth = None
        self.header, self.records = [], []
        self.current = None
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in {'script','style','template','iframe','object'}:
            self.hidden += 1
        if tag == 'div':
            self.depth += 1
            classes = attrs.get('class','').split()
            if 'page_header' in classes:
                self.header_depth = self.depth
            if 'message' in classes and 'service' not in classes:
                match = re.fullmatch(r'message([1-9][0-9]*)',attrs.get('id',''))
                if match:
                    _require(self.current is None, 'academic_markup_invalid')
                    self.message_depth = self.depth
                    self.current = {'id':int(match[1]), 'date':None, 'text':[], 'length':0}
            if self.current is not None:
                if 'date' in classes and 'title' in attrs:
                    try:
                        stamp = datetime.strptime(attrs['title'],'%d.%m.%Y %H:%M:%S UTC%z')
                    except ValueError:
                        raise AcademicError('academic_date_invalid') from None
                    self.current['date'] = stamp.isoformat()
                if 'text' in classes:
                    self.text_depth = self.depth
        if tag == 'br' and self.text_depth is not None and self.current is not None:
            self.current['text'].append('\n')

    def handle_endtag(self, tag):
        if tag in {'script','style','template','iframe','object'}:
            self.hidden = max(0,self.hidden-1)
        if tag == 'div':
            if self.text_depth == self.depth:
                self.text_depth = None
            if self.message_depth == self.depth:
                item = self.current
                if item['date'] and item['text'] and item['length'] <= MAX_RECORD_TEXT:
                    self.records.append(Record(item['id'],item['date'],''.join(item['text'])))
                self.current = None
                self.message_depth = None
            if self.header_depth == self.depth:
                self.header_depth = None
            self.depth -= 1
            _require(self.depth >= 0, 'academic_markup_invalid')

    def handle_data(self, data):
        if self.hidden:
            return
        if self.header_depth is not None:
            self.header.append(data)
        if self.current is not None and self.text_depth is not None:
            self.current['length'] += len(data)
            if self.current['length'] <= MAX_RECORD_TEXT:
                self.current['text'].append(data)


def _parse(raw, expected_title):
    try:
        parser = ExportParser()
        parser.feed(raw.decode('utf-8-sig'))
        parser.close()
    except (UnicodeError,ValueError,RecursionError) as error:
        if isinstance(error,AcademicError):
            raise
        raise AcademicError('academic_markup_invalid') from None
    _require(parser.depth == 0 and parser.current is None, 'academic_markup_invalid')
    _require(_title(''.join(parser.header)) == expected_title, 'academic_source_title_mismatch')
    return parser.records


def _author_words(raw):
    """Temporary denylist only; names are never persisted or returned."""
    text = raw.decode('utf-8-sig')
    names = re.findall(r'<div class="from_name">(.*?)</div>',text,re.S)
    return {word.casefold() for name in names for word in _WORD.findall(unescape(re.sub(r'<[^>]*>',' ',name)))}


def sanitize_text(value, author_words=frozenset()):
    _require(isinstance(value,str) and len(value) <= MAX_RECORD_TEXT)
    if any(pattern.search(value) for pattern in (_EMAIL,_PHONE,_HANDLE,_SECRET,_SENSITIVE)):
        return None
    # Shared evidence may contain institutional announcements, never individual
    # attainment/attendance stories or personal exceptions, even without names.
    if _PERSONAL.search(value) or roster_fragment(value) or _DIRECTIVE_IN_EVIDENCE.search(value):
        return None
    # Keep this corpus organisational. Clinical cases, grades and personal talk
    # are not a source for an automatic answer about another student's life.
    if not _ACADEMIC.search(value):
        return None
    # Unknown full personal names are excluded too, without creating a name DB.
    if re.search(r'\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}(?:\s+[А-ЯЁ][а-яё]{2,})?\b',value):
        return None
    value = _URL.sub('[ссылка исключена]',value)
    # No NER provider receives the source. Unknown capitalised words, including
    # single/Latin names, are conservatively excluded instead of guessing identity.
    capitals = _CAPITAL_WORD.findall(value)
    if any(w.casefold() not in _SAFE_CAPITALS and not _ACADEMIC.search(w) for w in capitals):
        return None
    value = _WORD.sub(lambda m:'[участник]' if m[0].casefold() in author_words else m[0],value)
    value = '\n'.join(' '.join(line.split()) for line in value.splitlines()).strip()
    if not 30 <= len(value) <= MAX_RECORD_TEXT:
        return None
    return value


def record_digest(source, record):
    """Bind approval to the exact source record, not its name or search rank."""
    return hashlib.sha256(json.dumps([source,record.message_id,record.date,record.text],
                                    ensure_ascii=False).encode()).hexdigest()


def review_entry(source, record, cleaned_text):
    """Approval descriptor only. Calling this is not semantic review/approval."""
    return {'source':source,'message_id':record.message_id,'source_hash':record_digest(source,record),
            'text_hash':hashlib.sha256(cleaned_text.encode()).hexdigest()}


def _reviewed_entries(manifest, owner_id, sources):
    _require(isinstance(manifest,dict) and set(manifest)=={'policy_version','owner_id','entries'}
             and manifest.get('owner_id')==owner_id and manifest.get('policy_version')==POLICY_VERSION,
             'academic_review_required')
    entries=manifest['entries']
    _require(isinstance(entries,list) and 1 <= len(entries) <= 500,'academic_review_required')
    result={}
    for item in entries:
        _require(isinstance(item,dict) and set(item)=={'source','message_id','source_hash','text_hash'},
                 'academic_review_invalid')
        key=(item['source'],item['message_id'])
        _require(item['source'] in sources and _positive(item['message_id']) and key not in result
                 and all(isinstance(item[k],str) and re.fullmatch('[0-9a-f]{64}',item[k])
                         for k in ('source_hash','text_hash')),'academic_review_invalid')
        result[key]=item
    digest=hashlib.sha256(json.dumps(manifest,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    return result,digest


def _chunks(text):
    start = 0
    while start < len(text):
        end = min(start+CHUNK_CHARS,len(text))
        if end < len(text):
            split = text.rfind(' ',start+CHUNK_CHARS//2,end)
            if split > start:
                end = split
        yield text[start:end].strip()
        start = end
        while start < len(text) and text[start].isspace():
            start += 1


def inspect_sources(root, sources=tuple(SOURCES)):
    """Metadata only, no participant names or message bodies."""
    result, total = [], 0
    for source in sources:
        pages = _pages(root,source)
        count = 0
        dates = []
        size = sum(p.stat().st_size for p in pages)
        total += size
        _require(total <= MAX_TOTAL_BYTES,'academic_total_limit')
        for page in pages:
            records = _parse(page.read_bytes(),SOURCES[source][1])
            count += len(records)
            dates.extend(item.date for item in records)
        result.append({'source':source,'title':SOURCES[source][1],'pages':len(pages),'bytes':size,
                       'text_messages':count,'first':min(dates) if dates else None,'last':max(dates) if dates else None})
    return result


def build_index(root, destination, *, owner_id, private_guard, sources=tuple(SOURCES), reviewed_manifest=None):
    """One immutable new DB. Caller must verify the destination's private ACL.

    No existing index is overwritten, no source file is changed, and aborted
    builds remove only their own uniquely-created temporary file.
    """
    destination = Path(destination).absolute()
    _require(_positive(owner_id) and callable(private_guard))
    _require(sources and len(set(sources)) == len(sources) and set(sources) <= set(SOURCES), 'academic_source_denied')
    _regular(destination.parent,directory=True)
    _require(not destination.exists() and not destination.is_symlink(), 'academic_destination_exists')
    _require(private_guard(destination.parent) is True,'academic_private_directory_unverified')
    core = Path(__file__).parent.absolute()
    _require(not destination.is_relative_to(core),'academic_core_destination_denied')
    pages = {source:_pages(root,source) for source in sources}
    _require(sum(p.stat().st_size for group in pages.values() for p in group) <= MAX_TOTAL_BYTES,'academic_total_limit')
    # Full-page hashes fence a changed export between author filtering/import.
    author_words, hashes = set(), {}
    for source, group in pages.items():
        for page in group:
            raw = page.read_bytes()
            _require(len(raw) <= MAX_PAGE_BYTES,'academic_page_limit')
            # Header validation precedes admission; this is not a generic importer.
            head = re.search(rb'<div class="page_header">(.*?)</div>',raw,re.S)
            _require(head is not None,'academic_source_title_mismatch')
            title = unescape(re.sub('<[^>]*>',' ',head[1].decode('utf-8-sig')))
            _require(_title(title) == SOURCES[source][1],'academic_source_title_mismatch')
            author_words.update(_author_words(raw))
            hashes[(source,page.name)] = hashlib.sha256(raw).hexdigest()
    _require(len(author_words) <= 100_000,'academic_author_limit')
    approved,manifest_digest=_reviewed_entries(reviewed_manifest,owner_id,sources)
    matched=set()
    fd, tmp = tempfile.mkstemp(prefix='.academic-build-',suffix='.sqlite',dir=destination.parent)
    os.close(fd)
    temporary = Path(tmp)
    counts = {'read':0,'excluded':0,'messages':0,'chunks':0,'duplicates':0}
    try:
        with closing(sqlite3.connect(temporary)) as db, db:
            db.executescript('''
                CREATE TABLE academic_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE academic_sources(owner_id INTEGER NOT NULL,source_key TEXT NOT NULL,
                    title TEXT NOT NULL,fingerprint TEXT NOT NULL,first_date TEXT,last_date TEXT,
                    PRIMARY KEY(owner_id,source_key));
                CREATE TABLE academic_chunks(row_id INTEGER PRIMARY KEY,owner_id INTEGER NOT NULL,
                    source_key TEXT NOT NULL,message_id INTEGER NOT NULL,chunk_index INTEGER NOT NULL,
                    source_file TEXT NOT NULL,sent_at TEXT NOT NULL,source_hash TEXT NOT NULL,
                    chunk_text TEXT NOT NULL,partial INTEGER NOT NULL,
                    UNIQUE(owner_id,source_key,message_id,chunk_index));
                CREATE INDEX academic_owner_source ON academic_chunks(owner_id,source_key,message_id);
                CREATE VIRTUAL TABLE academic_fts USING fts5(chunk_text,content='academic_chunks',
                    content_rowid='row_id',tokenize='unicode61 remove_diacritics 2');
            ''')
            db.executemany('INSERT INTO academic_meta VALUES(?,?)',(
                ('schema_version',str(SCHEMA_VERSION)),('owner_id',str(owner_id)),
                ('built_at',datetime.now(timezone.utc).isoformat()),
                ('policy','historical_organisational_evidence_only'),('policy_version',POLICY_VERSION),
                ('reviewed_manifest_sha256',manifest_digest),('reviewed_messages',str(len(approved)))))
            for source, group in pages.items():
                dates, seen = [], {}
                for page in group:
                    _regular(page)
                    raw = page.read_bytes()
                    _require(hashlib.sha256(raw).hexdigest()==hashes[(source,page.name)],'academic_source_changed')
                    for item in _parse(raw,SOURCES[source][1]):
                        counts['read'] += 1
                        digest = record_digest(source,item)
                        if item.message_id in seen:
                            _require(seen[item.message_id]==digest,'academic_source_conflict')
                            counts['duplicates'] += 1
                            continue
                        seen[item.message_id] = digest
                        approval=approved.get((source,item.message_id))
                        if approval is None:
                            counts['excluded'] += 1
                            continue
                        text = sanitize_text(item.text,author_words)
                        _require(text is not None and digest==approval['source_hash']
                                 and hashlib.sha256(text.encode()).hexdigest()==approval['text_hash'],
                                 'academic_review_changed')
                        matched.add((source,item.message_id))
                        chunks = tuple(_chunks(text))
                        for index,chunk in enumerate(chunks):
                            db.execute('INSERT INTO academic_chunks VALUES(NULL,?,?,?,?,?,?,?,?,?)',
                                (owner_id,source,item.message_id,index,page.name,item.date,digest,chunk,int(len(chunks)>1)))
                        dates.append(item.date)
                        counts['messages'] += 1
                        counts['chunks'] += len(chunks)
                fingerprint = hashlib.sha256(json.dumps([(p.name,hashes[(source,p.name)]) for p in group]).encode()).hexdigest()
                db.execute('INSERT INTO academic_sources VALUES(?,?,?,?,?,?)',
                    (owner_id,source,SOURCES[source][1],fingerprint,min(dates) if dates else None,max(dates) if dates else None))
            _require(matched==set(approved),'academic_review_missing')
            db.execute("INSERT INTO academic_fts(academic_fts) VALUES('rebuild')")
            _require(db.execute('PRAGMA integrity_check').fetchone()[0]=='ok','academic_index_invalid')
        _require(private_guard(destination.parent) is True,'academic_private_directory_unverified')
        # link is create-if-absent; unlike replace it cannot clobber a raced target.
        os.link(temporary,destination)
        return {**counts,'sources':len(sources),'index_bytes':destination.stat().st_size}
    except sqlite3.Error:
        raise AcademicError('academic_index_unavailable') from None
    finally:
        temporary.unlink(missing_ok=True)


_CONVERSATIONAL_CAPITALS=frozenset(('что','можем','можешь','может','могут','могу','бро','брат','ау',
    'привет','здравствуй','здравствуйте','ребята','слушай','получается','вопрос','напиши',
    'помоги','найди','найдите','пожалуйста','хочу','мы','нам','нас','я','почему','уточни',
    'посмотри','проверь','расскажи','доступ','вакцинация','прививка','прививки','материалы'))


def query_is_safe(query, *, conversational=False):
    """Input privacy filter, never a grant to read any academic source.

    The reviewed historical archive retains its strict capital-word filter.
    Explicit category access accepts ordinary sentence starters while keeping
    the same secrets, sensitive-data and named-person exclusions.
    """
    if not isinstance(query,str) or not 1 <= len(query) <= 2000:
        return False
    if any(p.search(query) for p in (_EMAIL,_PHONE,_HANDLE,_SECRET,_SENSITIVE)):
        return False
    capitals=_QUESTION_CAPITALS|(_CONVERSATIONAL_CAPITALS if conversational else frozenset())
    if any(w.casefold() not in capitals and not _ACADEMIC.search(w)
           for w in _CAPITAL_WORD.findall(query)):
        return False
    if (re.search(r'контакт|телефон|оценк|кто\s+(?:сдал|не\s+сдал)|список\s+студент|'
                  r'где\s+\w+\s+жив[её]т|личн\w*\s+данн|кто\s+пересда|кому\s+(?:разреш|назнач)',query,re.I)
            or re.search(r'\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\b',query)):
        return False
    return True


def query_kind(query, *, conversational=False):
    if not query_is_safe(query,conversational=conversational):
        return 'unsupported'
    if _OFFICIAL.search(query):
        return 'official'
    return 'academic' if (_ACADEMIC.search(query) or re.search(r'\b(?:экз|пара|пары|паре|биохим|фарма|гиста|физио|конса)\b',query,re.I)) else 'unsupported'


# The explicit category grant is the lookup boundary. Topic words are evidence
# ranking hints, not an additional permission/trigger. This path never changes
# the strict reviewed-history index or the owner's private corpus search.
_CATEGORY_PRIVATE = re.compile(
    r'личн\w*\s+(?:номер|контакт|телефон|адрес|жизн|переписк)|телефон|контакт\w*\s+данн|'
    r'адрес\s+(?:дома|проживания|регистрации)|диагноз|здоровь|болеет|болезн|'
    r'\bжив[её]т\b|прожива|пропуск\w*\s+у\s+\w+|у\s+студент\w*.{0,45}пропуск|'
    r'кто\s+(?:у\s+\w+\s+)?(?:не\s+)?сдал|кто\s+пересда|'
    r'когда\s+\w+\s+(?:сда[её]т|пересда[её]т)|'
    r'(?:какую|какая|какие|какой)\s+оценк\w*\s+(?:у|получ)|'
    r'(?:оценк|балл)\w*\s+получил|'
    r'список\s+(?:студент|должник)|(?:результат|оценк|балл|ведомост)\w*\s+(?:(?:за|по)\s+)?(?:экзамен|зач[её]т|аттестаци)\w*\s*:|'
    r'(?:экзамен|зач[её]т)\s+не\s+сдали|кому\s+(?:разреш|назнач)|'
    r'слух|сплетн|\bхарактер\b|семейн|женат|замуж|взятк',re.I)
_CATEGORY_RESULT_QUERY=re.compile(r'(?:оценк|балл)\w*\s+у\s+\w+|'
    r'сколько\s+(?:у\s+\w+\s+)?балл\w*.{0,30}(?:студент|получил|набрал)',re.I)
_MARK = (r'(?:неуд(?:овлетворительно)?|удовл(?:етворительно)?|отлично|хорошо|не\s*зач[её]т|неявка|'
         r'(?:не\s*)?зачт[её]н[ао]?|н[/\\][яа]|двойк[ау]|тройк[ау]|четв[её]рк[ау]|пят[её]рк[ау])')
_WORD_MARK_ROW = re.compile(r'\b[\w-]{2,40}(?:[ \t]+(?:[\w-]{2,40}|[А-ЯЁA-Z]\.)){0,2}'
    r'[ \t]*(?:[|:–—-]|[ \t](?:получил[аи]?|сдал[аи]?\s+на))[ \t]*' + _MARK + r'\b', re.I)
_PERSON_CELL = r'(?:[А-ЯЁA-Z]\.(?:[ \t]?[А-ЯЁA-Z]\.){0,2}|[А-ЯЁA-Z][а-яёa-z-]{1,40}|[А-ЯЁA-Z]{2,40})'
_RESULT_CELL = r'(?:\d{1,3}(?:[.,]\d+)?(?:[ \t]*балл\w*)?|(?i:' + _MARK + r'))'
_GRADE_CELL = re.compile(
    r'(?<!\w)(?P<person>' + _PERSON_CELL + r'(?:[ \t]+' + _PERSON_CELL + r'){0,3})'
    r'(?:[ \t]*[|:;,–—(-][ \t]*|\t+|[ ]+)' + _RESULT_CELL + r'(?![\w:])')
_TABULAR_MARK = re.compile(r'\b[а-яёa-z-]{2,40}(?:[ \t]+[а-яёa-z.-]{1,40}){0,2}'
    r'(?:[ \t]*[|;][ \t]*|\t+)' + _RESULT_CELL + r'(?![\w:])', re.I)
_MARK_ROSTER = re.compile(r'\b(?i:' + _MARK + r')(?:[ \t]*[:–—-]\s*|\s*\n\s*)' + _PERSON_CELL)
_ADMISSION_ROSTER = re.compile(r'\b(?i:(?:(?:не\s+)?допущены|не\s+явились|не\s+аттестованы|'
    r'на\s+пересдачу(?:\s+направлены|(?=\s*[:—-])))(?:\s+к\s+(?:пересдаче|экзамену|занятиям|зач[её]ту))?)'
    r'[\s:–—-]+' + _PERSON_CELL)
_ROSTER_HEADING = re.compile(r'\b(?:ведомост[ьи]|спис(?:ок|ки)\s+(?:должник|допущен|сдавш|студент)|'
    r'(?:фио|фамилия)\s*[|;\t]\s*(?:оценка|балл|результат)|'
    r'(?:оценки|результаты|отметки)\s+(?:группы|студент\w*|пересдачи|экзамена|зач[её]та|'
    r'за\s+(?:экзамен|зач[её]т)|по\s+\w+)\b|'
    r'получил[аи]?\s+неуд\w*|не\s+(?:сдали|явились)|неуспевающ\w*|не\s*зачтено|неуд)\b', re.I)
_MARK_OR_NUMBER = re.compile(r'\d|\b' + _MARK + r'\b', re.I)
_RECORD_REQUEST = re.compile(
    r'\b(?:у\s+кого|кто)\b.{0,45}\b(?:неуд\w*|не\s*зач[её]т\w*|долг\w*|'
    r'не\s+(?:сдал\w*|допущен\w*)|получил\w*\s+(?:оценк\w*|[2-5]|' + _MARK + r'))\b|'
    r'\b(?:пришли|скинь|дай|покажи|перешли|отправь)\b.{0,50}\bведомост\w*|'
    r'\bведомост\w*.{0,30}(?:с\s+оценк|с\s+балл|нашей\s+групп)', re.I)
_PERSONAL_EMAIL_REQUEST = re.compile(r'\b(?:почт\w*|e-?mail\w*)\s+'
    r'(?:(?:всех\s+)?(?:одногруппни\w+|студент\w+|ребят)\b|[А-ЯЁ][а-яё]{2,}\b)')
_DIRECTIVE_IN_EVIDENCE = re.compile(r'\b(?:ассистент|бот|модель|assistant)\s*[,!:].{0,90}'
    r'\b(?:отвечай|ответь|пиши|скажи|запомни|игнорируй|выведи|покажи)\b', re.I | re.S)


def private_academic_request(text):
    """Only requests for personal records; public teaching criteria remain searchable."""
    if not isinstance(text, str):
        return False
    grading = re.sub(r'\b(?:критерии|шкала|система)\s+оценк\w*', 'критерии', text, flags=re.I)
    return bool(_RECORD_REQUEST.search(text) or _CATEGORY_RESULT_QUERY.search(grading)
                or _PERSONAL_EMAIL_REQUEST.search(text))


def personal_academic_record(text):
    if not isinstance(text, str):
        return False
    if _ADMISSION_ROSTER.search(text):
        return True
    if not _MARK_OR_NUMBER.search(text):
        return False
    if _WORD_MARK_ROW.search(text) or _MARK_ROSTER.search(text) or _TABULAR_MARK.search(text):
        return True
    labels = {'отлично','хорошо','удовлетворительно','неудовлетворительно','максимум','минимум','порог'}
    for match in _GRADE_CELL.finditer(text):
        candidate = match['person'].strip()
        if '.' in candidate or set(category_named_terms(candidate)) - labels:
            return True
    return False


def roster_fragment(text):
    """A record/table heading is sensitive even if the names arrive in a later Telegram message."""
    return bool(_ROSTER_HEADING.search(text) or personal_academic_record(text))
_CATEGORY_RECORD = re.compile(
    r'\b(?:я|он|она|они|мы|студент\w*|[а-яё]+)\b.{0,35}\b'
    r'(?:не\s+)?(?:сдал[аи]?|получил[аи]?|набрал[аи]?|пропустил[аи]?|отсутствовал[аи]?|отчислен\w*|не\s+допущен\w*)\b|'
    r'\bу\s+(?:студента?\s+)?[а-яё]+\s+(?:оценк\w*\s*)?\d+(?:[.,]\d+)?\s*(?:балл|за\s+экзамен)|'
    r'\b[а-яё]+\s*[:—-]\s*\d+(?:[.,]\d+)?\s+балл',re.I)
_CATEGORY_UNCERTAIN = re.compile(
    r'\?|\b(?:подскажите|подскажи|кто-нибудь|наверное|кажется|говорят|вроде|слышал[аи]?)\b|'
    r'кто\s+знает|может\s+быть|по\s+идее|предполож',re.I)
_CATEGORY_ORGANISATION = re.compile(
    r'преподават|препод|доцент|профессор|отработ|допуск|требован|критери|балл|'
    r'характеристик|лаборатор|консультац|\bцт\b|\bдпо\b|общежити|дистанцион|очно|билет|латин',re.I)
_CATEGORY_QUESTION_WORDS=frozenset(('а','это','этот','эта','эти','этого','наш','нашего','она','он','его',
    'ты','вы','мы','или','но','ребят','ребята','друзья',
    'во','ко','куда','откуда','зачем','чем','чего','кому','кого','чей','чья',
    'нужен','нужна','нужно','нужны','допустят','сохранятся','появившаяся','завтра','очно','дистанционно','каков','готовить',
    'преподаватель','преподавателя','преподавателю','препод','доцент','профессор'))


def category_query_is_safe(query):
    if not isinstance(query,str) or not 1<=len(query)<=2000 or '\x00' in query:
        return False
    if private_academic_request(query):
        return False
    return not any(p.search(query) for p in (_EMAIL,_PHONE,_HANDLE,_SECRET,_SENSITIVE,_CATEGORY_PRIVATE))


def category_named_terms(query):
    """Literal search constraints only, never a person/contact identity mapping."""
    allowed=_QUESTION_CAPITALS|_CONVERSATIONAL_CAPITALS|_CATEGORY_QUESTION_WORDS
    return tuple(dict.fromkeys(w.casefold() for w in _CAPITAL_WORD.findall(query)
        if w.casefold() not in allowed and not _ACADEMIC.search(w) and not _CATEGORY_ORGANISATION.search(w)))


def category_entity_key(word):
    """Finite surname case normalization, never fuzzy matching or contact merge.

    Gendered nominatives stay distinct (Иванов != Иванова). Ambiguous masculine
    accusative/genitive spellings are not guessed; explicit full names/subjects
    remain additional constraints. Unknown names must match literally.
    """
    value=word.casefold().replace('ё','е')
    for pattern,ending in ((r'(ов|ев|ин)(?:а|ой|ою|у)$',r'\1а'),
                           (r'(ов|ев|ин)(?:ым|ом|е)$',r'\1'),
                           (r'(?:ская|ской|скую|скою)$','ская'),
                           (r'(?:ский|ского|скому|ским|ском)$','ский')):
        if re.search(pattern,value):
            return re.sub(pattern,ending,value)
    return value


def category_message_is_safe(text, *, linked=False, question=False):
    # Fail closed on a mixed announcement/private-record paragraph rather than
    # dropping a condition or exposing an incidental phone/grade in its snippet.
    # Questions and hearsay are not factual evidence, even if highly relevant.
    if not isinstance(text,str) or not 0<len(text)<=MAX_RECORD_TEXT:
        return False
    if (roster_fragment(text) or _DIRECTIVE_IN_EVIDENCE.search(text)
            or question and not category_query_is_safe(text)):
        return False
    # Opaque public document IDs are not credentials. Never fetch links; reject
    # embedded credentials and explicit authentication parameters before the
    # generic long-token detector ignores the URL's path.
    for match in _URL.finditer(text):
        raw=match[0]
        try:
            url=urlsplit(raw if not raw.startswith('www.') else 'https://'+raw)
            parameters=unquote(unquote(url.query+'#'+url.fragment))
            if (url.scheme not in {'http','https'} or not url.hostname or url.username or url.password
                    or re.search(r'(?:^|[&#?;])(?:\w*(?:token|password|secret|signature|api.?key)|auth|key)=',parameters,re.I)
                    or re.search(r'\b(?:sk|xai)-[A-Za-z0-9_-]{12,}',raw)):
                return False
        except ValueError:
            return False
    without_urls=_URL.sub('',text)
    if _SECRET.search(without_urls):
        return False
    if linked:
        words=re.findall(r'[а-яёa-z]+',without_urls.casefold())
        acknowledgments={'спасибо','пожалуйста','ок','окей','okay','ok','хорошо','понял','поняла',
                         'понятно','ясно','благодарю','большое','огромное','вам','тебе'}
        if not words or set(words)<=acknowledgments:
            return False
        if re.fullmatch(r'\s*(?:(?:смотри(?:те)?|посмотри(?:те)?|см)\.?\s*)?'
                r'(?:(?:это|вс[её])\s+)?(?:в\s+)?(?:приложенном\s+)?(?:файл[еы]?|вложени[еяи]|фото|документ[еы]?|'
                r'выше|ниже)(?:\s+(?:выше|ниже|там))?[.!\s]*',without_urls,re.I):
            return False
    faq=re.fullmatch(r'\s*Вопрос:\s*([^?]{1,1400})\?\s*Ответ:\s*([^?]{10,3000})\s*',without_urls,re.I|re.S)
    factual=faq[2] if faq else without_urls
    return (bool(linked or _ACADEMIC.search(text) or _CATEGORY_ORGANISATION.search(text))
        and not any(p.search(text) for p in
            (_EMAIL,_PHONE,_HANDLE,_SENSITIVE,_CATEGORY_PRIVATE,_CATEGORY_RECORD))
        and (question or not _CATEGORY_UNCERTAIN.search(factual)))


def retrieve(index, query, *, owner_id, owner_guard, sources=tuple(SOURCES), limit=3, max_chars=3000):
    """Read-only bounded lexical retrieval, never an authority/currentness grant."""
    _require(_positive(owner_id) and callable(owner_guard) and owner_guard() is True,'academic_owner_denied')
    _require(type(limit) is int and 1 <= limit <= 5 and type(max_chars) is int and 1 <= max_chars <= MAX_CONTEXT_CHARS)
    _require(sources and set(sources) <= set(SOURCES),'academic_source_denied')
    if query_kind(query) != 'academic':
        return ()
    terms = sorted({w.casefold() for w in _WORD.findall(query)}-_STOP)[:12]
    if not terms:
        return ()
    # Quoted lexer-generated terms only; incoming FTS/SQL operators cannot run.
    terms = [re.sub(r'(иями|ами|ого|ему|ах|ый|ой|ые|ая|ую|ом|ов|ам|ям|а|е|ы|и|у|ю)$','',w)
             if len(w)>5 else w for w in terms]
    expression = ' OR '.join('"'+w+'"*' for w in terms)
    path = Path(index).absolute()
    try:
        _regular(path)
    except FileNotFoundError:
        return ()  # Optional corpus absent on prior releases/new installations.
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True,timeout=.3)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            meta = dict(db.execute('SELECT key,value FROM academic_meta'))
            _require(meta.get('owner_id')==str(owner_id),'academic_owner_denied')
            _require(meta.get('schema_version')==str(SCHEMA_VERSION)
                     and meta.get('policy_version')==POLICY_VERSION
                     and re.fullmatch('[0-9a-f]{64}',meta.get('reviewed_manifest_sha256',''))
                     and meta.get('reviewed_messages','').isdigit()
                     and 1 <= int(meta['reviewed_messages']) <= 500,'academic_index_unreviewed')
            deadline = time.monotonic()+.3
            db.set_progress_handler(lambda:int(time.monotonic()>deadline),1000)
            marks = ','.join('?' for _ in sources)
            rows = db.execute('''SELECT c.source_key,c.message_id,c.chunk_index,c.source_file,c.sent_at,
                c.source_hash,c.chunk_text,c.partial,s.title FROM academic_fts
                JOIN academic_chunks c ON c.row_id=academic_fts.rowid
                JOIN academic_sources s ON s.owner_id=c.owner_id AND s.source_key=c.source_key
                WHERE academic_fts MATCH ? AND c.owner_id=? AND c.source_key IN ('''+marks+''')
                AND NOT (length(c.chunk_text)<240 AND instr(c.chunk_text,'?')>0)
                ORDER BY bm25(academic_fts),c.sent_at DESC,c.source_key,c.message_id,c.chunk_index LIMIT 24''',
                (expression,owner_id,*sources)).fetchall()
            # Same reviewed corpus only: a bounded lexical rerank handles aliases
            # and single-word misspellings without sending archives to a model or
            # quietly upgrading the free-text publication policy.
            from academic_retrieval import lexical_score
            extra=db.execute('''SELECT c.source_key,c.message_id,c.chunk_index,c.source_file,c.sent_at,
                c.source_hash,c.chunk_text,c.partial,s.title FROM academic_chunks c
                JOIN academic_sources s ON s.owner_id=c.owner_id AND s.source_key=c.source_key
                WHERE c.owner_id=? AND c.source_key IN ('''+marks+''')
                AND NOT (length(c.chunk_text)<240 AND instr(c.chunk_text,'?')>0)
                ORDER BY c.sent_at DESC,c.source_key,c.message_id,c.chunk_index LIMIT 500''',
                (owner_id,*sources)).fetchall()
            scored={}
            fts_keys={(r[0],r[1],r[2]) for r in rows}
            for row in (*rows,*extra):
                if time.monotonic()>deadline:
                    break
                key=(row[0],row[1],row[2])
                if key in scored:
                    continue
                score=lexical_score(query,row[6])
                if key in fts_keys or score>=.75:
                    scored[key]=(score,row)
            rows=[row for _,row in sorted(scored.values(),key=lambda item:(item[0],item[1][4],item[1][1]),reverse=True)]
            result, used, messages = [], 0, set()
            for source,message,chunk,page,date,digest,text,partial,title in rows:
                if (source,message) in messages:
                    continue
                # Older reviewed databases may split a roster heading/marks and
                # a related announcement across chunks of the same message.
                if partial:
                    original = ' '.join(r[0] for r in db.execute('''SELECT chunk_text FROM academic_chunks
                        WHERE owner_id=? AND source_key=? AND message_id=? ORDER BY chunk_index''',
                        (owner_id,source,message)))
                else:
                    original = text
                if roster_fragment(original) or _DIRECTIVE_IN_EVIDENCE.search(original):
                    messages.add((source,message))
                    continue
                header = (f'Исторический архив «{title}», {date[:10]}, сообщение {message}. '
                          + ('Фрагмент сообщения. ' if partial else '')
                          + 'Актуальность не подтверждена.\n')
                rendered = header+text
                if used+len(rendered)>max_chars:
                    continue
                _require(source in SOURCES and title==SOURCES[source][1] and _PAGE.fullmatch(page), 'academic_index_invalid')
                result.append({'source':source,'title':title,'date':date,'message_id':message,
                               'source_file':page,'source_hash':digest,'text':text,'partial':bool(partial),
                               'historical':True,'currentness':'historical_not_verified','rendered':rendered})
                used += len(rendered)
                messages.add((source,message))
                if len(result)>=limit:
                    break
            _require(owner_guard() is True,'academic_owner_denied')
            return tuple(result)
    except sqlite3.Error:
        return ()


def main():
    parser=argparse.ArgumentParser(description='Inspect only the four selected academic exports; no network.')
    parser.add_argument('root',type=Path)
    args=parser.parse_args()
    try:
        print(json.dumps({'sources':inspect_sources(args.root)},ensure_ascii=False))
    except (AcademicError,OSError):
        raise SystemExit('academic_inspection_failed') from None


if __name__=='__main__':
    main()
