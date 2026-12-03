"""Local catalog of published university work contacts and a resumable, paced refresh."""
import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
from urllib.parse import parse_qs, urlsplit

from teacher_directory import DIRECTORY, Teacher, TeacherDirectoryUnavailable
from teacher_directory import _NAME, _fetch, _parse, _profile, institutional_email, normal, official_url

DEFAULT = '/run/teacher-directory/teachers.sqlite3'
MAX_AGE = 90
SCHEMA = """
CREATE TABLE IF NOT EXISTS profile(
    source_url TEXT PRIMARY KEY, full_name TEXT NOT NULL, normalized TEXT NOT NULL,
    department TEXT NOT NULL, email TEXT NOT NULL, reviewed TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS lookup ON profile(normalized);
CREATE TABLE IF NOT EXISTS progress(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS unlisted(full_name TEXT PRIMARY KEY, department TEXT NOT NULL, source_url TEXT NOT NULL, reviewed TEXT NOT NULL);
"""
UPSERT = """INSERT INTO profile VALUES(?,?,?,?,?,?) ON CONFLICT(source_url) DO UPDATE SET
    full_name=excluded.full_name, normalized=excluded.normalized, department=excluded.department,
    email=excluded.email, reviewed=excluded.reviewed WHERE excluded.reviewed >= profile.reviewed"""


def _today():
    return datetime.now(timezone.utc).date()


def _valid_person(person):
    return (official_url(person.source_url) and _NAME.fullmatch(person.full_name)
            and len(person.full_name.split()) >= 2 and institutional_email(person.email)
            and isinstance(person.department, str) and len(person.department) <= 240
            and not any(ord(c) < 32 for c in person.department))


def _store(conn, person, when):
    if not _valid_person(person):
        raise ValueError('invalid_profile')
    conn.execute(UPSERT, (person.source_url, person.full_name, normal(person.full_name), person.department,
                          person.email.lower(), when.isoformat()))


@contextmanager
def _db(path, *, write=False):
    path = Path(path).absolute()
    if write and not path.exists():
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(handle)
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode) or (os.name == 'posix' and (st.st_mode & 0o022 or path.parent.stat().st_mode & 0o022)):
        raise ValueError('invalid_catalog')
    conn = sqlite3.connect(path.as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True, timeout=3)
    try:
        if write:
            conn.executescript(SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


class TeacherIndex:
    def __init__(self, path=None):
        self.path = Path(path or os.environ.get('SECRETARY_TEACHER_INDEX', DEFAULT))

    def lookup(self, name):
        if not self.path.exists():
            return []
        start = _today() - timedelta(days=MAX_AGE)
        try:
            with _db(self.path) as conn:
                rows = conn.execute("""SELECT full_name,department,email,source_url FROM profile
                       WHERE (normalized=? OR normalized LIKE ?) AND reviewed BETWEEN ? AND ?
                       ORDER BY full_name, source_url LIMIT 13""",
                       (normal(name), normal(name) + ' %', start.isoformat(), _today().isoformat())).fetchall()
        except (OSError, sqlite3.Error, ValueError):
            raise TeacherDirectoryUnavailable('local_directory_unavailable') from None
        people = [Teacher(*row) for row in rows]
        if len(people) > 12:
            raise TeacherDirectoryUnavailable('full_name_required')
        if not all(_valid_person(p) for p in people):
            raise TeacherDirectoryUnavailable('local_directory_invalid')
        return people

    def import_reviewed(self, feed):
        if not isinstance(feed, dict) or not isinstance(feed.get('teachers'), list) or len(feed['teachers']) > 20_000:
            raise ValueError('invalid_feed')
        with _db(self.path, write=True) as conn:
            for record in feed['teachers']:
                when = date.fromisoformat(record['reviewed'])
                if not _today() - timedelta(days=MAX_AGE) <= when <= _today():
                    raise ValueError('stale_review')
                _store(conn, Teacher(record['full_name'], record['department'], record['email'], record['source_url']), when)
            for record in feed.get('without_email', []):
                person, department, url = (record[k] for k in ('full_name', 'department', 'source_url'))
                when = date.fromisoformat(record['reviewed'])
                link = urlsplit(url)
                if (not _NAME.fullmatch(person) or not department or len(department)>240
                        or not _today()-timedelta(days=MAX_AGE) <= when <= _today()
                        or (not official_url(url) and not (
                            link.scheme == 'https' and link.netloc == 'sechenovclinic.ru'
                            and re.fullmatch(r'/hospitals/[a-z0-9/-]{1,300}/', link.path)
                            and not link.query and not link.fragment))):
                    raise ValueError('invalid_unlisted_profile')
                conn.execute('INSERT OR REPLACE INTO unlisted VALUES(?,?,?,?)', (person, department, url, when.isoformat()))
        return len(feed['teachers'])

    def unlisted(self, name, matches):
        if not self.path.is_file():
            return False
        with _db(self.path) as conn:
            rows = conn.execute('SELECT full_name FROM unlisted WHERE reviewed BETWEEN ? AND ?',
                                ((_today()-timedelta(days=MAX_AGE)).isoformat(), _today().isoformat()))
            return any(matches(row[0]) for row in rows)

    def sync_page(self, fetch=_fetch, delay=time.sleep):
        """Commits each verified profile and advances only after completing a directory page."""
        with _db(self.path, write=True) as conn:
            def state(key, default):
                row = conn.execute('SELECT value FROM progress WHERE key=?', (key,)).fetchone()
                return row[0] if row else default

            def save(key, value):
                conn.execute('INSERT OR REPLACE INTO progress VALUES(?,?)', (key, str(value)))
                conn.commit()

            last = state('finished', '')
            if last and date.fromisoformat(last) > _today() - timedelta(days=7):
                return {'up_to_date': True}
            current = int(state('page', '1'))
            if not 1 <= current <= 2000:
                raise ValueError('invalid_cursor')
            params = {'PAGEN_1': str(current)} if current > 1 else None
            page = _parse(fetch(DIRECTORY, params=params))
            urls = list(dict.fromkeys(url for url, _ in page.links if official_url(url)))
            if not 1 <= len(urls) <= 100:
                raise TeacherDirectoryUnavailable('university_list_changed')
            for url in urls:
                previous = conn.execute('SELECT reviewed FROM profile WHERE source_url=?', (url,)).fetchone()
                if previous and previous[0] >= (_today() - timedelta(days=14)).isoformat():
                    continue
                delay(1)
                person = _profile(_parse(fetch(url)), url)
                if person:
                    _store(conn, person, _today())
                else:
                    # Only a completed official response can invalidate a previously published address.
                    conn.execute('DELETE FROM profile WHERE source_url=?', (url,))
                conn.commit()
            pages = set()
            start = urlsplit(DIRECTORY)
            for url, _ in page.links:
                parts = urlsplit(url)
                if (parts.scheme, parts.netloc, parts.path) != (start.scheme, start.netloc, start.path):
                    continue
                values = parse_qs(parts.query).get('PAGEN_1', [])
                if len(values) == 1 and re.fullmatch(r'[1-9][0-9]{0,3}', values[0]):
                    pages.add(int(values[0]))
            if any(p > current for p in pages):
                save('page', current+1)
            else:
                save('page', 1)
                save('finished', _today().isoformat())
            return {'page_checked': current, 'profiles_seen': len(urls), 'more_pages': any(p > current for p in pages)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--import-reviewed', type=Path, metavar='JSON')
    action.add_argument('--sync-page', action='store_true')
    args = parser.parse_args()
    index = TeacherIndex(args.db)
    try:
        if args.sync_page:
            result = index.sync_page()
        else:
            if args.import_reviewed.stat().st_size > 16_777_216:
                raise ValueError('oversize')
            feed = json.loads(args.import_reviewed.read_text(encoding='utf-8'))
            result = {'imported': index.import_reviewed(feed)}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.DatabaseError) as err:
        code = str(err) if isinstance(err, TeacherDirectoryUnavailable) else 'invalid_source_or_catalog'
        parser.exit(1, f'Catalog update stopped ({code}).\n')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
