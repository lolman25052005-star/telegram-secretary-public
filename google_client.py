"""Bounded, account-bound Google REST operations; no configuration or I/O at import.

The caller loads credentials securely, retains actual OAuth granted scopes, calls
``verify_account`` before use, owns pagination/backoff and durably reserves each
event ID before ``create_event``. Inserts are NEVER retried here. On any uncertain
insert outcome, reconcile that same ID with ``get_event`` before further action.
Only ``free_busy`` is suitable for an availability consumer: it contains no event
metadata and reports unknown on a per-calendar failure, including HTTP 200 errors.
Returned dictionaries are fresh, bounded projections of provider JSON, not caches.
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import json
import math
import re
import time
from html.parser import HTMLParser
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from study_drive_client import StudyDriveClientMixin


GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
DRIVE_READONLY = "https://www.googleapis.com/auth/drive.readonly"
CALENDAR_EVENTS_OWNED = "https://www.googleapis.com/auth/calendar.events.owned"
CALENDAR_FREEBUSY = "https://www.googleapis.com/auth/calendar.freebusy"
REQUIRED_SCOPES = frozenset((GMAIL_READONLY, CALENDAR_EVENTS_OWNED, CALENDAR_FREEBUSY))
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_URL = "https://gmail.googleapis.com/gmail/v1/users/me"
CALENDAR_URL = "https://www.googleapis.com/calendar/v3"
MAX_RESPONSE_BYTES = 524288
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_WINDOW = timedelta(days=31)
_RESOURCE = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_ATTACHMENT_ID = re.compile(r"[A-Za-z0-9_-]{1,2048}\Z")
_EVENT_ID = re.compile(r"[A-Za-z0-9_-]{5,1024}\Z")
_CREATE_ID = re.compile(r"[0-9a-v]{5,1024}\Z")
_HISTORY_ID = re.compile(r"[0-9]{1,64}\Z")
_EMAIL = re.compile(r"[^\s@]{1,64}@[^\s@]{1,189}\Z")
_HEADERS = frozenset(("from", "to", "subject", "date", "message-id", "delivered-to", "x-original-to"))


class _InertMailHTML(HTMLParser):
    """Text extraction only. Never resolve links, images, CSS or active content."""
    HIDDEN = frozenset(("script", "style", "head", "svg", "math", "template", "noscript", "iframe", "object"))
    BLOCK = frozenset(("p", "div", "br", "li", "tr", "td", "h1", "h2", "h3", "h4", "hr", "blockquote"))
    VOID = frozenset(("br", "hr", "img", "input", "meta", "link", "wbr", "source", "area", "base", "embed", "param", "track", "col"))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.pieces, self.length = [], [], 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        style = re.sub(r"\s+", "", attrs.get("style") or "").casefold()
        hidden = (tag in self.HIDDEN or any(item[1] for item in self.stack)
                  or "hidden" in attrs or (attrs.get("aria-hidden") or "").lower() == "true"
                  or "display:none" in style or "visibility:hidden" in style)
        if tag not in self.VOID:
            if len(self.stack) >= 100:
                raise GoogleError("malformed_response")
            self.stack.append((tag, hidden))
        if not hidden and tag in self.BLOCK:
            self._append("\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                break
        if tag in self.BLOCK and not any(item[1] for item in self.stack):
            self._append("\n")

    def _append(self, value):
        remaining = max(0, 131072 - self.length)
        self.pieces.append(value[:remaining])
        self.length += min(len(value), remaining)

    def handle_data(self, data):
        if not any(item[1] for item in self.stack):
            self._append(data)

    def text(self):
        lines = [" ".join(line.split()) for line in "".join(self.pieces).splitlines()]
        return "\n".join(line for line in lines if line)


class GoogleError(Exception):
    """Only fixed local code and HTTP status are safe to expose/log."""

    def __init__(self, code: str, status: int | None = None):
        self.code = code
        self.status = status
        super().__init__(code if status is None else f"{code} ({status})")


@dataclass(frozen=True, slots=True)
class GoogleCredentials:
    client_id: str = field(repr=False)
    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expected_account: str = field(repr=False)
    granted_scopes: frozenset[str] = field(repr=False)

    def __post_init__(self):
        for value in (self.client_id, self.client_secret, self.refresh_token):
            if not isinstance(value, str) or not 1 <= len(value) <= 4096 or any(ord(c) < 33 or ord(c) > 126 for c in value):
                raise GoogleError("invalid_credentials")
        if not isinstance(self.expected_account, str) or not _EMAIL.fullmatch(self.expected_account):
            raise GoogleError("invalid_credentials")
        if not isinstance(self.granted_scopes, (set, frozenset)) or not all(isinstance(s, str) for s in self.granted_scopes):
            raise GoogleError("invalid_credentials")
        object.__setattr__(self, "granted_scopes", frozenset(self.granted_scopes))


@dataclass(frozen=True, slots=True)
class BusyInterval:
    start: str
    end: str


@dataclass(frozen=True, slots=True)
class Availability:
    known: bool
    busy: tuple[BusyInterval, ...] = ()
    reason: str | None = None


def _string(value, limit=1024, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value):
        raise GoogleError("malformed_response")
    return value


def _integer(value, maximum=10**18):
    if type(value) is not int or not 0 <= value <= maximum:
        raise GoogleError("malformed_response")
    return value


def _object(value):
    if not isinstance(value, dict):
        raise GoogleError("malformed_response")
    return value


def _array(value, maximum=100):
    if not isinstance(value, list) or len(value) > maximum:
        raise GoogleError("malformed_response")
    return value


def _id(value, pattern=_RESOURCE, *, input_value=False):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise GoogleError("invalid_input" if input_value else "malformed_response")
    return value


def _datetime(value, *, input_value=False):
    code = "invalid_input" if input_value else "malformed_response"
    try:
        if isinstance(value, str):
            if len(value) > 40 or "T" not in value:
                raise ValueError
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
            raise ValueError
        return value.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        raise GoogleError(code) from None


def _iso(value):
    return value.isoformat().replace("+00:00", "Z")


def _window(start, end):
    first, last = _datetime(start, input_value=True), _datetime(end, input_value=True)
    if not timedelta(0) < last - first <= MAX_WINDOW:
        raise GoogleError("invalid_input")
    return first, last


def _page_token(value, *, input_value=False):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise GoogleError("invalid_input" if input_value else "malformed_response")
    return value


def _page_params(max_results, page_token):
    if type(max_results) is not int or not 1 <= max_results <= 100:
        raise GoogleError("invalid_input")
    result = {"maxResults": max_results}
    if page_token is not None:
        result["pageToken"] = _page_token(page_token, input_value=True)
    return result


def _next_page(source, result):
    if "nextPageToken" in source:
        result["nextPageToken"] = _page_token(source["nextPageToken"])
    return result


def _message_ref(source):
    source = _object(source)
    result = {"id": _id(source.get("id"))}
    if "threadId" in source:
        result["threadId"] = _id(source["threadId"])
    return result


def _labels(value):
    return [_id(label) for label in _array(value, 100)]


def _event_time(value):
    value = _object(value)
    if ("date" in value) == ("dateTime" in value):
        raise GoogleError("malformed_response")
    if "date" in value:
        raw = _string(value["date"], 10)
        try:
            if date.fromisoformat(raw).isoformat() != raw:
                raise ValueError
        except ValueError:
            raise GoogleError("malformed_response") from None
        return {"date": raw}
    result = {"dateTime": _iso(_datetime(value["dateTime"]))}
    if "timeZone" in value:
        name = _string(value["timeZone"], 100)
        try:
            ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise GoogleError("malformed_response") from None
        result["timeZone"] = name
    return result


def _reminders(value, *, creation=False):
    value = _object(value)
    if type(value.get("useDefault")) is not bool:
        raise GoogleError("malformed_response")
    result = {"useDefault": value["useDefault"]}
    overrides = []
    for entry in _array(value.get("overrides", []), 5):
        entry = _object(entry)
        method = entry.get("method")
        if method not in (("popup",) if creation else ("popup", "email")):
            raise GoogleError("malformed_response")
        if creation and set(entry) != {"method", "minutes"}:
            raise GoogleError("malformed_response")
        overrides.append({"method": method, "minutes": _integer(entry.get("minutes"), 40320)})
    if creation and (value["useDefault"] or set(value) - {"useDefault", "overrides"}):
        raise GoogleError("malformed_response")
    if overrides or "overrides" in value:
        result["overrides"] = overrides
    return result


def _event(source):
    source = _object(source)
    result = {"id": _id(source.get("id"), _EVENT_ID)}
    status = source.get("status", "confirmed")
    if status not in ("confirmed", "tentative", "cancelled"):
        raise GoogleError("malformed_response")
    result["status"] = status
    for key, limit in (("summary", 1024), ("location", 2048), ("description", 8192)):
        if key in source:
            result[key] = _string(source[key], limit, empty=True)
    for key in ("start", "end"):
        if key in source:
            result[key] = _event_time(source[key])
        elif status != "cancelled":
            raise GoogleError("malformed_response")
    if "reminders" in source:
        result["reminders"] = _reminders(source["reminders"])
    return result


def _creation_payload(event_id, payload):
    _id(event_id, _CREATE_ID, input_value=True)
    try:
        payload = _object(payload)
        if set(payload) - {"summary", "description", "location", "start", "end", "reminders"}:
            raise GoogleError("invalid_input")
        result = {"id": event_id, "summary": _string(payload.get("summary"), 200)}
        for key, limit in (("description", 4000), ("location", 500)):
            if key in payload:
                result[key] = _string(payload[key], limit, empty=True)
        for key in ("start", "end"):
            supplied = _object(payload.get(key))
            if set(supplied) - {"date", "dateTime", "timeZone"}:
                raise GoogleError("invalid_input")
            result[key] = _event_time(supplied)
        first, last = result["start"], result["end"]
        if "date" in first and "date" in last:
            delta = date.fromisoformat(last["date"]) - date.fromisoformat(first["date"])
            if not timedelta(0) < delta <= MAX_WINDOW:
                raise GoogleError("invalid_input")
        elif "dateTime" in first and "dateTime" in last:
            _window(first["dateTime"], last["dateTime"])
        else:
            raise GoogleError("invalid_input")
        result["reminders"] = _reminders(payload.get("reminders", {"useDefault": False}), creation=True)
        return result
    except GoogleError:
        raise GoogleError("invalid_input") from None


class GoogleClient(StudyDriveClientMixin):
    """One immutable account grant, at most four concurrent bounded requests.

    ``transport`` accepts httpx.MockTransport for offline tests. An initial token
    is optional; its lifetime is seconds from the injected monotonic clock. The
    client never reads environment/files and owns its HTTP client; await close().
    Refresh-token rotation fails closed until secure reauthorization/persistence
    is implemented, rather than silently losing a replacement credential.
    """

    def __init__(self, credentials: GoogleCredentials, *, transport=None,
                 access_token=None, access_token_lifetime=0, clock=time.monotonic):
        if not isinstance(credentials, GoogleCredentials):
            raise GoogleError("invalid_credentials")
        if access_token is not None and (not isinstance(access_token, str) or not 1 <= len(access_token) <= 4096 or any(ord(c) < 33 or ord(c) > 126 for c in access_token)):
            raise GoogleError("invalid_credentials")
        if type(access_token_lifetime) not in (int, float) or not math.isfinite(access_token_lifetime) or not 0 <= access_token_lifetime <= 86400:
            raise GoogleError("invalid_credentials")
        self._credentials = credentials
        self._current_scopes = credentials.granted_scopes
        self._clock = clock
        self._token = access_token
        self._token_version = 0
        self._expires = clock() + access_token_lifetime
        self._verified = False
        self._disabled = None
        self._closed = False
        self._refresh_lock = asyncio.Lock()
        self._verify_lock = asyncio.Lock()
        self._slots = asyncio.Semaphore(4)
        self._attachment_slot = asyncio.Semaphore(1)
        self._http = httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(10.0, connect=5.0),
                                     follow_redirects=False, trust_env=False,
                                     limits=httpx.Limits(max_connections=4, max_keepalive_connections=4))

    async def close(self):
        self._closed = True
        self._verified = False
        self._token = None
        await self._http.aclose()

    def _check(self, *, verifying=False):
        if self._closed:
            raise GoogleError("client_closed")
        if self._disabled:
            raise GoogleError(self._disabled)
        if not REQUIRED_SCOPES.issubset(self._credentials.granted_scopes):
            raise GoogleError("missing_scopes")
        if not verifying and not self._verified:
            raise GoogleError("account_unverified")

    async def _wire(self, method, url, *, token=None, params=None, payload=None, form=None, creating=False):
        # Endpoints and paths come only from methods in this module, never provider JSON.
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with self._http.stream(method, url, params=params, json=payload, data=form, headers=headers) as response:
                status = response.status_code
                if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                    raise GoogleError("uncertain_create" if creating else "malformed_response", status)
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise GoogleError("uncertain_create" if creating else "response_too_large", status)
                    content.extend(chunk)
                if not 200 <= status < 300:
                    # No provider text, request URL, response object, or HTTP exception survives.
                    if url == TOKEN_URL and status == 400:
                        try:
                            if json.loads(content).get("error") == "invalid_grant":
                                raise GoogleError("invalid_grant", status)
                        except (ValueError, AttributeError, UnicodeError, RecursionError):
                            pass
                    code = {401: "unauthorized", 403: "forbidden", 404: "not_found", 409: "conflict", 410: "gone", 429: "quota"}.get(status, "http_error")
                    if status == 403:
                        try:
                            errors = json.loads(content).get("error", {}).get("errors", [])
                            quota_reasons = {"rateLimitExceeded", "userRateLimitExceeded", "dailyLimitExceeded", "quotaExceeded"}
                            if isinstance(errors, list) and any(isinstance(e, dict) and isinstance(e.get("reason"), str) and e["reason"] in quota_reasons for e in errors):
                                code = "quota"
                        except (ValueError, AttributeError, UnicodeError, RecursionError):
                            pass
                    if creating and status >= 500:
                        code = "uncertain_create"
                    elif status >= 500:
                        code = "unavailable"
                    raise GoogleError(code, status)
                try:
                    return _object(json.loads(content))
                except (ValueError, UnicodeError, RecursionError, GoogleError):
                    raise GoogleError("uncertain_create" if creating else "malformed_response", status) from None
        except (httpx.HTTPError, OSError):
            raise GoogleError("uncertain_create" if creating else "network_error") from None

    async def _refresh(self, rejected_version=None):
        async with self._refresh_lock:
            if self._disabled:
                raise GoogleError(self._disabled)
            if self._token and self._expires > self._clock() + 30 and (rejected_version is None or self._token_version != rejected_version):
                return
            credentials = self._credentials
            try:
                response = await self._wire("POST", TOKEN_URL, form={"grant_type": "refresh_token", "client_id": credentials.client_id,
                    "client_secret": credentials.client_secret, "refresh_token": credentials.refresh_token})
                if "refresh_token" in response and response["refresh_token"] != credentials.refresh_token:
                    raise GoogleError("refresh_rotation_required")
                if "scope" in response:
                    scope = _string(response["scope"], 4096)
                    self._current_scopes = frozenset(scope.split())
                    if not REQUIRED_SCOPES.issubset(self._current_scopes):
                        raise GoogleError("missing_scopes")
                else:
                    # Older calendar/read-only grants remain compatible when Google omits scope.
                    # Require an explicit, current grant for the optional send and library services.
                    self._current_scopes = REQUIRED_SCOPES
                if not isinstance(response.get("token_type"), str) or response["token_type"].lower() != "bearer":
                    raise GoogleError("malformed_response")
                token = _string(response.get("access_token"), 4096)
                if any(ord(c) < 33 or ord(c) > 126 for c in token):
                    raise GoogleError("malformed_response")
                lifetime = _integer(response.get("expires_in"), 86400)
                if lifetime <= 30:
                    raise GoogleError("malformed_response")
                self._token, self._expires = token, self._clock() + lifetime
                self._token_version += 1
            except GoogleError as exc:
                if exc.code in ("invalid_grant", "missing_scopes", "refresh_rotation_required"):
                    self._disabled = exc.code
                    self._verified = False
                raise

    @property
    def teacher_send_ready(self):
        return (self._verified and not self._closed and not self._disabled
                and GMAIL_SEND in self._credentials.granted_scopes and GMAIL_SEND in self._current_scopes)

    @property
    def study_drive_ready(self):
        return (self._verified and not self._closed and not self._disabled
                and DRIVE_READONLY in self._credentials.granted_scopes and DRIVE_READONLY in self._current_scopes)

    async def _request(self, method, url, *, params=None, payload=None, verifying=False, creating=False, dispatch_guard=None):
        self._check(verifying=verifying)
        try:
            async with asyncio.timeout(25):
                async with self._slots:
                    self._check(verifying=verifying)
                    await self._refresh()
                    if url.startswith("https://www.googleapis.com/drive/v3/files/") and not self.study_drive_ready:
                        raise GoogleError("missing_drive_scope")
                    if url == GMAIL_URL + "/messages/send" and not self.teacher_send_ready:
                        raise GoogleError("missing_send_scope")
                    if dispatch_guard is not None and dispatch_guard() is not True:
                        raise GoogleError("permission_changed")
                    token = self._token
                    version = self._token_version
                    try:
                        result = await self._wire(method, url, token=token, params=params, payload=payload, creating=creating)
                        self._check(verifying=verifying)
                        return result
                    except GoogleError as exc:
                        if exc.code != "unauthorized" or creating:
                            raise
                    await self._refresh(rejected_version=version)
                    if url.startswith("https://www.googleapis.com/drive/v3/files/") and not self.study_drive_ready:
                        raise GoogleError("missing_drive_scope")
                    result = await self._wire(method, url, token=self._token, params=params, payload=payload)
                    self._check(verifying=verifying)
                    return result
        except TimeoutError:
            raise GoogleError("uncertain_create" if creating else "request_timeout") from None

    async def verify_account(self):
        """Validate actual-grant scopes and mailbox identity; return minimal profile."""
        try:
            async with asyncio.timeout(25):
                async with self._verify_lock:
                    self._verified = False
                    source = await self._request("GET", GMAIL_URL + "/profile", verifying=True)
                    address = _string(source.get("emailAddress"), 254)
                    if address.casefold() != self._credentials.expected_account.casefold():
                        self._disabled = "account_mismatch"
                        raise GoogleError("account_mismatch")
                    result = {"emailAddress": address, "historyId": _id(source.get("historyId"), _HISTORY_ID)}
                    for key in ("messagesTotal", "threadsTotal"):
                        if key in source:
                            result[key] = _integer(source[key])
                    self._verified = True
                    return result
        except TimeoutError:
            raise GoogleError("request_timeout") from None

    async def profile(self):
        return await self.verify_account()

    async def list_labels(self):
        source = await self._request("GET", GMAIL_URL + "/labels")
        result = []
        for label in _array(source.get("labels", []), 1000):
            label = _object(label)
            kind = label.get("type")
            if kind not in ("system", "user"):
                raise GoogleError("malformed_response")
            result.append({"id": _id(label.get("id")), "name": _string(label.get("name"), 225), "type": kind})
        return {"labels": result}

    async def list_messages(self, label_id=None, page_token=None, query=None, max_results=20):
        params = _page_params(max_results, page_token)
        if label_id is not None:
            params["labelIds"] = _id(label_id, input_value=True)
        if query is not None:
            if not isinstance(query, str) or not 1 <= len(query) <= 512 or any(ord(c) < 32 for c in query):
                raise GoogleError("invalid_input")
            params["q"] = query
        source = await self._request("GET", GMAIL_URL + "/messages", params=params)
        result = {"messages": [_message_ref(m) for m in _array(source.get("messages", []), max_results)]}
        if "resultSizeEstimate" in source:
            result["resultSizeEstimate"] = _integer(source["resultSizeEstimate"])
        return _next_page(source, result)

    async def get_message(self, message_id, format="metadata"):
        """Metadata by default; full adds at most 20,000 inert text characters."""
        message_id = _id(message_id, input_value=True)
        if format not in ("metadata", "full"):
            raise GoogleError("invalid_input")
        params = {"format": format}
        if format == "metadata":
            params["metadataHeaders"] = sorted(_HEADERS)
        source = await self._request("GET", GMAIL_URL + "/messages/" + quote(message_id, safe=""), params=params)
        result = _message_ref(source)
        if result["id"] != message_id:
            raise GoogleError("malformed_response")
        for key in ("historyId", "internalDate"):
            if key in source:
                result[key] = _id(source[key], _HISTORY_ID)
        result["labelIds"] = _labels(source.get("labelIds", []))
        result["snippet"] = _string(source.get("snippet", ""), 2048, empty=True)
        payload = _object(source.get("payload", {}))
        headers = []
        for header in _array(payload.get("headers", []), 200):
            header = _object(header)
            name = _string(header.get("name"), 100)
            if name.lower() in _HEADERS:
                headers.append({"name": name, "value": _string(header.get("value"), 4096, empty=True)})
        result["payload"] = {"headers": headers}
        if format == "full":
            text, truncated = self._plain_body(payload)
            result.update(text=text, bodyTruncated=truncated, bodyUnavailable=not bool(text))
        return result

    async def _attachment_wire(self, message_id, attachment_id, declared_size, token):
        """Only one fixed Gmail endpoint gets a larger, declared-size bound.

        Default _wire remains 512KiB for metadata, calendar and token responses.
        Response bytes and decoded bytes must both match independent limits.
        No caller-supplied URL, headers or size ceiling are accepted here.
        """
        message_id = _id(message_id, input_value=True)
        attachment_id = _id(attachment_id, _ATTACHMENT_ID, input_value=True)
        if type(declared_size) is not int or not 0 <= declared_size <= MAX_ATTACHMENT_BYTES:
            raise GoogleError('invalid_input')
        url = GMAIL_URL + '/messages/' + quote(message_id, safe='') + '/attachments/' + quote(attachment_id, safe='')
        encoded_limit = ((declared_size + 2) // 3) * 4
        response_limit = encoded_limit + 8192
        try:
            async with self._http.stream('GET', url, params={'fields':'size,data'}, headers={
                    'Accept':'application/json','Accept-Encoding':'identity','Authorization':f'Bearer {token}'}) as response:
                status = response.status_code
                if response.headers.get('Content-Encoding','identity').lower() != 'identity':
                    raise GoogleError('malformed_response', status)
                limit = response_limit if 200 <= status < 300 else min(response_limit, MAX_RESPONSE_BYTES)
                declared_length = response.headers.get('Content-Length')
                if declared_length is not None:
                    if not re.fullmatch(r'[0-9]{1,10}', declared_length):
                        raise GoogleError('malformed_response', status)
                    if int(declared_length) > limit:
                        raise GoogleError('response_too_large', status)
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    if len(content) + len(chunk) > limit:
                        raise GoogleError('response_too_large', status)
                    content.extend(chunk)
                if not 200 <= status < 300:
                    code = {401:'unauthorized',403:'forbidden',404:'not_found',410:'gone',429:'quota'}.get(status,
                            'unavailable' if status >= 500 else 'http_error')
                    raise GoogleError(code, status)
                try:
                    source = _object(json.loads(content))
                    if type(source.get('size')) is not int or source['size'] != declared_size:
                        raise ValueError
                    value = source.get('data')
                    if (not isinstance(value, str) or len(value) > encoded_limit
                            or re.fullmatch(r'[A-Za-z0-9_-]*={0,2}', value) is None):
                        raise ValueError
                    decoded = base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)
                    if (len(decoded) != declared_size or len(decoded) > MAX_ATTACHMENT_BYTES
                            or base64.urlsafe_b64encode(decoded).decode('ascii').rstrip('=') != value.rstrip('=')):
                        raise ValueError
                    return decoded
                except (ValueError, UnicodeError, RecursionError, GoogleError):
                    raise GoogleError('malformed_response', status) from None
        except (httpx.HTTPError, OSError):
            raise GoogleError('network_error') from None

    async def get_attachment_data(self, message_id, attachment_id, declared_size):
        """Verified-account bytes for an owner-selected attachment, at most8MiB.

        The caller revalidates attachment membership in the requested message.
        A single 401 refresh is permitted for this read only; other errors have
        no retries. Large responses are serialized to bound peak memory.
        """
        _id(message_id, input_value=True)
        _id(attachment_id, _ATTACHMENT_ID, input_value=True)
        if type(declared_size) is not int or not 0 <= declared_size <= MAX_ATTACHMENT_BYTES:
            raise GoogleError('invalid_input')
        self._check()
        try:
            async with asyncio.timeout(25):
                async with self._attachment_slot, self._slots:
                    self._check()
                    await self._refresh()
                    self._check()
                    version = self._token_version
                    try:
                        result = await self._attachment_wire(message_id, attachment_id, declared_size, self._token)
                        self._check()
                        return result
                    except GoogleError as exc:
                        if exc.code != 'unauthorized':
                            raise
                    await self._refresh(rejected_version=version)
                    self._check()
                    result = await self._attachment_wire(message_id, attachment_id, declared_size, self._token)
                    self._check()
                    return result
        except TimeoutError:
            raise GoogleError('request_timeout') from None

    @staticmethod
    def _plain_body(payload):
        pending, nodes, plain, html = [(payload, 0)], 0, [], []
        while pending:
            part, depth = pending.pop()
            nodes += 1
            if depth > 8 or nodes > 100:
                raise GoogleError("malformed_response")
            part = _object(part)
            body = _object(part.get("body", {}))
            # Never expose or fetch file parts, including inline attachments.
            dispositions = [str(header.get("value", "")).lower()
                            for header in _array(part.get("headers", []), 200)
                            if isinstance(header, dict) and str(header.get("name", "")).lower() == "content-disposition"]
            if (part.get("filename") or body.get("attachmentId")
                    or part.get("mimeType") == "message/rfc822"
                    or any(value.split(";", 1)[0].strip() == "attachment" for value in dispositions)):
                continue
            if part.get("mimeType") in ("text/plain", "text/html") and "data" in body:
                encoded = _string(body["data"], 131072, empty=True)
                try:
                    decoded = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode("utf-8", errors="replace")
                except (ValueError, UnicodeError):
                    raise GoogleError("malformed_response") from None
                if part["mimeType"] == "text/plain":
                    plain.append(decoded)
                else:
                    parser = _InertMailHTML()
                    parser.feed(decoded)
                    parser.close()
                    html.append(parser.text())
            parts = _array(part.get("parts", []), 100)
            pending.extend((child, depth + 1) for child in reversed(parts))
        # Alternative HTML is considered only when no usable plain part exists.
        # No raw HTML or markup attributes can reach the UI or summary provider.
        pieces = plain if any(value.strip() for value in plain) else html
        text = "\n".join(pieces)
        return text[:20000], len(text) > 20000

    async def list_history(self, start_id, page_token=None):
        params = _page_params(100, page_token)
        params["startHistoryId"] = _id(start_id, _HISTORY_ID, input_value=True)
        source = await self._request("GET", GMAIL_URL + "/history", params=params)
        history = []
        for entry in _array(source.get("history", []), 100):
            entry = _object(entry)
            item = {"id": _id(entry.get("id"), _HISTORY_ID)}
            for key in ("messagesAdded", "messagesDeleted", "labelsAdded", "labelsRemoved"):
                if key in entry:
                    changes = []
                    for change in _array(entry[key], 100):
                        change = _object(change)
                        record = {"message": _message_ref(change.get("message"))}
                        if "labelIds" in change:
                            record["labelIds"] = _labels(change["labelIds"])
                        changes.append(record)
                    item[key] = changes
            history.append(item)
        return _next_page(source, {"history": history, "historyId": _id(source.get("historyId"), _HISTORY_ID)})

    async def list_events(self, start, end, max_results=20, page_token=None):
        first, last = _window(start, end)
        params = _page_params(max_results, page_token)
        params.update(timeMin=_iso(first), timeMax=_iso(last), singleEvents="true", orderBy="startTime", showDeleted="false")
        source = await self._request("GET", CALENDAR_URL + "/calendars/primary/events", params=params)
        return _next_page(source, {"items": [_event(event) for event in _array(source.get("items", []), max_results)]})

    async def free_busy(self, start, end):
        """Primary calendar only. Unknown NEVER means free; callers must fail closed."""
        first, last = _window(start, end)
        # Misconfiguration / unverified identity is a caller error, not availability.
        self._check()
        try:
            source = await self._request("POST", CALENDAR_URL + "/freeBusy", payload={"timeMin": _iso(first), "timeMax": _iso(last), "items": [{"id": "primary"}], "calendarExpansionMax": 1})
            if source.get("groups"):
                return Availability(False, reason="calendar_error")
            calendars = _object(source.get("calendars"))
            calendar = _object(calendars.get("primary"))
            if "errors" in calendar and calendar["errors"] != []:
                return Availability(False, reason="calendar_error")
            if _datetime(source.get("timeMin")) != first or _datetime(source.get("timeMax")) != last:
                raise GoogleError("malformed_response")
            intervals = []
            for entry in _array(calendar.get("busy"), 1000):
                entry = _object(entry)
                left, right = _datetime(entry.get("start")), _datetime(entry.get("end"))
                if right <= left:
                    raise GoogleError("malformed_response")
                left, right = max(left, first), min(right, last)
                if left < right:
                    intervals.append((left, right))
            # Normalize overlap, keeping only intervals within the requested window.
            merged = []
            for left, right in sorted(intervals):
                if merged and left <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                else:
                    merged.append((left, right))
            return Availability(True, tuple(BusyInterval(_iso(left), _iso(right)) for left, right in merged))
        except GoogleError as exc:
            return Availability(False, reason=exc.code)

    async def create_event(self, event_id, payload):
        """Caller-confirmed/reserved insert. No automatic retry, even after a 401."""
        body = _creation_payload(event_id, payload)
        source = await self._request("POST", CALENDAR_URL + "/calendars/primary/events", params={"sendUpdates": "none", "conferenceDataVersion": 0, "supportsAttachments": "false"}, payload=body, creating=True)
        try:
            result = _event(source)
            if result["id"] != event_id:
                raise GoogleError("malformed_response")
            return result
        except GoogleError:
            raise GoogleError("uncertain_create", 200) from None

    async def get_event(self, event_id):
        event_id = _id(event_id, _EVENT_ID, input_value=True)
        source = await self._request("GET", CALENDAR_URL + "/calendars/primary/events/" + quote(event_id, safe=""))
        result = _event(source)
        if result["id"] != event_id:
            raise GoogleError("malformed_response")
        return result
