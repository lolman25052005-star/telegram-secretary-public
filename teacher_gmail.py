"""Scoped Gmail delivery for one student case. No generic mail send entry point."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from email.headerregistry import Address
from email.message import EmailMessage
from email import policy
from email.utils import getaddresses
import re
import time

from google_client import GMAIL_URL, GoogleError, _InertMailHTML
from google_runtime import current_service
from teacher_directory import institutional_email

_CASE = re.compile(r'[A-Za-z0-9_-]{12,80}\Z')
_GID = re.compile(r'[A-Za-z0-9_-]{1,128}\Z')
_RFC = re.compile(r'<[A-Za-z0-9._+-]{1,140}@[A-Za-z0-9.-]{1,120}>\Z')
_HEADERS = ('From','To','Cc','Bcc','Reply-To','Sender','Subject','Message-ID','In-Reply-To','References',
            'Auto-Submitted','X-Autoreply','X-Autorespond','Precedence','List-Id','X-Forwarded-Message-Id',
            'Resent-From','Delivered-To','Authentication-Results','X-Secretary-Request')
_FIELDS='id,threadId,labelIds,internalDate,payload(headers)'


class TeacherMailUnavailable(ValueError):
    pass


class TeacherMailUncertain(ValueError):
    """Do not resubmit. Look up the original sent message or request owner review."""


@dataclass(frozen=True)
class SentMail:
    message_id: str
    thread_id: str
    rfc_id: str


@dataclass(frozen=True)
class TeacherReply:
    message_id: str
    thread_id: str
    text: str
    received_at: float
    from_email: str
    in_reply_to: str


def _headers(message):
    fields=message.get('payload',{}).get('headers',[])
    if not isinstance(fields,list) or len(fields)>300:
        return {}
    headers={}
    for hdr in fields:
        k,v=hdr.get('name'),hdr.get('value')
        if not isinstance(k,str) or not isinstance(v,str) or len(v)>12000:
            return {}
        v=re.sub(r'\r?\n[ \t]+',' ',v)
        if '\n' in v or '\r' in v or '\x00' in v:
            return {}
        headers.setdefault(k.casefold(),[]).append(v.strip())
    return headers


def _one(headers, name):
    vs=headers.get(name,[])
    return vs[0] if len(vs)==1 else ''


def _address(headers, name):
    values=headers.get(name,[])
    if len(values)!=1:
        return ''
    try:
        addresses=getaddresses(values)
    except (ValueError,IndexError):
        return ''
    return addresses[0][1].casefold() if len(addresses)==1 else ''


def _sent(message, owner, destination, request_id=None):
    h=_headers(message)
    if (not _valid_sent_record(message,h) or _address(h,'from')!=owner or _address(h,'to')!=destination
            or 'cc' in h or 'bcc' in h):
        return None
    if request_id:
        if (_one(h,'x-secretary-request')!=request_id or f'[TS-{request_id}]' not in _one(h,'subject')):
            return None
    return SentMail(message['id'],message['threadId'],_one(h,'message-id'))


def _valid_sent_record(message,headers):
    labels=message.get('labelIds',[])
    return (_RFC.fullmatch(_one(headers,'message-id')) and 'SENT' in labels
            and not {'DRAFT','TRASH','SPAM'}.intersection(labels) and _GID.fullmatch(message.get('id',''))
            and _GID.fullmatch(message.get('threadId','')))


def _authenticated(headers, email):
    # Trust the receiver's own authentication verdict; duplicates are ambiguous.
    ars=[value for value in headers.get('authentication-results',[])
         if re.match(r'^mx\.google\.com\s*;',value,re.I)]
    if len(ars)!=1:
        return False
    domain=re.escape(email.rsplit('@',1)[1])
    clauses=ars[0].casefold().split(';')[1:]
    return any(re.match(r'\s*dmarc=pass\b',c) and
               re.search(r'\bheader\.from='+domain+r'(?:\s|$)',c) for c in clauses)


def _valid_reply(message, orig, owner, teacher):
    h=_headers(message)
    auto=_one(h,'auto-submitted').casefold()
    labels=message.get('labelIds') or []
    if (message.get('threadId')!=orig.thread_id or not _GID.fullmatch(message.get('id',''))
            or message['id']==orig.message_id or {'SPAM','TRASH','DRAFT','SENT'}.intersection(labels)
            or _address(h,'from')!=teacher or _address(h,'to')!=owner
            or any(k in h for k in ('cc','bcc','resent-from','x-forwarded-message-id',
                                    'x-autoreply','x-autorespond','list-id','precedence'))
            or ('reply-to' in h and _address(h,'reply-to')!=teacher)
            or ('sender' in h and _address(h,'sender')!=teacher)
            or ('auto-submitted' in h and auto!='no') or not _authenticated(h,teacher)
            or re.match(r'^(?:(?:re|ответ)\s*:\s*)*(?:fw|fwd|пересылка|автоответ|automatic reply|out of office)\b',
                        _one(h,'subject'),re.I)
            or not _RFC.fullmatch(_one(h,'message-id')) or _one(h,'in-reply-to')!=orig.rfc_id):
        return False
    return True


def _manual_review_only(message, orig, owner, teacher):
    """An authenticated human reply in this case may require review without reading its contents."""
    h = _headers(message)
    if (message.get('threadId') != orig.thread_id or not _GID.fullmatch(message.get('id', ''))
            or _address(h, 'from') != teacher or not _authenticated(h, teacher)
            or _one(h, 'in-reply-to') != orig.rfc_id or not _RFC.fullmatch(_one(h, 'message-id'))
            or _one(h, 'auto-submitted').casefold() not in ('', 'no')
            or any(key in h for key in ('list-id', 'precedence', 'x-autoreply', 'x-autorespond'))
            or {'DRAFT', 'SENT', 'SPAM', 'TRASH'}.intersection(message.get('labelIds', []))):
        return False
    try:
        recipients = {addr.casefold() for _, addr in getaddresses(h.get('to', [])+h.get('cc', []))}
    except (ValueError, IndexError):
        return False
    return owner in recipients


class _ReplyHTML(_InertMailHTML):
    HIDDEN = _InertMailHTML.HIDDEN | {'blockquote'}

    def handle_starttag(self,tag,attrs):
        fields=dict(attrs)
        if {'gmail_quote','gmail_quote_container','gmail_signature','yahoo_quoted'}.intersection((fields.get('class') or '').split()):
            attrs=[*attrs,('hidden','hidden')]
        super().handle_starttag(tag,attrs)


def _reply_text(payload):
    parts=[payload]; texts=[]; html=[]; seen=0
    while parts:
        p=parts.pop(); seen+=1
        if seen>60 or not isinstance(p,dict):
            return ''
        mime=(p.get('mimeType') or '').lower()
        h=_headers({'payload':p})
        if (p.get('filename') or p.get('body',{}).get('attachmentId') or mime.startswith('message/')
                or _one(h,'content-disposition').casefold().startswith('attachment')):
            continue
        if mime.startswith('multipart/'):
            parts.extend(reversed(p.get('parts',[])))
            continue
        encoded=p.get('body',{}).get('data','')
        if mime not in ('text/plain','text/html') or not encoded:
            continue
        if not isinstance(encoded,str) or len(encoded)>100000:
            return ''
        try:
            content=base64.b64decode(encoded+'='*(-len(encoded)%4),altchars=b'-_',validate=True).decode('utf-8')
        except (ValueError,UnicodeError):
            return ''
        if mime=='text/html':
            parser=_ReplyHTML()
            parser.feed(content);parser.close()
            html.append(parser.text())
        else:
            texts.append(content)
    body='\n'.join(texts or html)
    safe=[]
    for line in body.splitlines():
        clean=line.strip()
        if safe and re.match(r'^(?:с уважением\b|с наилучшими пожеланиями\b|best regards\b|sent from my\b|отправлено с (?:моего|моей|телефона)\b)', clean, re.I):
            break
        if clean.startswith(('>','-- ')) or clean=='--' or re.search(
            r'^(?:[-_]{3,}|on .{1,350}wrote:|от кого\s*:|отправлено\s*:|from\s*:|.+(?:писал[аи]?|написал[аи]?)\s*:)',clean,re.I):
            break
        safe.append(line)
    result='\n'.join(safe).strip()
    if (len(result)>5000 or re.search(r'[\x00-\x08\x0b-\x1f\x7f]',result.replace('\n',''))
            or re.search(r'forwarded message|пересылаемое сообщение|начало переадресованного сообщения',result,re.I)):
        return ''
    return result


class TeacherGmail:
    def __init__(self, application):
        self.application=application

    def _service(self):
        service=current_service(self.application)
        if not service or not service.client.teacher_send_ready:
            raise TeacherMailUnavailable('gmail_send_consent_required')
        return service

    @property
    def ready(self):
        try:
            self._service()
            return True
        except TeacherMailUnavailable:
            return False

    @staticmethod
    def rfc_id(request_id):
        if not isinstance(request_id,str) or not _CASE.fullmatch(request_id):
            raise TeacherMailUnavailable('invalid_request')
        return f'<ts.{request_id}@telegram-secretary.invalid>'

    async def send(self, *, teacher_email, subject, body, request_id, guard):
        service=self._service()
        owner=service.account.email.casefold()
        rfc=self.rfc_id(request_id)
        if (not institutional_email(teacher_email) or not isinstance(subject,str) or not 1<=len(subject)<=180
                or any(ord(ch)<32 for ch in subject) or not isinstance(body,str) or not 1<=len(body)<=12000
                or not callable(guard)):
            raise TeacherMailUnavailable('invalid_request')
        mail=EmailMessage(policy=policy.SMTP)
        mail['From']=Address(addr_spec=owner);mail['To']=Address(addr_spec=teacher_email)
        mail['Subject']=f'{subject} [TS-{request_id}]'
        mail['Message-ID']=rfc;mail['X-Secretary-Request']=request_id
        mail.set_content(body)
        raw=base64.urlsafe_b64encode(mail.as_bytes()).decode('ascii')
        def current():
            return guard() is True and current_service(self.application) is service and service.client.teacher_send_ready
        try:
            row=await service.client._request('POST',GMAIL_URL+'/messages/send',payload={'raw':raw},
                                              creating=True,dispatch_guard=current)
        except GoogleError as exc:
            if exc.code in ('uncertain_create','client_closed','account_unverified'):
                raise TeacherMailUncertain('delivery_unconfirmed') from None
            raise TeacherMailUnavailable('delivery_rejected') from None
        if not _GID.fullmatch(row.get('id','')) or not _GID.fullmatch(row.get('threadId','')):
            raise TeacherMailUncertain('delivery_unconfirmed')
        return SentMail(row['id'],row['threadId'],rfc)

    async def find_sent(self, *, request_id, teacher_email):
        service=self._service()
        return await self.find_sent_in(service.client,request_id=request_id,
                                       teacher_email=teacher_email,owner=service.account.email)

    @classmethod
    async def find_sent_in(cls,client,*,owner,request_id,teacher_email):
        cls.rfc_id(request_id)
        if not institutional_email(teacher_email):
            raise TeacherMailUnavailable('invalid_teacher')
        try:
            hits=await client.list_messages(label_id='SENT',query=f'subject:"TS-{request_id}"',max_results=5)
            if hits.get('nextPageToken'):
                raise TeacherMailUncertain('ambiguous_sent_item')
            found=[]
            for ref in hits['messages']:
                if not _GID.fullmatch(ref['id']):raise TeacherMailUncertain('invalid_sent_id')
                msg=await client._request('GET',GMAIL_URL+'/messages/'+ref['id'],
                    params={'format':'metadata','metadataHeaders':_HEADERS,'fields':_FIELDS})
                if msg.get('id')!=ref['id']:raise TeacherMailUncertain('invalid_sent_id')
                match=_sent(msg,owner.casefold(),teacher_email.casefold(),request_id)
                if match:
                    found.append(match)
            if len(found)>1:
                raise TeacherMailUncertain('ambiguous_sent_item')
            return found[0] if found else None
        except GoogleError:
            raise TeacherMailUnavailable('mail_read_unavailable') from None

    async def _manual_gmail(self, service, teacher_email, question):
        from teacher_sent import Check, DAYS, MAX_CANDIDATES, manual_evidence, manual_envelope
        if service is None:
            return Check('Gmail','disconnected')
        try:
            query=f'newer_than:{DAYS}d to:{teacher_email}'
            hits=await service.client.list_messages(label_id='SENT',query=query,max_results=MAX_CANDIDATES)
            complete=not hits.get('nextPageToken')
            possible=False
            for ref in hits['messages']:
                mid=ref['id']
                if not _GID.fullmatch(mid):raise ValueError
                url=GMAIL_URL+'/messages/'+mid
                metadata=await service.client._request('GET',url,params={'format':'metadata',
                    'metadataHeaders':_HEADERS,'fields':_FIELDS})
                if metadata.get('id')!=mid:
                    return Check('Gmail','incomplete')
                sent_at=int(metadata['internalDate'])/1000
                now=time.time()
                if not now-DAYS*86400<=sent_at<=now:continue
                owner=service.account.email.casefold()
                headers=_headers(metadata)
                mode=manual_envelope(headers,owner,teacher_email)
                if not _valid_sent_record(metadata,headers) or not mode:
                    continue
                if current_service(self.application) is not service:
                    return Check('Gmail','incomplete')
                full=await service.client._request('GET',url,params={'format':'full'})
                headers=_headers(full)
                if (full.get('id')!=mid or not _valid_sent_record(full,headers)
                        or manual_envelope(headers,owner,teacher_email)!=mode):
                    complete=False
                    continue
                body=_reply_text(full.get('payload',{}))
                if not body:
                    complete=False
                evidence=manual_evidence(mode,_one(headers,'subject'),body,question)
                if evidence=='matched' and body:
                    return Check('Gmail','matched')
                possible |= evidence=='possible'
            return Check('Gmail','possible' if possible else 'no_match' if complete else 'incomplete')
        except (GoogleError,ValueError,TypeError,KeyError):
            return Check('Gmail','incomplete')

    async def check_manual_sent(self, *, teacher_email, question):
        from teacher_sent import Check, SOURCES, imap_check
        from teacher_correspondence import question_text
        if not institutional_email(teacher_email) or not question or question_text(question)!=question:
            raise TeacherMailUnavailable('invalid_search')
        service=current_service(self.application)
        sources=['Gmail',*(s[0] for s in SOURCES.values())]
        async def bounded(coro,label):
            try:
                return await asyncio.wait_for(coro,12)
            except (TimeoutError,OSError,ValueError):
                return Check(label,'incomplete')
        tasks=[self._manual_gmail(service,teacher_email,question)]
        tasks.extend(asyncio.to_thread(imap_check,key,teacher_email,question) for key in SOURCES)
        result=await asyncio.gather(*(bounded(t,name) for t,name in zip(tasks,sources)))
        if current_service(self.application) is not service:
            result[0]=Check('Gmail','incomplete')
        return result

    async def replies(self, *, teacher_email, thread_id, sent_message_id, sent_rfc_id):
        service=self._service()
        owner=service.account.email.casefold()
        if (not institutional_email(teacher_email) or not _GID.fullmatch(thread_id) or not _GID.fullmatch(sent_message_id)
                or not _RFC.fullmatch(sent_rfc_id)):
            raise TeacherMailUnavailable('invalid_request')
        try:
            thread=await service.client._request('GET',GMAIL_URL+'/threads/'+thread_id,
                params={'format':'metadata','metadataHeaders':_HEADERS,'fields':'id,messages('+_FIELDS+')'})
            rows=thread.get('messages',[])
            if thread.get('id')!=thread_id or not isinstance(rows,list) or len(rows)>100:
                raise TeacherMailUnavailable('ambiguous_thread')
            heads=[r for r in rows if r.get('id')==sent_message_id]
            if len(heads)!=1:
                return []
            h=heads[0]
            orig=_sent(h,owner,teacher_email.casefold())
            # Gmail may normalize Message-ID on delivery. Bind its actual header
            # to the accepted outbound message id and original unique case marker.
            tags=_headers(h)
            marker=_one(tags,'x-secretary-request')
            if not orig or orig.thread_id!=thread_id or (orig.rfc_id!=sent_rfc_id and (
                    not _CASE.fullmatch(marker) or self.rfc_id(marker)!=sent_rfc_id
                    or f'[TS-{marker}]' not in _one(tags,'subject'))):
                return []
            created=int(h['internalDate'])
            out=[]
            third_party = False
            for entry in rows:
                if entry.get('id') == orig.message_id:
                    continue
                metadata = _headers(entry)
                origin = _address(metadata, 'from')
                if (origin not in (owner, teacher_email.casefold())
                        or 'cc' in metadata or 'bcc' in metadata or 'resent-from' in metadata
                        or _address(metadata, 'to') not in (owner, teacher_email.casefold())):
                    third_party = True
                    break
            for msg in rows:
                eligible = _valid_reply(msg, orig, owner, teacher_email.casefold())
                if not eligible and not _manual_review_only(msg, orig, owner, teacher_email.casefold()):
                    continue
                if int(msg['internalDate']) < created:
                    continue
                text = ''
                if eligible and not third_party:
                    try:
                        full = await service.client._request('GET', GMAIL_URL+'/messages/'+msg['id'], params={'format':'full'})
                        if (full.get('id') != msg['id'] or full.get('internalDate') != msg['internalDate']
                                or not _valid_reply(full, orig, owner, teacher_email.casefold())):
                            continue
                        text = _reply_text(full['payload'])
                    except GoogleError as error:
                        if error.code not in ('response_too_large', 'malformed_response'):
                            raise
                out.append(TeacherReply(msg['id'], thread_id, text, int(msg['internalDate'])/1000,
                                        teacher_email.casefold(), orig.rfc_id))
            return sorted(out,key=lambda r:r.received_at)
        except (GoogleError, ValueError, TypeError, KeyError, AttributeError) as exc:
            if isinstance(exc, TeacherMailUnavailable):
                raise
            raise TeacherMailUnavailable('mail_read_unavailable') from None
