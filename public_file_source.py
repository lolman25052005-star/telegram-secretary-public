"""Bounded, unauthenticated public HTTPS file reads. No disk writes or execution.

Call only for an explicit permitted source URL, never a URL chosen by a model or
embedded document. A successful HTTP request does not prove publication rights;
the caller retains source/recipient authorization. Query URLs and recognizable
credential paths are refused, but an arbitrary opaque path cannot be proven
public by syntax alone. Returned bytes and metadata remain untrusted data.
"""
import asyncio
from email.message import Message
import ipaddress
import re
import socket
import unicodedata
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import aiohttp
from aiohttp.abc import AbstractResolver

MAX_BYTES = 8 * 1024 * 1024
TOTAL_SECONDS = 20
MAX_REDIRECTS = 3
_REDIRECTS = frozenset((301,302,303,307,308))
_TRANSITION_NETS = tuple(map(ipaddress.ip_network,(
    '64:ff9b::/96', '64:ff9b:1::/48', '2001::/32', '2002::/16',
)))


class PublicFileError(ValueError):
    """Fixed codes only: never disclose URL, resolved IP or remote body."""


def _require(ok, code='public_file_invalid_url'):
    if not ok:
        raise PublicFileError(code)


def _public_ip(value):
    try:
        address=ipaddress.ip_address(value)
    except (ValueError,TypeError):
        raise PublicFileError('public_file_address_blocked') from None
    _require(address.is_global and not (address.is_multicast or address.is_unspecified
        or address.is_loopback or address.is_link_local or address.is_reserved
        or getattr(address, 'is_site_local', False)),
        'public_file_address_blocked')
    if address.version==6:
        _require(not address.ipv4_mapped and not address.scope_id
            and not any(address in network for network in _TRANSITION_NETS),
            'public_file_address_blocked')
    return address


def _url(value):
    _require(isinstance(value,str) and 0<len(value)<=2048 and value==value.strip())
    _require(not any(unicodedata.category(c) in {'Cc','Cf','Cs'} for c in value)
        and '\\' not in value and '?' not in value and '#' not in value)
    try:
        parsed=urlsplit(value)
        _require(parsed.scheme.lower()=='https' and parsed.hostname and parsed.username is None
            and parsed.password is None and parsed.port in (None,443))
        host=parsed.hostname.lower()
        _require('%' not in host and not host.endswith('.'))
        try:
            literal=ipaddress.ip_address(host)
        except ValueError:
            literal=None
        if literal is not None:
            address=_public_ip(host)
            host='['+str(address)+']' if address.version==6 else str(address)
        else:
            _require(len(host)<=253 and host.isascii() and '.' in host
                and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label)
                        for label in host.split('.')))
            _require(not host.endswith(('.localhost','.local','.internal','.lan','.home','.test','.invalid'))
                and host not in {'localhost','metadata.google.internal'},'public_file_address_blocked')
            # Reject alternative numeric address forms even before DNS resolution.
            _require(not all(re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)',part) for part in host.split('.')),
                     'public_file_address_blocked')
        path=parsed.path or '/'
        _require(not re.search(r'%(?![0-9a-fA-F]{2})',path))
        decoded=unquote(path,errors='strict')
        _require(not any(unicodedata.category(c) in {'Cc','Cf','Cs'} for c in decoded)
            and '\\' not in decoded and '?' not in decoded and '#' not in decoded
            and '%' not in decoded)
        pieces=decoded.lower().split('/')
        _require(not any(re.fullmatch(r'(?:token|access[_-]?token|auth|secret|signature|sig|api[_-]?key|password)(?:[=:].*)?',piece)
                          or re.fullmatch(r'[a-z0-9_-]{48,}',piece) for piece in pieces))
        # Preserve already escaped path bytes; percent syntax and decoded controls
        # were validated above. Original hostname remains the TLS/SNI identity.
        return urlunsplit(('https',host,quote(path,safe="/%:@!$&'()*+,;=-._~"),'',''))
    except PublicFileError:
        raise
    except (ValueError,UnicodeError):
        raise PublicFileError('public_file_invalid_url') from None


async def _resolve(host):
    try:
        literal=ipaddress.ip_address(host)
    except ValueError:
        literal=None
    if literal is not None:
        return (str(_public_ip(host)),)
    results=await asyncio.get_running_loop().getaddrinfo(host,443,
        family=socket.AF_UNSPEC,type=socket.SOCK_STREAM,proto=socket.IPPROTO_TCP)
    _require(0<len(results)<=32,'public_file_address_blocked')
    addresses=[]
    for family,kind,proto,_,sockaddr in results:
        _require(family in (socket.AF_INET,socket.AF_INET6)
            and kind==socket.SOCK_STREAM and proto==socket.IPPROTO_TCP
            and sockaddr[1]==443,'public_file_address_blocked')
        if family==socket.AF_INET6:
            _require(len(sockaddr)>=4 and sockaddr[3]==0,'public_file_address_blocked')
        address=_public_ip(sockaddr[0])
        _require(address.version==(4 if family==socket.AF_INET else 6),'public_file_address_blocked')
        value=str(address)
        if value not in addresses: addresses.append(value)
    _require(len(addresses)<=16,'public_file_address_blocked')
    return tuple(addresses)


class _PinnedResolver(AbstractResolver):
    """No DNS is performed here: aiohttp gets only already checked numeric IPs."""
    def __init__(self,host,addresses):
        self.host=host
        self.addresses=tuple(str(_public_ip(address)) for address in addresses)

    async def resolve(self,host,port=0,family=socket.AF_INET):
        _require(host==self.host and port==443,'public_file_address_blocked')
        results=[]
        for address in self.addresses:
            version=ipaddress.ip_address(address).version
            kind=socket.AF_INET if version==4 else socket.AF_INET6
            if family not in (socket.AF_UNSPEC,kind): continue
            results.append({'hostname':host,'host':address,'port':443,'family':kind,
                'proto':socket.IPPROTO_TCP,'flags':socket.AI_NUMERICHOST|socket.AI_NUMERICSERV})
        _require(bool(results),'public_file_address_blocked')
        return results

    async def close(self):
        pass


def _header(response,name):
    values=response.headers.getall(name,[])
    _require(len(values)<=1 and all(isinstance(v,str) and len(v)<=4096 for v in values),
             'public_file_malformed')
    return values[0] if values else ''


def _metadata(response,url):
    mime=(_header(response,'Content-Type').split(';',1)[0].strip().lower()
          or 'application/octet-stream')
    _require(len(mime)<=127 and re.fullmatch(r'[a-z0-9][a-z0-9.+_-]*/[a-z0-9][a-z0-9.+_-]*',mime),
             'public_file_malformed')
    disposition=_header(response,'Content-Disposition')
    name=None
    if disposition:
        header=Message(); header['Content-Disposition']=disposition
        name=header.get_filename()
    if not name:
        name=unquote(urlsplit(url).path.rsplit('/',1)[-1],errors='strict')
    _require(isinstance(name,str) and len(name)<=4096,'public_file_malformed')
    name=unicodedata.normalize('NFC',name).replace('\\','/').rsplit('/',1)[-1]
    name=''.join(c for c in name if unicodedata.category(c) not in {'Cc','Cf','Cs'})
    return (' '.join(name.split()).strip(' .')[:160] or 'Файл'),mime


class PublicFileSource:
    def __init__(self):
        self._slots=asyncio.Semaphore(2)

    async def fetch(self,url,max_bytes=MAX_BYTES,*,allowed_hosts=None,block_drive=False,allow_html_index=False):
        from file_send_policy import is_google_drive_url
        current=_url(url)
        _require(type(block_drive) is bool,'public_file_invalid_limit')
        _require(type(allow_html_index) is bool and (not allow_html_index or allowed_hosts is not None),
                 'public_file_invalid_hosts')
        _require(type(max_bytes) is int and 0<max_bytes<=MAX_BYTES,'public_file_invalid_limit')
        if allowed_hosts is not None:
            _require(isinstance(allowed_hosts,(tuple,frozenset)) and 0<len(allowed_hosts)<=8
                and all(isinstance(host,str) and host==host.lower()
                    and urlsplit(_url('https://'+host+'/')).hostname==host
                    for host in allowed_hosts),'public_file_invalid_hosts')
        visited=set()
        origin_chain=[]
        try:
            async with asyncio.timeout(TOTAL_SECONDS), self._slots:
                for step in range(MAX_REDIRECTS+1):
                    _require(current not in visited,'public_file_redirect_blocked')
                    visited.add(current)
                    origin_chain.append(current)
                    _require(not block_drive or not is_google_drive_url(current),
                             'public_file_drive_confirmation')
                    host=urlsplit(current).hostname
                    _require(allowed_hosts is None or host in allowed_hosts,'public_file_host_blocked')
                    addresses=await _resolve(host)
                    connector=aiohttp.TCPConnector(resolver=_PinnedResolver(host,addresses),
                        use_dns_cache=False,family=socket.AF_UNSPEC,limit=1,force_close=True,ssl=True)
                    async with aiohttp.ClientSession(connector=connector,
                        timeout=aiohttp.ClientTimeout(total=TOTAL_SECONDS,connect=5,sock_read=10),
                        auto_decompress=False,trust_env=False,cookie_jar=aiohttp.DummyCookieJar(),
                        headers={'Accept-Encoding':'identity'},read_bufsize=64*1024,
                        max_headers=40,max_field_size=4096) as session:
                        async with session.get(current,allow_redirects=False,proxy=None,auth=None) as response:
                            if response.status in _REDIRECTS:
                                _require(step<MAX_REDIRECTS,'public_file_redirect_blocked')
                                location=_header(response,'Location')
                                _require(bool(location),'public_file_redirect_blocked')
                                _require(location==location.strip() and not any(
                                    unicodedata.category(c) in {'Cc','Cf','Cs'} for c in location)
                                    and not any(c in location for c in '?#\\'),
                                    'public_file_redirect_blocked')
                                current=_url(urljoin(current,location))
                                continue
                            _require(response.status==200,'public_file_http_error')
                            encoding=_header(response,'Content-Encoding').strip().lower()
                            _require(encoding in ('','identity'),'public_file_encoding_blocked')
                            length=_header(response,'Content-Length')
                            if length:
                                _require(re.fullmatch(r'[0-9]{1,12}',length),'public_file_malformed')
                                _require(int(length)<=max_bytes,'public_file_too_large')
                            filename,mime=_metadata(response,current)
                            data=bytearray()
                            async for chunk in response.content.iter_chunked(64*1024):
                                _require(len(data)+len(chunk)<=max_bytes,'public_file_too_large')
                                data.extend(chunk)
                            _require(not length or len(data)==int(length),'public_file_malformed')
                            if allow_html_index:
                                # Only the trusted official-index caller opts in;
                                # this is parsed as a listing, never sent as a file.
                                _require(mime in {'text/html','application/xhtml+xml'}, 'public_file_format_mismatch')
                            else:
                                from public_file_format import validate_public_format
                                validate_public_format(bytes(data), filename, mime)
                            return {'filename':filename,'mime_type':mime,'data':bytes(data),
                                    'source_url':current,'origin_chain':tuple(origin_chain)}
        except PublicFileError:
            raise
        except TimeoutError:
            raise PublicFileError('public_file_timeout') from None
        except Exception:
            raise PublicFileError('public_file_unavailable') from None
        raise PublicFileError('public_file_redirect_blocked')
