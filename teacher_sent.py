"""Read-only, bounded evidence from the owner's Sent folders. No bodies leave the lookup."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime
import imaplib
import json
import os
from pathlib import Path
import re
import ssl
import stat
import tempfile
import time

DAYS = 30
MAX_CANDIDATES = 8
MAX_MAIL = 96_000
SOURCES = {'university': ('Учебная почта', 'imap.mail.ru', {'student.sechenov.ru'}),
           'yandex': ('Яндекс', 'imap.yandex.ru', {'yandex.ru', 'ya.ru', 'yandex.com', 'yandex.kz', 'yandex.by'})}
DIRECTORY = Path('/run/teacher-sent')
# Keep an IMAP query inside the time/rate limits even if the credential is unusable.
IMAP_TIMEOUT = 5
RUSSIAN_SENT = b'&'+base64.b64encode('Отправленные'.encode('utf-16be')).rstrip(b'=').replace(b'/',b',')+b'-'


@dataclass(frozen=True)
class Check:
    source: str
    status: str  # matched / possible / no_match / incomplete / disconnected


@dataclass(frozen=True)
class Account:
    address: str = field(repr=False)
    password: str = field(repr=False)


def account(source, raw):
    if source not in SOURCES or not isinstance(raw, dict) or set(raw) != {'address', 'password'}:
        raise ValueError('invalid_mail_account')
    addr, secret = raw['address'], raw['password']
    if (not isinstance(addr, str) or not re.fullmatch(r'[A-Za-z0-9._+-]{1,64}@[A-Za-z0-9.-]{1,126}',addr)
            or addr.rsplit('@',1)[1].lower() not in SOURCES[source][2]
            or not isinstance(secret,str) or not 1 <= len(secret) <= 256
            or any(ord(c)<32 or ord(c)==127 for c in secret)):
        raise ValueError('invalid_mail_account')
    return Account(addr.casefold(), secret)


def load_account(source):
    path=DIRECTORY/(source+'.json')
    fd=os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd,'rb') as stream:
        mode=os.fstat(stream.fileno())
        if (not stat.S_ISREG(mode.st_mode) or mode.st_mode & 0o077 or mode.st_uid not in {0,os.geteuid()}
                or not 1<=mode.st_size<=4096):
            raise ValueError('invalid_mail_account_file')
        return account(source,json.loads(stream.read(4097)))


def question_evidence(subject, body, question):
    from teacher_correspondence import PRIVATE, SIGNATURE, _SUBJECTS, question_text
    expected=question_text(question)
    if not expected:
        return 'no_match'
    # Only an independently composed, recognizable organizational question counts.
    # A generic subject, surname, coinciding course or quoted old thread is insufficient.
    # The owner's standard introduction/signature includes his group number.
    # Only remove full identity lines from his own body. A group, date or
    # individual reference anywhere else still excludes the message.
    cleaned, signatures = re.subn(
        r'(?im)^[ \t]*(?:'+re.escape(SIGNATURE)+r'|'
        r'(?:меня зовут Виктор (?:Иоанович )?Герасимов,[ \t]*)?(?:я[ \t]+)?староста группы 701-151|'
        r'с уважением,[ \t]*Виктор (?:Иоанович )?Герасимов,[ \t]*(?:староста группы )?701-151)'
        r'[.!]?[ \t]*\r?$', '', body[:18_000].replace('\r\n','\n'))
    source='\n'.join((subject, cleaned))[:18_000]
    # Even an exact question in a dated or individual letter is only a reason
    # for private review. Its contents and recipients never leave this lookup.
    qualified = signatures or PRIVATE.search(source) or re.search(
        r'\b(?:курс[аеуы]?|групп[аеуы]|сегодня|завтра|вчера|понедельник\w*|вторник\w*|сред[уе]|'
        r'четверг\w*|пятниц\w*|суббот\w*|воскресень\w*)\b|\d',source,re.I)
    course=expected.partition(' по ')[2].rstrip('?')
    courses={_SUBJECTS[m[1].casefold()] for m in re.finditer(
        r'\bпо ('+'|'.join(map(re.escape,sorted(_SUBJECTS,key=len,reverse=True)))+r')\b',source,re.I)}
    if course and courses and courses!={course}:return 'no_match'
    possible=False
    timing=r'\b(?:когда|во сколько|в какое время|в какой день|какого числа)\b'
    event=next((root for root in ('отработ','пересда','консультаци','экзамен','зач[её]т','семинар',
                                  'коллоквиум','аттестаци','лекци') if re.search(r'\b'+root,expected,re.I)),None)
    fragments=re.split(r'[?!.:\n]+',source)
    for phrase in fragments:
        if phrase.lstrip().startswith('>'):
            continue
        phrase=re.sub(r'^(?:здравствуйте|добрый день|добрый вечер|приветствую)[,! ]+', '', phrase.strip(),flags=re.I)
        if question_text(phrase)==expected:
            return 'possible' if qualified else 'matched'
        if (not qualified and event and not re.search(r'\b(?:студент\w*|студентк\w*|мо[йяию]|индивидуальн\w*)\b',phrase,re.I)
                and re.search(timing,expected,re.I) and re.search(timing,phrase,re.I)
                and re.search(r'\b'+event,phrase,re.I)):
            possible=True
    return 'possible' if possible else 'no_match'


def matches_question(subject,body,question):
    return question_evidence(subject,body,question)=='matched'


def manual_envelope(headers, owner, teacher):
    """Direct owner-authored mail only. Copies and replies can only prompt review."""
    def addr(key):
        vals=headers.get(key,[])
        addresses=getaddresses(vals)
        return addresses[0][1].casefold() if len(vals)==len(addresses)==1 else ''
    if (addr('from')!=owner or addr('to')!=teacher or any(key in headers for key in
            ('bcc','resent-from','x-secretary-request','list-id','x-forwarded-message-id'))
            or any(k in headers and addr(k)!=owner for k in ('sender','reply-to'))
            or len(headers.get('subject',[]))!=1):
        return None
    subject=headers['subject'][0]
    if re.search(r'(?:^|:)\s*(?:fw|fwd|пересылка)\s*:|\[TS-',subject,re.I):
        return None
    if (any(k in headers for k in ('cc','in-reply-to','references'))
            or re.match(r'^\s*(?:re|ответ)\s*:',subject,re.I)):
        return 'review'
    return 'direct'


def sent_folder(conn):
    result, rows=conn.list()
    if result!='OK' or not rows or len(rows)>300:
        raise ValueError('sent_folder_unavailable')
    flagged=[];named=[]
    for row in rows:
        if not isinstance(row,bytes) or len(row)>1200:
            continue
        m=re.fullmatch(rb'\(([^)]*)\) (?:"[^"]*"|NIL) ("[^"\r\n]{1,256}"|[^\s"()]{1,256})',row)
        if not m or b'\\noselect' in m[1].lower().split():continue
        if b'\\sent' in m[1].lower().split():flagged.append(m[2])
        # Some older Mail/Yandex LIST responses omit special-use attributes.
        if m[2].strip(b'"').lower() in {b'sent',b'sent items',RUSSIAN_SENT.lower()}:named.append(m[2])
    folders=flagged or named
    if len(folders)!=1 or conn.select(folders[0],readonly=True)[0]!='OK':
        raise ValueError('sent_folder_unavailable')


def open_imap(source, credentials):
    con=imaplib.IMAP4_SSL(SOURCES[source][1],993,ssl_context=ssl.create_default_context(),timeout=IMAP_TIMEOUT)
    try:
        login=credentials.address.partition('@')[0] if source=='yandex' else credentials.address
        con.login(login,credentials.password)
        sent_folder(con)
    except Exception:
        con.shutdown()
        raise
    return con


def install_account(source, raw):
    """Run as the bot's non-root UID in a short-lived provisioner with this directory writable."""
    credentials=account(source,raw)
    with open_imap(source,credentials):
        pass
    directory=DIRECTORY.stat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077 or directory.st_uid!=os.geteuid():
        raise ValueError('invalid_mail_account_directory')
    fd,name=tempfile.mkstemp(prefix='.'+source+'-',dir=DIRECTORY)
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as output:
            json.dump(raw,output)
            output.flush()
            os.fsync(output.fileno())
            os.fchmod(output.fileno(),0o400)
        os.replace(name,DIRECTORY/(source+'.json'))
    finally:
        Path(name).unlink(missing_ok=True)


def _imap_match(raw, owner, teacher, question):
    msg=BytesParser(policy=policy.default).parsebytes(raw)
    headers={k.casefold():[str(v) for v in msg.get_all(k,[])] for k in msg.keys()}
    mode=manual_envelope(headers,owner,teacher)
    if not mode:
        return 'no_match'
    primary=msg.get_body(preferencelist=('plain','html'))
    text=''
    if primary and not primary.get_filename() and primary.get_content_disposition()!='attachment':
        text=primary.get_content()
        if not isinstance(text,str):
            return False
        if primary.get_content_subtype()=='html':
            from teacher_gmail import _ReplyHTML
            parser=_ReplyHTML()
            parser.feed(text);parser.close()
            text=parser.text()
    # Cut quoted, forwarded and signed text, just as on the Gmail route.
    text=re.split(r'(?im)^\s*(?:>|-{2,}|on .+wrote:|от кого\s*:|from\s*:|.+(?:писал[аи]?|написал[аи]?)\s*:)',text,maxsplit=1)[0]
    return manual_evidence(mode,str(msg['subject']),text,question)


def manual_evidence(mode, subject, body, question):
    # A reply's subject can be inherited from someone else's message.
    if mode=='review':
        return 'possible' if question_evidence('',body,question)!='no_match' else 'no_match'
    return question_evidence(subject,body,question)


def imap_check(source, teacher, question):
    label=SOURCES[source][0]
    try:
        credentials=load_account(source)
    except FileNotFoundError:
        return Check(label,'disconnected')
    except (OSError,ValueError):
        return Check(label,'incomplete')
    try:
        with open_imap(source,credentials) as conn:
            deadline=time.monotonic()+10
            start=datetime.now(timezone.utc)-timedelta(days=DAYS)
            months='Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
            since=f'{start.day:02}-{months[start.month-1]}-{start.year}'
            result,hits=conn.uid('SEARCH',None,'UNDELETED','SINCE',since,'TO','"'+teacher+'"')
            if result!='OK' or not hits or not isinstance(hits[0],bytes):
                raise ValueError
            ids=hits[0].split()
            complete=len(ids)<=MAX_CANDIDATES
            possible=False
            for uid in reversed(ids[-MAX_CANDIDATES:]):
                remaining=deadline-time.monotonic()
                if remaining<1:return Check(label,'incomplete')
                conn.sock.settimeout(min(IMAP_TIMEOUT,remaining))
                if not uid.isdigit():raise ValueError
                result,response=conn.uid('FETCH',uid,'(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO CC BCC SENDER REPLY-TO SUBJECT '
                    'RESENT-FROM REFERENCES IN-REPLY-TO LIST-ID X-SECRETARY-REQUEST X-FORWARDED-MESSAGE-ID)]<0.16000>)')
                if result!='OK':raise ValueError
                part=next((r for r in response if isinstance(r,tuple) and len(r)==2),None)
                stamp=re.search(rb'INTERNALDATE "([^"]{18,35})"',part[0]) if part else None
                if not stamp or not part[1] or len(part[1])>=16000:
                    complete=False
                    continue
                sent_at=parsedate_to_datetime(stamp[1].decode('ascii').replace('-',' ',2).strip())
                if sent_at.tzinfo is None:
                    complete=False
                    continue
                if not start<=sent_at<=datetime.now(timezone.utc):continue
                hdr=BytesParser(policy=policy.default).parsebytes(part[1],headersonly=True)
                headers={k.casefold():[str(v) for v in hdr.get_all(k,[])] for k in hdr.keys()}
                if not manual_envelope(headers,credentials.address,teacher):continue
                result,response=conn.uid('FETCH',uid,'(RFC822.SIZE BODY.PEEK[]<0.96000>)')
                if result!='OK':raise ValueError
                literal=next((r for r in response if isinstance(r,tuple) and len(r)==2),None)
                size=re.search(rb'\bRFC822\.SIZE (\d+)',literal[0]) if literal else None
                if not size or int(size[1])!=len(literal[1]) or len(literal[1])>MAX_MAIL:
                    complete=False
                    continue
                evidence=_imap_match(literal[1],credentials.address,teacher,question)
                if evidence=='matched':return Check(label,'matched')
                possible |= evidence=='possible'
            return Check(label,'possible' if possible else 'no_match' if complete else 'incomplete')
    except (OSError,ValueError,UnicodeError,imaplib.IMAP4.error):
        return Check(label,'incomplete')


def source_status(source):
    try:
        credentials=load_account(source)
        with open_imap(source,credentials):
            return 'readable'
    except FileNotFoundError:
        return 'disconnected'
    except (OSError,ValueError,imaplib.IMAP4.error):
        return 'unavailable'


async def print_status():
    """Operator-only read-only probe: no message IDs, names, addresses or content."""
    import asyncio
    import sqlite3
    from contextlib import closing
    from google_runtime import configured_identity, read_bundle
    from google_client import GoogleClient
    from owner_commands import configured_owner
    from storage import DB_PATH
    from teacher_gmail import TeacherGmail
    client=None
    stage='gmail'
    try:
        email,_=configured_identity()
        client=GoogleClient(read_bundle(os.environ['GOOGLE_CREDENTIALS_FILE']))
        await client.verify_account()
        await client.list_messages(label_id='SENT',max_results=1)
        print('gmail_sent=readable gmail_send_scope='+str(bool(client.teacher_send_ready)).lower())
        stage='existing_case'
        uri=Path(DB_PATH).resolve().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(uri,uri=True,timeout=2)) as db:
            row=db.execute("""SELECT id,email,gmail_id,thread_id FROM teacher_cases WHERE owner=?
                AND created>? AND gmail_id<>'' AND thread_id<>'' ORDER BY created DESC LIMIT 1""",
                (configured_owner(),time.time()-DAYS*86400)).fetchone()
        receipt='no_recent_case'
        if row:
            match=await TeacherGmail.find_sent_in(client,owner=email,request_id=row[0],teacher_email=row[1])
            receipt='verified' if match and (match.message_id,match.thread_id)==tuple(row[2:]) else 'unverified'
        print('existing_case_receipt='+receipt)
    except Exception:
        print(stage+'=unavailable')
    finally:
        if client:await client.close()
    for source,result in zip(SOURCES,await asyncio.gather(*(asyncio.to_thread(source_status,s) for s in SOURCES))):
        print(source+'_sent='+result)


if __name__=='__main__':
    import sys
    if sys.argv[1:]==['--status']:
        import asyncio
        asyncio.run(print_status())
        raise SystemExit
    try:
        source,=sys.argv[1:]
        install_account(source,json.loads(sys.stdin.buffer.read(4097)))
    except Exception:
        raise SystemExit('Sent mailbox verification or installation failed; credentials were not replaced.') from None
    print('Sent folder verified; credentials installed.')
