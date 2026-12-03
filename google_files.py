"""Owner-only Gmail attachment adapter over the existing verified Google client.

The caller guards owner/account generation before and after each awaited method.
No key access, calendar operation, filesystem write, AI, external URL or send.
Search inspects at most 20 matching messages; it is not a full-mailbox index.
Metadata keeps GoogleClient's 512 KiB response ceiling. External attachments use
its separate verified attachment endpoint with an 8 MiB decoded-byte ceiling.
Inline attachments retain their smaller bound inside full message JSON.
"""
import asyncio
import base64
import binascii
import re
import unicodedata
from urllib.parse import quote

from google_client import GMAIL_URL, GoogleError, MAX_RESPONSE_BYTES, MAX_ATTACHMENT_BYTES
from file_catalog import FileCatalogError, normalize_exact_filename

MAX_INLINE_ATTACHMENT_BYTES = min(384_000, (MAX_RESPONSE_BYTES - 8192) * 3 // 4)
MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_MESSAGES = 20
MAX_MIME_NODES = 100
MAX_MIME_DEPTH = 8
MAX_ATTACHMENTS = 40
SEARCH_SECONDS = 45
READ_SECONDS = 40


class GoogleFileError(ValueError):
    """Fixed public codes only; no provider payload, query, filename or URL."""


def _require(ok, code='google_file_invalid'):
    if not ok:
        raise GoogleFileError(code)


def _id(value, *, attachment=False):
    maximum = 2048 if attachment else 128
    _require(isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_-]{1,'+str(maximum)+'}',value))
    return value


def _filename(value):
    _require(isinstance(value,str) and len(value)<=1024, 'google_file_malformed')
    value=unicodedata.normalize('NFC',value).replace('\\','/').rsplit('/',1)[-1]
    value=''.join(c for c in value if unicodedata.category(c) not in {'Cc','Cf','Cs'})
    return ' '.join(value.split()).strip(' .')[:160] or 'Файл'


def _mime(value):
    _require(isinstance(value,str) and len(value)<=127, 'google_file_malformed')
    value=value.lower().strip()
    _require(re.fullmatch(r'[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*',value), 'google_file_malformed')
    return value


def _query(value, *, maximum=100):
    _require(isinstance(value,str) and len(value)<=maximum
        and all(unicodedata.category(c) not in {'Cc','Cs','Cf'} for c in value))
    literal=unicodedata.normalize('NFC',value).strip()
    escaped=literal.replace('\\','\\\\').replace('"','\\"')
    return literal, 'has:attachment' + (' filename:"'+escaped+'"' if literal else '')


def _size(value):
    _require(type(value) is int and 0<=value<=2**31, 'google_file_malformed')
    return value


def _decode(value, size, maximum):
    _require(size<=maximum, 'google_file_too_large')
    _require(isinstance(value,str) and len(value)<=((maximum+2)//3)*4
        and re.fullmatch(r'[A-Za-z0-9_-]*={0,2}',value) is not None,
        'google_file_malformed')
    try:
        decoded=base64.b64decode(value+'='*((-len(value))%4),altchars=b'-_',validate=True)
    except (ValueError,binascii.Error):
        raise GoogleFileError('google_file_malformed') from None
    _require(len(decoded)==size and len(decoded)<=maximum, 'google_file_malformed')
    # Reject noncanonical encodings rather than accepting alternate padding bits.
    _require(base64.urlsafe_b64encode(decoded).decode().rstrip('=')==value.rstrip('='),
             'google_file_malformed')
    return decoded


def _attachments(message, expected_id, *, exact_filename=None):
    _require(type(message) is dict and message.get('id')==expected_id
        and type(message.get('payload')) is dict, 'google_file_malformed')
    pending=[(message['payload'],(),0)]
    found=[]; exact_matches=[]; seen=set(); nodes=0
    while pending:
        part,path,depth=pending.pop()
        nodes+=1
        _require(type(part) is dict and nodes<=MAX_MIME_NODES and depth<=MAX_MIME_DEPTH,
                 'google_file_malformed')
        mime=_mime(part.get('mimeType','application/octet-stream'))
        filename=part.get('filename','')
        _require(isinstance(filename,str) and len(filename)<=1024,'google_file_malformed')
        headers=part.get('headers',[])
        _require(type(headers) is list and len(headers)<=100,'google_file_malformed')
        disposition=False
        for header in headers:
            _require(type(header) is dict and isinstance(header.get('name'),str)
                and len(header['name'])<=100 and isinstance(header.get('value'),str)
                and len(header['value'])<=4096,'google_file_malformed')
            if header['name'].lower()=='content-disposition':
                disposition |= header['value'].split(';',1)[0].strip().lower()=='attachment'
        body=part.get('body',{})
        _require(type(body) is dict,'google_file_malformed')
        if filename.strip() or disposition:
            size=_size(body.get('size'))
            external=body.get('attachmentId')
            if external is not None:
                selector=_id(external,attachment=True)
            elif 'data' in body:
                selector='inline:' + ('.'.join(map(str,path)) if path else 'root')
                # Search projects metadata only, but refuses malformed inline bytes.
                # Inline JSON remains constrained by the existing wire ceiling;
                # larger inline files can still be listed as unreadable.
                _decode(body['data'],size,MAX_RESPONSE_BYTES * 3 // 4)
            else:
                selector=None  # A container attachment cannot be downloaded as bytes here.
            if selector is not None:
                _require(selector not in seen and len(found)<MAX_ATTACHMENTS,'google_file_malformed')
                seen.add(selector)
                found.append(({'source':'gmail','message_id':expected_id,'attachment_id':selector,
                    'filename':_filename(filename),'mime_type':mime,'declared_bytes':size,
                    'inline':external is None,
                    'readable':size<=(MAX_INLINE_ATTACHMENT_BYTES if external is None else MAX_ATTACHMENT_BYTES)},body))
                if exact_filename is not None:
                    try:
                        raw_name = normalize_exact_filename(filename)
                    except FileCatalogError:
                        raw_name = None
                    if raw_name is not None and raw_name.casefold() == exact_filename.casefold():
                        exact_matches.append(found[-1])
        children=part.get('parts',[])
        _require(type(children) is list and len(children)<=MAX_MIME_NODES,'google_file_malformed')
        # An attached email/archive is one file; do not implicitly inspect a
        # forwarded mailbox or reinterpret its nested contents as top-level files.
        if mime!='message/rfc822':
            pending.extend((child,(*path,index),depth+1) for index,child in reversed(list(enumerate(children))))
    return found if exact_filename is None else exact_matches


def _message_ids(listing):
    _require(type(listing) is dict,'google_file_malformed')
    messages=listing.get('messages',[])
    _require(type(messages) is list and len(messages)<=MAX_MESSAGES,'google_file_malformed')
    ids=[]
    for item in messages:
        _require(type(item) is dict,'google_file_malformed')
        message_id=_id(item.get('id'))
        _require(message_id not in ids,'google_file_malformed')
        ids.append(message_id)
    return ids


class GoogleFileSource:
    def __init__(self, client):
        _require(callable(getattr(client,'_request',None)))
        self.client=client

    async def _call(self, url, *, params=None):
        try:
            return await self.client._request('GET',url,params=params)
        except GoogleError as exc:
            codes={'account_unverified','account_mismatch','client_closed','missing_scopes',
                   'forbidden','not_found','gone','quota','response_too_large','request_timeout'}
            raise GoogleFileError('google_file_'+(exc.code if exc.code in codes else 'unavailable')) from None
        except Exception:
            raise GoogleFileError('google_file_unavailable') from None

    async def _message(self, message_id):
        # Raw MIME is needed for file parts, but no headers/body/snippet are
        # returned to the owner UI or any model by search(). No URL is followed.
        return await self._call(GMAIL_URL+'/messages/'+quote(message_id,safe=''),
                                params={'format':'full','fields':'id,payload'})

    async def search(self, query='', limit=20):
        """Return at most limit metadata cards from at most 20 matching mails."""
        literal,provider_query=_query(query)
        _require(type(limit) is int and 1<=limit<=20)
        try:
            async with asyncio.timeout(SEARCH_SECONDS):
                listing=await self._call(GMAIL_URL+'/messages',params={
                    'q':provider_query,'maxResults':MAX_MESSAGES,'includeSpamTrash':'false',
                    'fields':'messages/id,nextPageToken'})
                ids=_message_ids(listing)
                results=[]
                for message_id in ids:
                    data=await self._message(message_id)
                    for card,_body in _attachments(data,message_id):
                        # A local literal match additionally prevents provider
                        # query syntax from broadening returned filenames.
                        if literal and literal.casefold() not in card['filename'].casefold():
                            continue
                        if not callable(getattr(self.client,'get_attachment_data',None)) and card['declared_bytes']>MAX_INLINE_ATTACHMENT_BYTES:
                            card['readable']=False
                        results.append(card)
                        if len(results)>=limit:
                            return results
                return results
        except TimeoutError:
            raise GoogleFileError('google_file_request_timeout') from None

    async def find_exact(self, filename):
        """Bounded exact-name lookup, never an implicit first search result.

        At most twenty matching messages and two exact attachment cards are
        inspected/returned. A page token, saturated message limit, or early stop
        leaves completeness false; a caller must not treat a sole such result as
        unique. No mailbox text or raw headers leave this adapter.
        """
        try:
            filename=normalize_exact_filename(filename)
        except FileCatalogError:
            raise GoogleFileError('google_file_invalid') from None
        _literal,provider_query=_query(filename,maximum=160)
        try:
            async with asyncio.timeout(SEARCH_SECONDS):
                listing=await self._call(GMAIL_URL+'/messages',params={
                    'q':provider_query,'maxResults':MAX_MESSAGES,'includeSpamTrash':'false',
                    'fields':'messages/id,nextPageToken'})
                ids=_message_ids(listing)
                complete='nextPageToken' not in listing and len(ids)<MAX_MESSAGES
                results=[]
                for message_id in ids:
                    data=await self._message(message_id)
                    for card,_body in _attachments(data,message_id,exact_filename=filename):
                        if not callable(getattr(self.client,'get_attachment_data',None)) and card['declared_bytes']>MAX_INLINE_ATTACHMENT_BYTES:
                            card['readable']=False
                        results.append(card)
                        if len(results)>=2:
                            return {'items':results,'complete':False}
                return {'items':results,'complete':complete}
        except TimeoutError:
            raise GoogleFileError('google_file_request_timeout') from None

    async def read(self, message_id, attachment_id, max_bytes=MAX_REQUEST_BYTES):
        """Return verified bytes only; IDs come from owner-session opaque mapping."""
        message_id=_id(message_id)
        _require(type(max_bytes) is int and 0<max_bytes<=MAX_REQUEST_BYTES)
        _require(isinstance(attachment_id,str),'google_file_invalid')
        if attachment_id.startswith('inline:'):
            _require(re.fullmatch(r'inline:(?:root|[0-9]{1,2}(?:\.[0-9]{1,2}){0,7})',attachment_id))
        else:
            _id(attachment_id,attachment=True)
        maximum=min(max_bytes,MAX_ATTACHMENT_BYTES)
        try:
            async with asyncio.timeout(READ_SECONDS):
                data=await self._message(message_id)
                match=next(((card,body) for card,body in _attachments(data,message_id)
                            if card['attachment_id']==attachment_id),None)
                _require(match is not None,'google_file_not_found')
                card,body=match
                _require(card['declared_bytes']<=maximum,'google_file_too_large')
                if card['inline']:
                    _require(card['declared_bytes']<=MAX_INLINE_ATTACHMENT_BYTES,'google_file_inline_too_large')
                    return _decode(body['data'],card['declared_bytes'],maximum)
                download=getattr(self.client,'get_attachment_data',None)
                if callable(download):
                    try:
                        raw=await download(message_id,attachment_id,card['declared_bytes'])
                    except GoogleError as exc:
                        if exc.code=='malformed_response':
                            raise GoogleFileError('google_file_malformed') from None
                        codes={'account_unverified','account_mismatch','client_closed','missing_scopes',
                               'forbidden','not_found','gone','quota','response_too_large','request_timeout'}
                        raise GoogleFileError('google_file_'+(exc.code if exc.code in codes else 'unavailable')) from None
                    except Exception:
                        raise GoogleFileError('google_file_unavailable') from None
                    _require(type(raw) is bytes and len(raw)==card['declared_bytes'] and len(raw)<=maximum,
                             'google_file_malformed')
                    return raw
                # Older injected clients cannot opt out of the shared wire cap.
                _require(card['declared_bytes']<=MAX_INLINE_ATTACHMENT_BYTES,'google_file_too_large')
                response=await self._call(GMAIL_URL+'/messages/'+quote(message_id,safe='')
                    +'/attachments/'+quote(attachment_id,safe=''),params={'fields':'size,data'})
                _require(type(response) is dict and _size(response.get('size'))==card['declared_bytes'],
                         'google_file_malformed')
                return _decode(response.get('data'),card['declared_bytes'],maximum)
        except TimeoutError:
            raise GoogleFileError('google_file_request_timeout') from None
