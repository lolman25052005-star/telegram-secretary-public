"""Bounded exact-name lookup at the university and an optional owner-supplied roster."""
from dataclasses import dataclass
from datetime import date, timedelta
from html.parser import HTMLParser
import json
import os
import re
import stat
from urllib.parse import urlsplit, urljoin

import httpx

DIRECTORY = 'https://www.sechenov.ru/univers/about_lecturer/search/'
_HOST = 'www.sechenov.ru'
_PROFILE = re.compile(r'/univers/(?:about_lecturer|all)/[1-9]\d{0,9}/\Z')
_NAME = re.compile(r'[а-яё]{2,45}(?:-[а-яё]{2,45})?(?: [а-яё]{2,45}(?:-[а-яё]{2,45})?){0,3}', re.I)
_INITIALS = re.compile(r'([а-яё]{2,45}(?:-[а-яё]{2,45})?)\s+([а-яё])\.?\s*([а-яё])?\.?', re.I)
_MAIL = re.compile(r'[a-z0-9][a-z0-9._+-]{0,60}@(staff\.)?sechenov\.ru\Z', re.I)
LOCAL_SOURCE = '/run/secrets/teacher_directory'
_LIMIT = 1_048_576


class TeacherDirectoryUnavailable(ValueError):
    """Only fixed reason codes leave the lookup."""


@dataclass(frozen=True)
class Teacher:
    full_name: str
    department: str
    email: str
    source_url: str


def institutional_email(value):
    return isinstance(value, str) and _MAIL.fullmatch(value) is not None and '..' not in value


def normal(value):
    return ' '.join(value.casefold().replace('ё', 'е').split())


def official_url(address):
    p = urlsplit(address)
    return p.scheme == 'https' and p.netloc == _HOST and not p.query and not p.fragment and bool(_PROFILE.fullmatch(p.path))


class _DirectoryPage(HTMLParser):
    """Read the staff search form, profile links, and explicitly labeled profile fields."""
    def __init__(self):
        super().__init__()
        self.forms = []
        self.form = None
        self.links = []
        self.link = None
        self.title = []
        self.in_title = False
        self.words = []

    def handle_starttag(self, name, attrs):
        a = dict(attrs)
        if name == 'form':
            self.form = {'action': a.get('action') or DIRECTORY, 'method': (a.get('method') or 'get').upper()}
        elif name == 'input' and self.form is not None:
            if 'фио' in (a.get('placeholder') or '').casefold() and re.fullmatch(r'[\w\[\]-]{1,60}', a.get('name') or ''):
                self.form['field'] = a['name']
        elif name == 'a':
            self.link = [urljoin(DIRECTORY, a.get('href') or ''), []]
        elif name == 'h1':
            self.in_title = True

    def handle_endtag(self, name):
        if name == 'form' and self.form is not None:
            self.forms.append(self.form)
            self.form = None
        elif name == 'a' and self.link is not None:
            self.links.append((self.link[0], ' '.join(self.link[1])))
            self.link = None
        elif name == 'h1':
            self.in_title = False

    def handle_data(self, data):
        data = ' '.join(data.split())
        if not data:
            return
        if self.in_title:
            self.title.append(data)
        if self.link is not None:
            self.link[1].append(data)
        self.words.append(data)


def _fetch(url, *, params=None, method='GET'):
    try:
        with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
            kwargs = {'params': params} if method == 'GET' else {'data': params}
            with client.stream(method, url, headers={'User-Agent': 'TelegramSecretary/1.0 university staff lookup',
                                                     'Accept': 'text/html'}, **kwargs) as res:
                if res.status_code != 200 or 'text/html' not in res.headers.get('content-type', '').casefold():
                    raise TeacherDirectoryUnavailable('university_unavailable')
                content = bytearray()
                for chunk in res.iter_bytes(chunk_size=16_384):
                    if len(content) + len(chunk) > _LIMIT:
                        raise TeacherDirectoryUnavailable('directory_too_large')
                    content.extend(chunk)
                encoding = res.encoding or 'utf-8'
                return content.decode(encoding)
    except (httpx.HTTPError, UnicodeError, LookupError):
        raise TeacherDirectoryUnavailable('university_unavailable') from None


def _parse(html):
    p = _DirectoryPage()
    p.feed(html)
    p.close()
    return p


def _profile(page, url):
    name = ' '.join(page.title)
    if not _NAME.fullmatch(name) or len(name.split()) < 2:
        return None
    labels = [i for i, w in enumerate(page.words) if w.casefold().rstrip(':') == 'адрес электронной почты']
    if len(labels) != 1:
        return None
    email = next(iter(page.words[labels[0]+1:labels[0]+2]), '').strip().casefold()
    if not institutional_email(email):
        return None
    departments = []
    work = False
    for line in page.words[labels[0]+2:]:
        if line.casefold().startswith('работает в следующих подразделениях'):
            work = True
        elif work:
            if line.casefold().startswith(('категория персонала', 'уровень образования', 'возврат к списку')):
                break
            if line.casefold().startswith(('кафедра ', 'институт ', 'центр ')) and len(line) <= 220:
                departments.append(line)
    return Teacher(name, ', '.join(dict.fromkeys(departments))[:240], email, url)


def _roster(path):
    if not path:
        return []
    try:
        # Ops mounts this one read-only protected file. Request data never supplies its path.
        if path != LOCAL_SOURCE or os.name != 'posix':
            raise ValueError
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid not in (0, os.geteuid()) or st.st_mode & 0o077 or st.st_nlink != 1:
                raise ValueError
            raw = f.read(_LIMIT+1)
        if len(raw)>_LIMIT:
            raise ValueError
        data = json.loads(raw)
        checked = date.fromisoformat(data['verified_on'])
        if not date.today()-timedelta(days=180) <= checked <= date.today():
            raise ValueError
        entries = data['teachers']
        if not isinstance(entries, list) or len(entries)>5000:
            raise ValueError
        result=[]
        for e in entries:
            if (not isinstance(e, dict) or not _NAME.fullmatch(e['full_name']) or len(e['full_name'].split())<2
                    or not isinstance(e['department'],str) or not 1<=len(e['department'])<=240
                    or any(ord(ch)<32 for ch in e['department']) or not institutional_email(e['email'])):
                raise ValueError
            result.append(Teacher(e['full_name'],e['department'],e['email'].casefold(),'owner:staff-directory'))
        return result
    except (TypeError, KeyError, ValueError, OSError):
        raise TeacherDirectoryUnavailable('owner_directory_invalid') from None


class TeacherDirectory:
    def __init__(self, *, fetch=_fetch, roster=None, index=None):
        from teacher_index import TeacherIndex
        self.fetch=fetch
        self.roster=roster if roster is not None else lambda: _roster(os.getenv('SECRETARY_TEACHER_DIRECTORY_FILE'))
        self.index=index if index is not None else TeacherIndex()

    @property
    def ready(self):
        # A live lookup can still be unavailable when the university declines a request.
        return True

    def lookup(self, name):
        if not isinstance(name,str) or len(name)>145:
            return []
        name=' '.join(name.split())
        initials = None if _NAME.fullmatch(name) else _INITIALS.fullmatch(name)
        if not initials and not _NAME.fullmatch(name):
            return []
        search = initials[1] if initials else name
        lookup=normal(search).split()
        def matches(full):
            words = normal(full).split()
            if initials:
                required = [normal(v) for v in initials.groups()[1:] if v]
                return bool(words and words[0] == lookup[0]) and [w[0] for w in words[1:1+len(required)]] == required
            return words[:len(lookup)]==lookup
        local=[p for p in (*self.roster(), *self.index.lookup(search)) if matches(p.full_name)]
        if local:
            unique = {(p.full_name, p.department, p.email): p for p in local}
            if len(unique) > 12:
                raise TeacherDirectoryUnavailable('full_name_required')
            return list(unique.values())
        if self.index.unlisted(search, matches):
            return []
        page=_parse(self.fetch(DIRECTORY))
        forms=[f for f in page.forms if f.get('field')]
        if len(forms)!=1:
            raise TeacherDirectoryUnavailable('university_search_unavailable')
        form=forms[0]
        action=urljoin(DIRECTORY,form['action'])
        if action!=DIRECTORY or form['method'] not in ('POST','GET'):
            raise TeacherDirectoryUnavailable('university_search_changed')
        result=_parse(self.fetch(DIRECTORY,params={form['field']:search},method=form['method']))
        urls=list(dict.fromkeys(url for url,label in result.links if official_url(url) and matches(label)))
        # A broad surname with more results requires a more precise name.
        if len(urls)>8 or any('PAGEN_' in url for url,_ in result.links):
            raise TeacherDirectoryUnavailable('full_name_required')
        hits=[]
        for url in urls:
            person=_profile(_parse(self.fetch(url)),url)
            if person and matches(person.full_name):
                hits.append(person)
        return hits

    def verify(self, person):
        if not isinstance(person, Teacher) or not institutional_email(person.email):
            return False
        if person.source_url=='owner:staff-directory':
            return person in self.roster()
        if not official_url(person.source_url):
            return False
        if person in self.index.lookup(person.full_name):
            return True
        return _profile(_parse(self.fetch(person.source_url)),person.source_url)==person
