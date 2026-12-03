"""Neutral scheduling in authorized Business conversations; never calendar metadata."""
import asyncio
from dataclasses import dataclass, field
import json
import re
import time

from calendar_intent import DATE_DAY_PATTERN, MONTH_NAMES, PROPOSED_DURATION_NOTICE, merge_turn, propose_business_interval, render_availability, requests_meeting
from google_menu import clean, _when


@dataclass
class _DraftSession:
    generation: tuple
    draft: object = field(repr=False)
    expires_at: float
    checks: list = field(default_factory=list)
    completed: object = field(default=None, repr=False)


@dataclass(frozen=True)
class CalendarReply:
    text: str = field(repr=False)
    message_ids: tuple = ()
    checked_at: float | None = None
    owner_decision: bool = False


_CANCEL = re.compile(r'^\s*(?:отмена|отбой|не надо|передумал(?:а)?|отмени(?:ть)?(?: встречу| предложение)?|забудь про встречу)[.!?\s]*$', re.I)
_CORRECTION = re.compile(r'^\s*(?:нет\b|лучше\b|давай лучше\b|перенеси|перенесем|поменяй|измени|вместо\b)', re.I)
_FIELD = re.compile(r'^\s*(?:название\s*:|тема\s*:|место\s*:|адрес\s*:|локация\s*:|[«"]|(?:в|с|до)\s+\d{1,2}:\d{2}|\d{1,2}:\d{2}|\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}|(?:сегодня|завтра|послезавтра)\b|(?:на\s+)?\d{1,3}\s*(?:мин|час)|(?:на\s+)?(?:час|полчаса|полтора часа)\b|[A-Za-z_]+/[A-Za-z_]+\b|(?:часовой пояс|utc|мск)\b)', re.I)
_WORD_DATE_FIELD = re.compile(r'^\s*' + DATE_DAY_PATTERN + r'\s*(?:' + '|'.join(MONTH_NAMES) + r')\b', re.I)
_SHORT_FOLLOWUP = re.compile(
    r'\s*(?:(?:а|тогда|а тогда|лучше)\s+)?(?:(?:сегодня|завтра|послезавтра)\s+)?'
    r'(?:в\s+)?\d{1,2}(?::\d{2})?(?:\s+час(?:а|ов)?)?(?:\s+по москве|\s+мск)?[?!.\s]*',re.I)


def _is_field(value):
    return bool(_FIELD.search(value) or _WORD_DATE_FIELD.search(value) or _SHORT_FOLLOWUP.fullmatch(value))


class BusinessCalendar:
    def __init__(self, service_getter, *, clock=time.monotonic):
        self.service_getter = service_getter
        self.clock = clock
        self.sessions = {}
        self.slots = asyncio.Semaphore(2)
        self.active = set()

    def delivery_guard(self, owner_id):
        """Capture the exact Google account lease before any awaited delivery work."""
        service = self.service_getter()
        account = service.account if service is not None else None
        if service is None:
            # Only the fixed 'could not check' response can use an absent connection.
            return lambda: self.service_getter() is None

        def valid():
            try:
                return (service is not None and account is not None
                        and self.service_getter() is service and service.account is account
                        and account.owner_id == owner_id
                        and service.state.account_is_current(account) is True)
            except Exception:
                return False

        return valid

    def _collect(self, text, message, saved, turns):
        """Original timestamps stay attached to each explicitly relevant turn."""
        current = saved.draft if saved else None
        completed = saved.completed if saved else None
        result, ids, supersedes = None, [], False
        for value, source in turns or ((text, message),):
            if not isinstance(value, str):
                continue
            if _CANCEL.fullmatch(value) and (current is not None or completed is not None
                                            or re.search(r'встречу|предложение', value, re.I)):
                return None, (*ids, source.message_id), True, False
            fresh = merge_turn(value, sent_at=source.date)
            correction = _CORRECTION.search(value)
            correction_body = value[correction.end():].lstrip(' ,:;-') if correction else ''
            explicit = bool(_is_field(value) or (correction and (
                _is_field(correction_body) or re.search(r'\b(?:вечером|утром|днем|ночью|в пять|в шесть)\b', correction_body, re.I))))
            if current is None and completed is not None and explicit:
                current = completed
            if not fresh.recognized and not (current is not None and explicit):
                # A topic change also ends context within one collected burst.
                current = completed = None
                continue
            if current is not None:
                hour_only = re.fullmatch(r'\s*(?:(?:а|тогда|а тогда|лучше)\s+)?(\d{1,2})[?!.\s]*',value,re.I)
                if hour_only and current.date:
                    value = 'в '+hour_only[1]
            result = merge_turn(value, sent_at=source.date, draft=current)
            if result.recognized:
                if result.draft is not None and not result.draft.availability_only:
                    supersedes = supersedes or requests_meeting(value) or (explicit and current is not None)
                ids.append(source.message_id)
                current = result.draft
        return result, tuple(ids), False, supersedes

    def wants(self, text, *, message, owner_id, key, turns=None):
        saved = self.sessions.get((owner_id, *key))
        saved = saved if self.service_getter() is not None and saved and saved.expires_at > self.clock() else None
        result, ids, cancelled, _supersedes = self._collect(text, message, saved, turns)
        recognized = bool(ids) and (cancelled or result is not None)
        if not recognized and saved:
            # The contact changed topic. Preserve only the separate rate history.
            saved.draft = saved.completed = None
        return recognized

    async def __call__(self, text, *, message, owner_id, key, generation, guard, turns=None, authorize=None):
        service = self.service_getter()
        if guard() is not True or (service is not None and service.account.owner_id != owner_id):
            return None
        if service is None:
            _, ids, _, _ = self._collect(text,message,None,turns)
            if ids:
                return CalendarReply(render_availability('unknown'), ids)
            return None
        now = self.clock()
        identity = (owner_id, *key)
        account_generation = (*generation, service.account.generation)
        saved = self.sessions.get(identity)
        checks = [stamp for stamp in saved.checks if stamp > now - 600] if saved else []
        if saved and (saved.expires_at <= now or saved.generation != account_generation):
            saved.draft = saved.completed = None
        result, ids, cancelled, supersedes = self._collect(text, message, saved, turns)
        if not ids:
            return None
        if result is not None:
            result = propose_business_interval(result, sent_at=message.date)
        if guard() is not True:
            return CalendarReply('', ids)
        session = _DraftSession(account_generation, None if result is None else result.draft,
                                now + 1200, checks, saved.completed if saved else None)
        if len(self.sessions) >= 128 and identity not in self.sessions:
            oldest = min(self.sessions, key=lambda item: self.sessions[item].expires_at)
            self.sessions.pop(oldest, None)
        self.sessions[identity] = session

        google_current = self.delivery_guard(owner_id)

        def current():
            return (guard() is True and self.service_getter() is service
                    and self.sessions.get(identity) is session
                    and google_current())

        async def authorized():
            if not current():
                return False
            if authorize is not None and await authorize() is not True:
                return False
            return current()

        if cancelled:
            if not await authorized():
                return CalendarReply('', ids)
            count = service.state.cancel_business_calendar(service.account,
                json.dumps(identity, separators=(',', ':')))
            session.draft = session.completed = None
            if not current():
                return CalendarReply('', ids)
            text = ('Предложение снято с ожидания записи.' if count else
                    'Предложение снято. Если встреча уже в календаре, её перенос нужно подтвердить отдельно.')
            return CalendarReply(text, ids)
        if supersedes:
            # A new invitation/correction retires the old unstarted proposal even
            # if the replacement is busy, unknown, incomplete or rate limited.
            # A pure availability question is not an implicit cancellation.
            if not await authorized():
                return CalendarReply('', ids)
            service.state.cancel_business_calendar(service.account,
                json.dumps(identity, separators=(',', ':')))
            session.completed = None
        if result.draft is None:
            return CalendarReply(result.question or 'Когда планируется встреча?', ids, owner_decision=True)
        if not result.interval_complete:
            return CalendarReply(result.question or 'Во сколько проверить?', ids, owner_decision=not result.draft.availability_only)
        if len(checks) >= 3 or self.slots.locked() or identity in self.active:
            return CalendarReply('Сейчас не получается проверить ещё одно время. Попробуй чуть позже', ids)
        self.active.add(identity)
        try:
            async with self.slots:
                if not current():
                    return CalendarReply('', ids)
                checks.append(now)
                verdict = await service.free_busy(result.start, result.end)
                checked_at = self.clock()
                if not await authorized():
                    return CalendarReply('', ids)
                answer = render_availability('potentially_free' if verdict == 'free' else verdict,
                                             result.start, result.end, zone=result.draft.zone,
                                             availability_only=result.draft.availability_only,
                                             duration_proposed=result.draft.duration_proposed)
                if verdict != 'free' or result.draft.availability_only:
                    return CalendarReply(answer, ids, checked_at, not result.draft.availability_only)
                if not result.complete:
                    return CalendarReply(answer + '\n\n' + (result.question or 'О чём будет встреча?'), ids, checked_at, True)
                proposal = service.state.prepare_calendar(service.account,
                    title=result.draft.title, start=result.start, end=result.end,
                    time_zone=result.draft.zone, location=result.draft.location,
                    interlocutor_key=json.dumps(identity, separators=(',', ':')),
                    duration_proposed=result.draft.duration_proposed)
                if not current():
                    return CalendarReply('', ids)
                session.completed, session.draft = result.draft, None
                try:
                    async with asyncio.timeout(8):
                        await service.send_owner('ПРЕДЛОЖЕНА ВСТРЕЧА\n\n'
                            + clean(proposal.title) + '\n' + _when(proposal.start, proposal.end)
                            + ('\n\n⚠️ ' + PROPOSED_DURATION_NOTICE if proposal.duration_proposed else '')
                            + '\n\nОткройте «📅 Календарь» → «Предложения встреч», '
                            'чтобы проверить детали и подтвердить запись. Событие пока не создано.')
                except Exception:
                    pass
                if not current():
                    return CalendarReply('', ids)
                return CalendarReply(answer + '\n\nПредложение сохранил, встреча ещё не подтверждена', ids, checked_at, True)
        finally:
            self.active.discard(identity)
