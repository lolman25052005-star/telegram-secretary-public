"""Bounded Google orchestration over injected client/state; no credential I/O.

The owner handler authenticates commands and confirms the exact durable proposal
before calling create_confirmed. Business consumers receive only free/busy/unknown.
No Gmail mutation, invitation, or automatic insert retry. Mail bodies are only
fetched for an owner detail/summary action; AI summaries require explicit consent.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import time

from google_client import Availability, GoogleError
from google_state import GoogleAccount, GoogleStateError, MailHeader
from owner_context import OwnerContextIdentity
from mail_summary import (MailSummary, MailSummaryError, OpenAIMailSummary,
                          GeneratedMailSummary, summary_model, SUMMARY_SECONDS,
                          prepare_summary, safe_mail_text, validated_summary)


MAX_HISTORY_PAGES = 5
MAX_NEW_MESSAGES = 100
MAX_NOTICES = 10
POLL_SECONDS = 55
REQUEST_SECONDS = 27
NOTICE_SECONDS = 8
SOURCE_LABELS = {"Секретарь/Gmail": "gmail", "Секретарь/Яндекс": "yandex",
                 "Секретарь/Университет": "university"}
SOURCE_NAMES = {"gmail": "Gmail", "yandex": "Яндекс", "university": "Университет"}
EXCLUDED_LABELS = frozenset(("SENT", "DRAFT", "SPAM", "TRASH"))


class GoogleServiceError(ValueError):
    """Fixed local reason codes only; never include provider text or event data."""


@dataclass(frozen=True)
class GoogleServiceStatus:
    mail_status: str
    calendar_status: str
    notifications_enabled: bool


@dataclass(frozen=True)
class MailDetail:
    header: MailHeader = field(repr=False)
    text: str = field(repr=False)
    preview: str = field(repr=False)
    truncated: bool
    unavailable: bool


def _instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError
    return parsed.astimezone(timezone.utc)


def _event_matches(proposal, event):
    """Compare the immutable intent, accounting for Google's UTC normalization."""
    try:
        if (not isinstance(event, dict) or event.get("id") != proposal.event_id
                or event.get("status", "confirmed") != "confirmed"
                or event.get("summary") != proposal.title
                or event.get("location") != proposal.location
                or event.get("description", "") != ""):
            return False
        for name in ("start", "end"):
            value = event[name]
            if (set(value) != {"dateTime", "timeZone"}
                    or value["timeZone"] != proposal.time_zone
                    or _instant(value["dateTime"]) != _instant(getattr(proposal, name))):
                return False
        reminders = event.get("reminders")
        return (isinstance(reminders, dict) and reminders.get("useDefault") is False
                and reminders.get("overrides", []) == []
                and not set(reminders) - {"useDefault", "overrides"})
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return False


def _error_status(exc):
    if isinstance(exc, GoogleServiceError):
        return str(exc) if str(exc) in ("stale", "history_stale", "history_overflow", "source_ambiguous") else "unavailable"
    if isinstance(exc, GoogleError):
        if exc.code in ("invalid_grant", "missing_scopes", "refresh_rotation_required", "account_mismatch"):
            return "reauthorization_required"
        if exc.code == "quota":
            return "quota"
        if exc.code in ("unauthorized", "forbidden"):
            return "access_denied"
    return "unavailable"


class GoogleService:
    def __init__(self, client, state, account, *, send_owner, current_owner, summary_provider=None):
        if not isinstance(account, GoogleAccount):
            raise GoogleServiceError("account_invalid")
        self.client, self.state, self.account = client, state, account
        self.send_owner, self.current_owner = send_owner, current_owner
        self._mail_status, self._calendar_status = "not_started", "ready"
        self._notices_enabled = False
        self._started = False
        self._labels = {}
        self._mail_lock = asyncio.Lock()
        self._summary_lock = asyncio.Lock()
        self._summary_provider = summary_provider
        self._browse_cache = {}

    @property
    def status(self):
        return GoogleServiceStatus(self._mail_status, self._calendar_status, self._notices_enabled)

    def _guard(self):
        try:
            owner = self.current_owner()
            current = type(owner) is int and owner == self.account.owner_id
            current = current and self.state.account_is_current(self.account)
        except Exception:
            current = False
        if not current:
            self._mail_status = self._calendar_status = "stale"
            self._notices_enabled = False
            raise GoogleServiceError("stale")

    def _owner_guard(self, identity):
        self._guard()
        try:
            if self.state.current_account(identity) != self.account:
                raise GoogleServiceError("owner_denied")
        except GoogleStateError:
            raise GoogleServiceError("owner_denied") from None

    async def _call(self, operation, *args, timeout=REQUEST_SECONDS, **kwargs):
        self._guard()
        async with asyncio.timeout(timeout):
            result = await operation(*args, **kwargs)
        self._guard()
        return result

    async def _load_labels(self):
        response = await self._call(self.client.list_labels)
        labels, seen = {}, set()
        for item in response["labels"]:
            if item["name"] in SOURCE_LABELS and item.get("type") == "user":
                if item["name"] in seen:
                    raise GoogleServiceError("source_ambiguous")
                seen.add(item["name"])
                labels[item["id"]] = SOURCE_LABELS[item["name"]]
        self._labels = labels

    async def start(self, profile=None):
        """Use a freshly verified profile when supplied; only an absent cursor is baselined."""
        if self._mail_lock.locked():
            return "busy"
        async with self._mail_lock:
            self._notices_enabled = False
            try:
                async with asyncio.timeout(POLL_SECONDS):
                    self._guard()
                    if profile is None:
                        profile = await self._call(self.client.profile)
                    if profile.get("emailAddress", "").casefold() != self.account.email.casefold():
                        raise GoogleServiceError("stale")
                    await self._load_labels()
                    if self.state.get_cursor(self.account) is None:
                        self.state.set_cursor(self.account, profile["historyId"])
                    self._guard()
                    self._started = self._notices_enabled = True
                    self._mail_status = "ready"
                    # Backend delivery remains owner-only; no event details are
                    # returned to a Business availability consumer.
                    identity = OwnerContextIdentity(self.account.owner_id, self.account.owner_id)
                    for proposal in self.state.list_calendar(identity, self.account,
                                                              limit=20, statuses=("created",)):
                        if proposal.notice_state == "pending":
                            await self.notify_calendar_created(proposal.proposal_id)
                    return "ready"
            except asyncio.CancelledError:
                self._mail_status = "cancelled"
                raise
            except Exception as exc:
                self._mail_status = _error_status(exc)
                return self._mail_status

    def _mail_header(self, message):
        labels = set(message.get("labelIds", []))
        if labels & EXCLUDED_LABELS:
            return None
        sources = {self._labels[label] for label in labels if label in self._labels}
        if "INBOX" not in labels and not sources:
            return None
        forwarded = sources - {"gmail"}
        if len(forwarded) > 1:
            raise GoogleServiceError("source_ambiguous")
        source = next(iter(forwarded)) if forwarded else "gmail"
        headers = {}
        for header in message.get("payload", {}).get("headers", []):
            name = header["name"].lower()
            if name in ("from", "subject", "date"):
                # Conflicting duplicates are not trustworthy source headers.
                if name in headers and headers[name] != header["value"]:
                    raise GoogleServiceError("mail_metadata_invalid")
                headers[name] = header["value"]
        # Keep only headers; snippet/body/address inference never enters state.
        return MailHeader(message["id"], headers.get("from", "")[:1000],
                          headers.get("subject", "")[:2000], headers.get("date", "")[:256], source)

    async def poll_mail(self):
        """One in-flight scan, finite pages/messages/time, no queued follow-up run."""
        if self._mail_lock.locked():
            return "busy"
        if not self._started:
            return self._mail_status
        if self._mail_status in ("history_stale", "history_overflow", "stale"):
            return self._mail_status
        async with self._mail_lock:
            try:
                async with asyncio.timeout(POLL_SECONDS):
                    self._guard()
                    self._notices_enabled = False
                    await self._load_labels()
                    cursor = self.state.get_cursor(self.account)
                    if cursor is None:
                        raise GoogleServiceError("history_stale")
                    token, tokens, added, deleted, next_cursor = None, set(), {}, set(), cursor
                    for page in range(MAX_HISTORY_PAGES):
                        try:
                            response = await self._call(self.client.list_history, cursor, page_token=token)
                        except GoogleError as exc:
                            if exc.status in (404, 410):
                                raise GoogleServiceError("history_stale") from None
                            raise
                        if int(response["historyId"]) < int(next_cursor):
                            raise GoogleServiceError("history_invalid")
                        next_cursor = response["historyId"]
                        for item in response["history"]:
                            for change in item.get("messagesAdded", []):
                                added.setdefault(change["message"]["id"], None)
                            for change in item.get("messagesDeleted", []):
                                deleted.add(change["message"]["id"])
                        if len(added) > MAX_NEW_MESSAGES or len(deleted) > 1000:
                            raise GoogleServiceError("history_overflow")
                        token = response.get("nextPageToken")
                        if token is None:
                            break
                        if token in tokens or page + 1 == MAX_HISTORY_PAGES:
                            raise GoogleServiceError("history_overflow")
                        tokens.add(token)
                    headers = []
                    for message_id in added:
                        if message_id in deleted:
                            continue
                        try:
                            message = await self._call(self.client.get_message, message_id, format="metadata")
                        except GoogleError as exc:
                            if exc.status == 404:
                                continue  # A definitively removed message has nothing to notify.
                            raise
                        if message.get("id") != message_id:
                            raise GoogleServiceError("mail_metadata_invalid")
                        header = self._mail_header(message)
                        if header is not None:
                            headers.append((int(message.get("internalDate", "0")), header))
                    headers.sort(key=lambda pair: pair[0])
                    self._guard()
                    if not self.state.commit_mail_batch(self.account, expected_cursor=cursor,
                            next_cursor=next_cursor, items=[item[1] for item in headers]):
                        self._mail_status = "scan_superseded"
                        return self._mail_status
                    self._notices_enabled = True
                    self._mail_status = "ready"
                    await self.send_pending_mail_notices()
                    return self._mail_status
            except asyncio.CancelledError:
                self._notices_enabled = False
                self._mail_status = "cancelled"
                raise
            except Exception as exc:
                self._notices_enabled = False
                self._mail_status = _error_status(exc)
                return self._mail_status

    def recent_mail(self, identity, *, limit=10):
        self._owner_guard(identity)
        result = self.state.recent_mail(self.account, limit=limit)
        self._owner_guard(identity)
        return result

    def _mail_view_guard(self, identity, guard):
        self._owner_guard(identity)
        if not self._view_current(guard):
            raise GoogleServiceError("stale")

    @staticmethod
    def _mail_view_options(source, limit):
        if source not in (None, "gmail", "yandex", "university"):
            raise GoogleServiceError("source_invalid")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise GoogleServiceError("limit_invalid")

    def cached_recent_mail(self, identity, *, source=None, limit=20):
        """A five-minute, account-bound metadata fallback; never cached mail bodies."""
        self._mail_view_options(source, limit)
        self._owner_guard(identity)
        cached = self._browse_cache.get(source)
        if cached is not None and time.monotonic() - cached[0] <= 300:
            return cached[1][:limit]
        headers = self.recent_mail(identity, limit=100)
        return tuple(item for item in headers if source is None or item.source == source)[:limit]

    async def refresh_recent_mail(self, identity, *, source=None, limit=20, guard=None):
        """Explicit owner browse: one page, at most twenty headers, no notices/cursor writes.

        A separate short-lived display cache avoids marking an arriving message
        as notified merely because the owner opened its mailbox before the poll.
        The ordinary history poll and its durable deduplication stay independent.
        """
        self._mail_view_options(source, limit)
        self._mail_view_guard(identity, guard)
        if self._mail_lock.locked():
            raise GoogleServiceError("busy")
        async with self._mail_lock:
            try:
                async with asyncio.timeout(POLL_SECONDS):
                    await self._load_labels()
                    self._mail_view_guard(identity, guard)
                    label_id = None
                    exclusions = "-in:sent -in:drafts -in:spam -in:trash"
                    if source in ("yandex", "university"):
                        ids = [key for key, value in self._labels.items() if value == source]
                        if len(ids) != 1:
                            raise GoogleServiceError("source_not_configured")
                        label_id, query = ids[0], exclusions
                    elif source == "gmail":
                        query = ('{in:inbox label:"Секретарь/Gmail"} '
                                 '-label:"Секретарь/Яндекс" -label:"Секретарь/Университет" ' + exclusions)
                    else:
                        query = ('{in:inbox label:"Секретарь/Gmail" label:"Секретарь/Яндекс" '
                                 'label:"Секретарь/Университет"} ' + exclusions)
                    self._mail_view_guard(identity, guard)
                    response = await self._call(self.client.list_messages, label_id=label_id,
                                                query=query, max_results=limit)
                    self._mail_view_guard(identity, guard)
                    refs = response["messages"]
                    if not isinstance(refs, list) or len(refs) > limit:
                        raise GoogleServiceError("mail_metadata_invalid")
                    semaphore, items = asyncio.Semaphore(4), []
                    async def load(ref):
                        async with semaphore:
                            self._mail_view_guard(identity, guard)
                            try:
                                message = await self._call(self.client.get_message, ref["id"], format="metadata")
                            except GoogleError as exc:
                                if exc.status == 404:
                                    return
                                raise
                            self._mail_view_guard(identity, guard)
                            if message.get("id") != ref["id"]:
                                raise GoogleServiceError("mail_metadata_invalid")
                            header = self._mail_header(message)
                            if header is not None and (source is None or header.source == source):
                                items.append((int(message.get("internalDate", "0")), header))
                    async with asyncio.TaskGroup() as group:
                        for ref in refs:
                            group.create_task(load(ref))
                    self._mail_view_guard(identity, guard)
                    items.sort(key=lambda item: item[0], reverse=True)
                    unique = {header.message_id: header for _, header in items}
                    result = tuple(unique.values())[:limit]
                    self._browse_cache[source] = (time.monotonic(), result)
                    return result
            except asyncio.CancelledError:
                raise
            except GoogleServiceError:
                raise
            except Exception:
                self._mail_view_guard(identity, guard)
                raise GoogleServiceError("unavailable") from None

    async def mail_detail(self, identity, message_id, *, guard=None):
        self._mail_view_guard(identity, guard)
        try:
            async with asyncio.timeout(35):
                await self._load_labels()
                self._mail_view_guard(identity, guard)
                message = await self._call(self.client.get_message, message_id, format="full")
                self._mail_view_guard(identity, guard)
                if message.get("id") != message_id:
                    raise GoogleServiceError("mail_metadata_invalid")
                header = self._mail_header(message)
                if header is None:
                    raise GoogleServiceError("mail_missing")
                text = safe_mail_text(message.get("text", ""))[:20000]
                preview = " ".join(text.split())[:400]
                return MailDetail(header, text, preview, bool(message.get("bodyTruncated")), not bool(text.strip()))
        except asyncio.CancelledError:
            raise
        except GoogleServiceError:
            raise
        except GoogleError as exc:
            raise GoogleServiceError("mail_missing" if exc.status == 404 else _error_status(exc)) from None
        except Exception:
            self._mail_view_guard(identity, guard)
            raise GoogleServiceError("unavailable") from None

    async def summarize_mail(self, identity, message_id, *, explicit=False, guard=None):
        """Only the current owner pressing the summary control authorizes this call."""
        self._mail_view_guard(identity, guard)
        if explicit is not True:
            raise GoogleServiceError("summary_consent_required")
        if self._summary_lock.locked():
            raise GoogleServiceError("busy")
        async with self._summary_lock:
            prepared, claimed = None, False
            try:
                detail = await self.mail_detail(identity, message_id, guard=guard)
                prepared = prepare_summary(detail.header, detail.text, truncated=detail.truncated)
                self._mail_view_guard(identity, guard)
                previous = self.state.mail_summary(self.account, message_id, prepared.fingerprint, include_model=True)
                if previous is not None:
                    status, text, model = previous
                    if status == "ready" and text:
                        return MailSummary(text, True, model=summary_model(model), truncated=prepared.truncated)
                    raise GoogleServiceError("summary_unknown")
                outcome = self.state.claim_mail_summary(self.account, message_id, prepared.fingerprint)
                if outcome != "claimed":
                    raise GoogleServiceError("summary_limit" if outcome == "limit" else "summary_unknown")
                claimed = True
                self._mail_view_guard(identity, guard)
                async with asyncio.timeout(SUMMARY_SECONDS):
                    generated = (await self._summary_provider(prepared) if self._summary_provider is not None
                                 else await OpenAIMailSummary().generate(prepared))
                    model = summary_model(generated.model) if isinstance(generated,GeneratedMailSummary) else None
                    text = validated_summary(generated.text if isinstance(generated,GeneratedMailSummary) else generated)
                self._mail_view_guard(identity, guard)
                if not self.state.finish_mail_summary(self.account, message_id, prepared.fingerprint, text=text, model=model):
                    raise GoogleServiceError("summary_unknown")
                self._mail_view_guard(identity, guard)
                claimed = False
                return MailSummary(text, False, model=model, truncated=prepared.truncated)
            except asyncio.CancelledError:
                raise
            except GoogleServiceError:
                raise
            except MailSummaryError as exc:
                raise GoogleServiceError(str(exc)) from None
            except Exception:
                self._mail_view_guard(identity, guard)
                raise GoogleServiceError("summary_unavailable") from None
            finally:
                if claimed and prepared is not None:
                    try:
                        self.state.finish_mail_summary(self.account, message_id, prepared.fingerprint)
                    except GoogleStateError:
                        pass

    @staticmethod
    def _mail_text(header):
        return (f"📬 Новое письмо · {SOURCE_NAMES[header.source]}\n"
                f"От: {header.sender[:350] or 'не указано'}\n"
                f"Тема: {header.subject[:1000] or '(без темы)'}\n"
                f"Дата: {header.date[:80] or 'не указана'}")

    def _finish_mail_unknown(self, header):
        try:
            self._guard()
            self.state.finish_mail_notice(self.account, header.message_id, outcome="unknown")
        except (GoogleServiceError, GoogleStateError):
            pass  # Durable claimed is also never automatically retried.

    async def send_pending_mail_notices(self):
        count = 0
        if not self._notices_enabled:
            return count
        try:
            async with asyncio.timeout(POLL_SECONDS):
                for _ in range(MAX_NOTICES):
                    self._guard()
                    header = self.state.claim_mail_notice(self.account)
                    if header is None:
                        break
                    try:
                        await self._call(self.send_owner, self._mail_text(header), timeout=NOTICE_SECONDS)
                        self.state.finish_mail_notice(self.account, header.message_id, outcome="sent")
                        count += 1
                    except asyncio.CancelledError:
                        self._finish_mail_unknown(header)
                        raise
                    except Exception:
                        self._finish_mail_unknown(header)
                        self._notices_enabled = False
                        self._mail_status = "delivery_unknown"
                        break
        except TimeoutError:
            self._notices_enabled = False
            self._mail_status = "delivery_unknown"
        return count

    async def list_events(self, identity, start, end, *, limit=20):
        self._owner_guard(identity)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise GoogleServiceError("limit_invalid")
        try:
            response = await self._call(self.client.list_events, start, end, max_results=limit)
            self._owner_guard(identity)
            self._calendar_status = "ready"
            return tuple(response["items"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._calendar_status = _error_status(exc)
            raise GoogleServiceError(self._calendar_status) from None

    async def free_busy(self, start, end):
        """The only Business-facing calendar result: three fixed public verdicts."""
        try:
            value = await self._call(self.client.free_busy, start, end)
            if not isinstance(value, Availability) or value.known is not True:
                self._calendar_status = "availability_unknown"
                return "unknown"
            self._calendar_status = "ready"
            return "busy" if value.busy else "free"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._calendar_status = _error_status(exc)
            return "unknown"

    def _finish_creation_unknown(self, proposal):
        try:
            self._guard()
            self.state.finish_calendar_creation(self.account, proposal.proposal_id,
                                               event_id=proposal.event_id, outcome="unknown")
        except (GoogleServiceError, GoogleStateError):
            pass

    @staticmethod
    def _view_current(guard):
        try:
            return guard is None or guard() is True
        except Exception:
            return False

    async def create_confirmed(self, proposal_id, revision, *, guard=None):
        proposal, attempted = None, False
        try:
            async with asyncio.timeout(85):
                self._guard()
                proposal = self.state.get_calendar(self.account, proposal_id)
                if proposal is None or proposal.revision != revision or proposal.status != "confirmed":
                    return "not_confirmed"
                if not self._view_current(guard):
                    self.state.require_calendar_reconfirmation(self.account, proposal_id, revision)
                    return "stale"
                if len(proposal.title) > 200 or (proposal.location is not None and len(proposal.location) > 500):
                    self.state.require_calendar_reconfirmation(self.account, proposal_id, revision)
                    self._calendar_status = "needs_reconfirmation"
                    return "needs_reconfirmation"
                verdict = await self.free_busy(proposal.start, proposal.end)
                self._guard()
                if not self._view_current(guard):
                    self.state.require_calendar_reconfirmation(self.account, proposal_id, revision)
                    return "stale"
                if verdict != "free":
                    self.state.require_calendar_reconfirmation(self.account, proposal_id, revision)
                    self._calendar_status = "needs_reconfirmation"
                    return "needs_reconfirmation"
                proposal = self.state.claim_calendar_creation(self.account, proposal_id, revision)
                if proposal is None:
                    return "not_confirmed"
                if not self.state.calendar_creation_is_current(self.account, proposal):
                    self._finish_creation_unknown(proposal)
                    return "stale"
                payload = proposal.payload
                payload.pop("id")
                payload["reminders"] = {"useDefault": False}
                # The claim and call have no intervening await. If a synchronous
                # guard nevertheless changes here, retire the unattempted claim
                # permanently rather than allow stale confirmation replay.
                if not self._view_current(guard):
                    self._finish_creation_unknown(proposal)
                    return "stale"
                attempted = True
                try:
                    result = await self._call(self.client.create_event, proposal.event_id, payload)
                    reconcile = not _event_matches(proposal, result)
                except GoogleError as exc:
                    if exc.code not in ("uncertain_create", "conflict", "request_timeout", "network_error"):
                        raise
                    reconcile = True
                except TimeoutError:
                    reconcile = True
                if reconcile:
                    # A single bounded GET of the already claimed ID is safe;
                    # absence/error never starts another insert or a different ID.
                    result = await self._call(self.client.get_event, proposal.event_id)
                self._guard()
                if not _event_matches(proposal, result):
                    self._finish_creation_unknown(proposal)
                    self._calendar_status = "creation_unknown"
                    return "unknown"
                if not self.state.finish_calendar_creation(self.account, proposal_id,
                        event_id=result["id"], outcome="created"):
                    return "unknown"
                completed = self.state.get_calendar(self.account, proposal_id)
                if completed.status != "created":
                    self._calendar_status = "creation_unknown"
                    return "unknown"
                self._calendar_status = "ready"
                await self.notify_calendar_created(proposal_id)
                return "created"
        except asyncio.CancelledError:
            if attempted and proposal is not None:
                self._finish_creation_unknown(proposal)
            self._calendar_status = "creation_unknown" if attempted else "cancelled"
            raise
        except Exception as exc:
            if attempted and proposal is not None:
                self._finish_creation_unknown(proposal)
            status = _error_status(exc)
            self._calendar_status = "creation_unknown" if attempted and status != "stale" else status
            return "stale" if status == "stale" else "unknown"

    async def notify_calendar_created(self, proposal_id):
        """Recover an unclaimed verified-success notice, including after a restart."""
        proposal = None
        try:
            self._guard()
            proposal = self.state.claim_calendar_notice(self.account, proposal_id)
            if proposal is None:
                return False
            text = (f"📅 Событие создано в основном календаре.\n{proposal.title[:200]}\n"
                    f"Начало: {proposal.start}\nОкончание: {proposal.end}\nЧасовой пояс: {proposal.time_zone}")
            await self._call(self.send_owner, text, timeout=NOTICE_SECONDS)
            self.state.finish_calendar_notice(self.account, proposal_id, outcome="sent")
            return True
        except BaseException as exc:
            if proposal is not None:
                try:
                    self._guard()
                    self.state.finish_calendar_notice(self.account, proposal_id, outcome="unknown")
                except (GoogleServiceError, GoogleStateError):
                    pass
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not isinstance(exc, Exception):
                raise
            self._calendar_status = "delivery_unknown"
            return False
