"""Pure deterministic collection of one meeting proposal, never authorization.

Supported dates: YYYY-MM-DD, DD.MM[.YYYY], Russian month names and relative days.
Supported times: 24-hour H:MM; an explicit interval or duration is required.
A missing year means the source message's local year, never an implicit rollover.
Vague times, alternatives, DST ambiguity or an invalid zone ask for clarification.
No wall clock, model, calendar, or other I/O is used.
``sent_at`` must be the original aware timestamp of this particular message.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date as Date, datetime, time as Time, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from reply_safety import class_task_help_requested, requests_in_person_visit


DEFAULT_ZONE = "Europe/Moscow"
MAX_FUTURE_YEARS = 10
MAX_TEXT = 4096
PROPOSED_DURATION_NOTICE = ("Длительность предложена автоматически: 30 минут. Собеседник её не подтверждал; "
                            "проверьте окончание перед записью.")
_SCHEDULE = re.compile(r"встреч|встрет|созвон|\b(?:свобод(?:ен|на|ны|но|ное|ного|ный|ная|ную|ным|ные|ных)|занят(?:а|ы|о|ость|ости)?)\b|удобно|запланир|календар|запис(?:ать|аться|и\b)|перенес|перенос|смож(?:ешь|ете|ет).{0,30}(?:завтра|сегодня|\d{1,2}:)", re.I)
_AVAILABILITY = re.compile(r"\b(?:свобод\w*|занят(?:а|ы|о)?|удобно|смож(?:ешь|ете|ет))\b", re.I)
_CLOCK_WORDS = ('ноль','час','два','три','четыре','пять','шесть','семь','восемь','девять','десять',
                'одиннадцать','двенадцать','тринадцать','четырнадцать','пятнадцать','шестнадцать',
                'семнадцать','восемнадцать','девятнадцать','двадцать','двадцать один','двадцать два','двадцать три')
_CLOCK_WORD = '|'.join(sorted(_CLOCK_WORDS,key=len,reverse=True))
_CLOCK_FOLLOW = (r'(?=\s*(?:$|[?!.,;]|[-–—]|\b(?:позвонить|созвониться|встретиться|'
                 r'свобод(?:ен|на|ны)|занят(?:а|ы)?|удобно|мск|по москве|сегодня|'
                 r'завтра|послезавтра|на|до|по|или|либо|после|перед)\b))')
_SPOKEN_HOUR = re.compile(r'\bв\s+('+_CLOCK_WORD+r')(?:\s+(утра|вечера))?'
    + _CLOCK_FOLLOW,re.I)
_PHONE_TIME = r'в\s+(?:\d{1,2}(?::\d{2})?|(?:'+_CLOCK_WORD+r'))(?:\s+час(?:а|ов)?)?'
_PHONE_WHEN = r'(?:(?:сегодня|завтра|послезавтра|'+_PHONE_TIME+r')\s+){0,2}'
_PERSONAL_PHONE = re.compile(
    r"\b(?:можно(?: ли)?|могу(?: ли)?(?: я)?|когда (?:можно|удобно))\s+"
    + _PHONE_WHEN + r"(?:(?:тебе|вам)\s+" + _PHONE_WHEN + r"позвонить|"
    r"позвонить\s+(?:тебе|вам))\b|"
    r"\b(?:тебе|вам)\s+можно\s+позвонить\b", re.I)
_INVITATION = re.compile(r"\b(?:встрет(?:иться|имся|ишься|итесь)|созвон(?:иться|имся|ишься|итесь)|"
                         r"запланир\w*|перенес\w*|перенос\w*)\b|^\s*(?:давай\s+)?встреча\b", re.I)
_ACADEMIC_SCHEDULE = re.compile(
    r"\b(?:лекци\w*|пар(?:а|у|е|ы|ой|ам|ами|ах)|заняти\w*|семинар\w*|расписани\w*|"
    r"пересдач\w*|экзамен\w*|зач[её]т\w*|коллоквиум\w*|аудитори\w*|кабинет\w*|"
    r"преподавател\w*|кафедр\w*)\b", re.I)
_PERSONAL_SCHEDULE = re.compile(
    r"\b(?:ты|вы|виктор)\b[^,?!;]{0,45}?\b(?:свободен|свободна|свободны|занят|занята|заняты)\b|"
    r"\b(?:свободен|занят)\s+(?:ли\s+)?(?:ты|виктор)\b|\b(?:тебе|вам)\s+удобно\b|"
    r"\b(?:тво[её]м|твой|вашем|ваш)\s+календар\w*|\b(?:созвонимся|встретимся)\b|"
    r"\b(?:давай(?:те)?|можем|сможешь|сможете|предлагаю)\b[^?!;]{0,45}?\b(?:встретиться|созвониться)\b|"
    r"^\s*(?:свободен|занят)\s+(?:после|перед|сегодня|завтра|послезавтра|в\s+\d)|"
    r"^\s*(?:давай(?:те)?\s+)?встреча\b", re.I)
_QUESTION_BOUNDARY = re.compile(r"(?<=[?!;])\s+|,\s*|\s+(?:и|а)\s+(?=(?:ты|вы|когда|где|во сколько|сможешь|сможете|как|есть ли)\b)", re.I)
_DATE = re.compile(r"(?<![\d.])(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}(?:\.\d{4})?)(?!\d)(?!\.\d)")
MONTH_NAMES = ("января", "февраля", "марта", "апреля", "мая", "июня",
               "июля", "августа", "сентября", "октября", "ноября", "декабря")
_DAY_WORDS = {word: index for index, word in enumerate((
    "первого", "второго", "третьего", "четвертого", "пятого", "шестого", "седьмого",
    "восьмого", "девятого", "десятого", "одиннадцатого", "двенадцатого", "тринадцатого",
    "четырнадцатого", "пятнадцатого", "шестнадцатого", "семнадцатого", "восемнадцатого",
    "девятнадцатого", "двадцатого"), 1)}
_DAY_WORDS.update({"двадцать " + word: 20 + value for word, value in tuple(_DAY_WORDS.items()) if value <= 9})
_DAY_WORDS.update({"тридцатого": 30, "тридцать первого": 31})
DATE_DAY_PATTERN = r"(?:\d{1,2}|" + "|".join(re.escape(word).replace(r"\ ", r"\s+")
                                               for word in sorted(_DAY_WORDS, key=len, reverse=True)) + ")"
_WORD_DATE = re.compile(r"(?<!\w)(" + DATE_DAY_PATTERN + r")\s*(" + "|".join(MONTH_NAMES) +
                        r")(?:\s+(\d{4})(?:\s*г(?:ода|\.)?)?)?(?!\w)", re.I)
_RELATIVE = re.compile(r"\b(послезавтра|завтра|сегодня)\b", re.I)
_TIME = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])")
_WHOLE_HOUR = re.compile(
    r"(?P<prefix>\b(?:в|с|до|по)\s+)(?P<hour>\d{1,2})(?![\w:]|[.,/-]\d)"
    r"(?:\s+час(?:а|ов)?\b)?" + _CLOCK_FOLLOW)
_DURATION = re.compile(r"(?<![\w.,])(\d{1,3}(?:[.,]\d{1,2})?)\s*(час(?:а|ов)?|ч\b|минут(?:а|ы|у)?|мин\b)", re.I)
_IANA = re.compile(r"\b[A-Za-z_]+/[A-Za-z_]+(?:/[A-Za-z_]+)?\b")
_TITLE = re.compile(r"(?:^|[;\n])\s*(?:название|тема)\s*:\s*([^;\n]+)", re.I)
_LOCATION = re.compile(r"(?:^|[;\n])\s*(?:место|адрес|локация)\s*:\s*([^;\n]+)", re.I)
_VAGUE = re.compile(r"\b(?:утром|вечером|днем|ночью|после\s+обеда|в\s+(?:час|два|три|четыре|пять|шесть|семь|восемь|девять|десять|одиннадцать|двенадцать))\b", re.I)


@dataclass(frozen=True, slots=True)
class MeetingDraft:
    title: str | None = None
    date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    duration_minutes: int | None = None
    zone: str = DEFAULT_ZONE
    location: str | None = None
    source_timestamp: str = ""
    last_timestamp: str = ""
    revision: int = 0
    ambiguous_fields: tuple[str, ...] = ()
    duration_proposed: bool = False
    availability_only: bool = False

    @property
    def missing_fields(self):
        fields = []
        if not self.title:
            fields.append("title")
        if not self.date:
            fields.append("date")
        if not self.start_time:
            fields.append("start_time")
        if not self.end_time and self.duration_minutes is None:
            fields.append("duration")
        return tuple(fields)


@dataclass(frozen=True, slots=True)
class IntentResult:
    recognized: bool
    draft: MeetingDraft | None = None
    question: str | None = None
    complete: bool = False
    start: str | None = None
    end: str | None = None
    ambiguous: bool = False
    interval_complete: bool = False


def _question(value):
    return value.rstrip()


def _spoken_clock(text):
    def render(m):
        hour = _CLOCK_WORDS.index(m[1].casefold())
        period = (m[2] or '').casefold()
        if (not period and 1 <= hour < 11) or (period and not 1 <= hour < 12):
            return m[0]
        return f'в {hour + (12 if period == "вечера" else 0)}:00'
    return _SPOKEN_HOUR.sub(render, text)


def requests_meeting(text):
    """Explicit invitation/title, not merely mention of meeting availability."""
    if not isinstance(text, str) or len(text) > MAX_TEXT:
        return False
    if _TITLE.search(text):
        return True
    value = _LOCATION.sub(" ", text)
    value = re.sub(r'[«"]([^»"\n]{1,200})[»"]', " ", value)
    return bool(_INVITATION.search(value.casefold().replace("ё", "е")) or requests_in_person_visit(value))


def academic_schedule_only(text):
    """A class timetable has no relationship to the owner's personal free/busy."""
    return bool(_ACADEMIC_SCHEDULE.search(text) and not requests_in_person_visit(text) and not (
        _TITLE.search(text) or _LOCATION.search(text) or _PERSONAL_SCHEDULE.search(text) or _PERSONAL_PHONE.search(_spoken_clock(text))))


def split_calendar_question(text):
    """Keep the academic clause for the authorized sources route, in either order."""
    if len(text) <= MAX_TEXT and _ACADEMIC_SCHEDULE.search(text) and not _TITLE.search(text):
        for boundary in _QUESTION_BOUNDARY.finditer(text):
            left, right = text[:boundary.start()].strip(), text[boundary.end():].strip()
            for academic, personal in ((left, right), (right, left)):
                if academic_schedule_only(academic) and (_PERSONAL_SCHEDULE.search(personal) or _PERSONAL_PHONE.search(_spoken_clock(personal))):
                    return personal, academic
    return text, ''


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _parse_timestamp(value):
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if _aware(parsed) else None
    except (ValueError, TypeError, AttributeError):
        return None


def _localize(day, hour, zone):
    naive = datetime.combine(Date.fromisoformat(day), Time.fromisoformat(hour))
    first, second = naive.replace(tzinfo=zone, fold=0), naive.replace(tzinfo=zone, fold=1)
    valid_first = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == naive
    valid_second = second.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == naive
    if not valid_first or not valid_second or first.utcoffset() != second.utcoffset():
        raise ValueError("ambiguous_local_time")
    return first


def _latest_start(sent_at):
    current = sent_at.astimezone(timezone.utc)
    year = min(9999, current.year + MAX_FUTURE_YEARS)
    try:
        return current.replace(year=year)
    except ValueError:  # Leap-day anniversary in a non-leap year.
        return current.replace(year=year, day=28)


def _interval(draft, sent_at):
    """Return interval plus a fixed local error field, never guessed dates/hours."""
    if any(field in draft.ambiguous_fields for field in ("date", "start_time", "end_time", "duration", "zone")):
        return None, None, None
    if not draft.date or not draft.start_time or (not draft.end_time and draft.duration_minutes is None):
        return None, None, None
    try:
        zone = ZoneInfo(draft.zone)
        start = _localize(draft.date, draft.start_time, zone)
        if draft.end_time:
            end = _localize(draft.date, draft.end_time, zone)
            # No implicit next-day rollover: ask for an unambiguous duration.
            if end <= start:
                return None, None, "end_time"
            if draft.duration_minutes is not None and end.astimezone(timezone.utc) - start.astimezone(timezone.utc) != timedelta(minutes=draft.duration_minutes):
                return None, None, "duration"
        else:
            if type(draft.duration_minutes) is not int or not 1 <= draft.duration_minutes <= 480:
                return None, None, "duration"
            end = (start.astimezone(timezone.utc) + timedelta(minutes=draft.duration_minutes)).astimezone(zone)
        duration = end.astimezone(timezone.utc) - start.astimezone(timezone.utc)
        if not timedelta(0) < duration <= timedelta(hours=8):
            return None, None, "duration"
        if not sent_at.astimezone(timezone.utc) < start.astimezone(timezone.utc) <= _latest_start(sent_at):
            return None, None, "date"
        return start, end, None
    except (ValueError, TypeError, ZoneInfoNotFoundError, OverflowError):
        return None, None, "zone"


def _ask_for(draft):
    fields = set(draft.missing_fields) | set(draft.ambiguous_fields)
    if "zone" in fields:
        return _question("В каком часовом поясе указано время?")
    if "date" in fields:
        if draft.availability_only:
            return _question("На какую дату проверить?")
        return _question("На какую дату планируется встреча?")
    if "start_time" in fields:
        if draft.availability_only:
            return _question("Во сколько проверить?")
        return _question("Во сколько удобно?")
    if {"duration", "end_time"} & fields:
        return _question("До скольки планируется встреча?")
    if "title" in fields:
        return _question("Как назвать встречу? Напишите «Название: …».")
    if "location" in fields:
        return _question("Где встретимся? Напишите «Место: …».")
    return _question("Какие сведения о встрече нужно уточнить?")


def merge_turn(text, *, sent_at, draft=None, owner_mode=False):
    """Merge explicit fields from one turn; no confirmation/creation capability.

    A title-only answer is accepted while title is the only missing field.
    Explicit labels ``Название:`` / ``Место:`` can always update those values.
    Later explicit date/start/end/duration corrections replace that field only;
    a new duration replaces an old end and a new end replaces an old duration.
    ``interval_complete`` permits checking availability before asking the title.
    Dates without a year use the message's local year. Earlier timestamps never overwrite
    a newer draft. Equal-second distinct messages are allowed: the caller must
    enforce real message-ID ordering/deduplication, identity and revision CAS.
    """
    if not isinstance(text, str):
        return IntentResult(bool(draft is not None or owner_mode), draft, _question("Напишите сведения о встрече текстом или отправьте голосовое сообщение."), ambiguous=True)
    if not owner_mode and class_task_help_requested(text) and not requests_meeting(text):
        # "Сможешь помочь на паре завтра?" is task intake, not a calendar
        # availability request. Presence/terms still go through reply safety.
        return IntentResult(False)
    normalized = text[:MAX_TEXT].casefold().replace("ё", "е")
    if not owner_mode and academic_schedule_only(normalized):
        return IntentResult(False)
    recognized = draft is not None or owner_mode or requests_in_person_visit(normalized) or bool(_SCHEDULE.search(normalized) or _PERSONAL_PHONE.search(_spoken_clock(normalized))) or bool((_DATE.search(normalized) or _WORD_DATE.search(normalized) or _RELATIVE.search(normalized)) and _TIME.search(normalized))
    if not recognized:
        return IntentResult(False)
    if draft is not None and not isinstance(draft, MeetingDraft):
        return IntentResult(True, question=_question("Не удалось восстановить сведения. Укажите название, полную дату, начало и длительность встречи."), ambiguous=True)
    if not _aware(sent_at):
        return IntentResult(True, draft, _question("Не удалось определить дату исходного сообщения. Пришлите сведения о встрече новым сообщением."), ambiguous=True)
    if not text.strip() or len(text) > MAX_TEXT or any(ord(char) < 32 and char not in "\n\t" for char in text):
        return IntentResult(True, draft, _question("Пришлите сведения о одной встрече одним сообщением до 4096 символов: название, дата, начало и длительность."), ambiguous=True)
    if draft and draft.last_timestamp:
        previous_time = _parse_timestamp(draft.last_timestamp)
        if previous_time is None or sent_at < previous_time:
            return IntentResult(True, draft, _question("Уже есть более новое уточнение. Пришлите актуальные сведения новым сообщением."), ambiguous=True)
    timestamp = sent_at.astimezone(timezone.utc).isoformat()
    current = replace(draft or MeetingDraft(source_timestamp=timestamp, availability_only=not owner_mode), last_timestamp=timestamp,
                      revision=(draft.revision if draft else 0) + 1)
    values, ambiguity = {}, set(current.ambiguous_fields)
    supplied = set()

    # Labelled title/location are data, never executable commands or account IDs.
    title_matches = list(_TITLE.finditer(text))
    location_matches = list(_LOCATION.finditer(text))
    quote_matches = list(re.finditer(r"[«\"]([^»\"\n]{1,200})[»\"]", text))
    excluded = [match.span() for match in title_matches + location_matches + quote_matches]
    parsing = "".join(" " if any(left <= index < right for left, right in excluded) else char for index, char in enumerate(normalized))
    # Normalize only an explicitly introduced hour in an already recognized scheduling request.
    # Dotted dates, class numbers, durations and vague times still follow their own grammar.
    parsing = _WHOLE_HOUR.sub(lambda m: m['prefix'] + m['hour'] + ':00', _spoken_clock(parsing))
    # A question about availability never authorizes a meeting proposal. Bare
    # date/time follow-ups retain intent; a later explicit invitation can change it.
    if owner_mode or title_matches or _INVITATION.search(parsing) or requests_in_person_visit(parsing):
        values["availability_only"] = False
    elif _AVAILABILITY.search(parsing) or _PERSONAL_PHONE.search(parsing):
        values["availability_only"] = True
    if title_matches:
        if len(title_matches) != 1 or not 1 <= len(title_matches[0][1].strip()) <= 200:
            ambiguity.add("title")
        else:
            values["title"] = title_matches[0][1].strip()
            ambiguity.discard("title")
            supplied.add("title")
    if location_matches:
        if len(location_matches) != 1 or len(location_matches[0][1].strip()) > 500:
            ambiguity.add("location")
        else:
            values["location"] = location_matches[0][1].strip() or None
            ambiguity.discard("location")
            supplied.add("location")

    # Ignore zone-like text inside an explicitly labelled title or location.
    zones = [match[0] for match in _IANA.finditer(text) if not any(left <= match.start() < right for left, right in excluded)]
    if re.search(r"\b(?:мск|москва|по москве|московск\w*)\b", parsing):
        zones.append(DEFAULT_ZONE)
    if re.search(r"\butc\b", parsing, re.I) and not _IANA.search(parsing):
        if re.search(r"\bUTC\s*[+-]", text, re.I):
            ambiguity.add("zone")
        else:
            zones.append("UTC")
    zone_hint = bool(re.search(r"часов\w*\s+пояс|по\s+(?:местному|\w+скому)\s+времени|по\s+времени|\bGMT\b", parsing, re.I))
    if zones:
        if len(set(zones)) != 1:
            ambiguity.add("zone")
        else:
            try:
                ZoneInfo(zones[0])
                values["zone"] = zones[0]
                ambiguity.discard("zone")
                supplied.add("zone")
            except (ZoneInfoNotFoundError, ValueError):
                ambiguity.add("zone")
    elif zone_hint:
        ambiguity.add("zone")
    if re.search(r"\b(?:utc|gmt)\s*[+-]", parsing):
        ambiguity.add("zone")
    zone_name = values.get("zone", current.zone)
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        zone = None
        ambiguity.add("zone")

    date_candidates, date_invalid = [], False
    date_matches = list(_DATE.finditer(parsing))
    for match in date_matches:
        value = match[0]
        if re.search(r"\b(?:не|после|до|около|примерно)\s*$", parsing[max(0, match.start() - 20):match.start()]):
            date_invalid = True
        try:
            if "-" in value:
                parsed = Date.fromisoformat(value)
            else:
                segments = value.split(".")
                if len(segments) == 2 and zone is not None:
                    segments.append(str(sent_at.astimezone(zone).year))
                if len(segments) != 3:
                    raise ValueError
                parsed = Date(int(segments[2]), int(segments[1]), int(segments[0]))
            date_candidates.append(parsed.isoformat())
        except ValueError:
            date_invalid = True
    word_dates = list(_WORD_DATE.finditer(parsing))
    for match in word_dates:
        if re.search(r"\b(?:не|после|до|около|примерно)\s*$", parsing[max(0, match.start() - 20):match.start()]):
            date_invalid = True
        # A malformed explicit year must not silently become this year.
        if re.match(r"\s+\d+(?![\d:])(?=\s|[.;,!?]|$)", parsing[match.end():]):
            date_invalid = True
        try:
            year = int(match[3]) if match[3] else sent_at.astimezone(zone).year if zone else None
            day_text = re.sub(r"\s+", " ", match[1])
            day = int(day_text) if day_text.isdigit() else _DAY_WORDS[day_text]
            parsed = Date(year, MONTH_NAMES.index(match[2]) + 1, day)
            date_candidates.append(parsed.isoformat())
        except (ValueError, TypeError):
            date_invalid = True
    for match in _RELATIVE.finditer(parsing):
        if re.search(r"\b(?:не|после|до)\s*$", parsing[max(0, match.start() - 20):match.start()]):
            date_invalid = True
        if zone is None:
            date_invalid = True
        else:
            day = sent_at.astimezone(zone).date() + timedelta(days={"сегодня": 0, "завтра": 1, "послезавтра": 2}[match[0]])
            date_candidates.append(day.isoformat())
    if re.search(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b|(?<!\d)\d{1,2}\.\d{1,2}\.\d{1,3}(?!\d)", parsing):
        date_invalid = True
    if date_invalid or len(set(date_candidates)) > 1:
        ambiguity.add("date")
    elif date_candidates:
        values["date"] = date_candidates[0]
        ambiguity.discard("date")
        supplied.add("date")
    elif re.search(r"\b(?:понедельник|вторник|среду|четверг|пятницу|субботу|воскресенье|на следующей неделе)\b", parsing):
        ambiguity.add("date")

    times = list(_TIME.finditer(parsing))
    valid_times = []
    invalid_time = False
    for match in times:
        hour, minute = int(match[1]), int(match[2])
        if hour > 23 or minute > 59:
            invalid_time = True
        valid_times.append(f"{hour:02d}:{minute:02d}")
    alternatives = bool(re.search(r"\b(?:или|либо)\b", parsing))
    if invalid_time or len(times) > 2 or (len(times) > 1 and alternatives):
        ambiguity.add("start_time")
        ambiguity.add("end_time")
    elif len(times) == 2:
        between = parsing[times[0].end():times[1].start()]
        if not re.fullmatch(r"\s*(?:[-–—]|(?:,\s*)?(?:до|по|окончание(?:\s*:)?|конец(?:\s*:)?))\s*", between):
            ambiguity.add("start_time")
            ambiguity.add("end_time")
        else:
            values.update(start_time=valid_times[0], end_time=valid_times[1], duration_minutes=None, duration_proposed=False)
            ambiguity.difference_update(("start_time", "end_time", "duration"))
            supplied.update(("start_time", "end_time"))
    elif len(times) == 1:
        prefix = parsing[max(0, times[0].start() - 25):times[0].start()]
        end_only = bool(re.search(r"(?:\bдо|окончание\s*:|конец\s*:)\s*$", prefix))
        field = "end_time" if end_only else "start_time"
        values[field] = valid_times[0]
        ambiguity.discard(field)
        supplied.add(field)
        if end_only:
            values["duration_minutes"] = None
            values["duration_proposed"] = False
            ambiguity.discard("duration")
    if _VAGUE.search(parsing):
        ambiguity.add("start_time")
    for match in times:
        if re.search(r"\b(?:не(?:\s+в)?|после|около|примерно(?:\s+в)?|к|не\s+позже|не\s+раньше)\s*$", parsing[max(0, match.start() - 25):match.start()]):
            ambiguity.add("start_time")
    for match in re.finditer(r"\bв\s+\d{1,2}(?![\d:])(?=\s|[.!?,]|$)", parsing):
        if not any(day.start() <= match.end() - 1 < day.end() for day in date_matches + word_dates):
            ambiguity.add("start_time")

    duration_matches = list(_DURATION.finditer(parsing))
    durations = []
    invalid_duration = False
    for match in duration_matches:
        prefix = parsing[max(0, match.start() - 25):match.start()]
        if re.search(r"\bчерез\s*$", prefix):
            ambiguity.add("start_time")
            invalid_duration = True
            continue
        if re.search(r"\b(?:не(?:\s+на)?|около|примерно|до|от|минимум|максимум|больше|меньше)\s*$", prefix):
            ambiguity.add("duration")
            invalid_duration = True
            continue
        value = float(match[1].replace(",", "."))
        minutes = value * 60 if match[2].startswith("ч") else value
        if not minutes.is_integer() or not 1 <= minutes <= 480:
            ambiguity.add("duration")
            invalid_duration = True
        else:
            durations.append(int(minutes))
    if not duration_matches:
        for expression, minutes in ((r"\b(?:на\s+)?полчаса\b", 30), (r"\b(?:на\s+)?полтора\s+часа\b", 90), (r"\bна\s+час\b|^\s*час\s*[.!]?\s*$", 60)):
            if re.search(expression, parsing):
                durations.append(minutes)
    if len(durations) > 1:
        # Explicit compound '1 час 30 минут' is one duration; alternatives are not.
        if len(duration_matches) == 2 and not alternatives and duration_matches[0][2].startswith("ч") and duration_matches[1][2].startswith("мин") and not parsing[duration_matches[0].end():duration_matches[1].start()].strip(" ,и"):
            durations = [sum(durations)]
        else:
            ambiguity.add("duration")
    if len(durations) == 1 and not invalid_duration:
        if durations[0] > 480:
            ambiguity.add("duration")
        else:
            values["duration_minutes"] = durations[0]
            values["duration_proposed"] = False
            ambiguity.discard("duration")
            supplied.add("duration")
            if "end_time" not in supplied:
                values["end_time"] = None
                ambiguity.discard("end_time")

    # Names in quotation marks are explicit; broad prose is not guessed as a title.
    quoted = [match[1] for match in quote_matches]
    if not title_matches and len(quoted) == 1:
        values["title"] = quoted[0].strip()
        ambiguity.discard("title")
        supplied.add("title")
    elif not title_matches and len(quoted) > 1:
        ambiguity.add("title")
    if not supplied and draft and set(draft.missing_fields) == {"title"} and not ambiguity and len(text.strip()) <= 200:
        values["title"] = text.strip()
        supplied.add("title")
    elif not supplied and owner_mode and draft is None and not ambiguity and not _SCHEDULE.search(parsing) and len(text.strip()) <= 200:
        # In the owner's explicit creation flow, a standalone non-scheduling
        # phrase is the supplied name; it supplies no date/time or authorization.
        values["title"] = text.strip()
        supplied.add("title")
    if alternatives:
        # A remaining unparsed alternative ('в 15:00 или вечером') is not consent
        # to choose the one part that happened to have a machine-readable time.
        ambiguity.add("start_time")
    current = replace(current, **values, ambiguous_fields=tuple(sorted(ambiguity)))
    if (draft and not supplied and not ambiguity and not draft.missing_fields
            and current.availability_only == draft.availability_only):
        return IntentResult(True, current, _question("Встреча пока не подтверждена. Что поменять в предложении?"))
    start, end, error = _interval(current, sent_at)
    if error:
        current = replace(current, ambiguous_fields=tuple(sorted(set(current.ambiguous_fields) | {error})))
    interval_complete = start is not None and end is not None
    complete = interval_complete and bool(current.title) and not current.ambiguous_fields
    return IntentResult(True, current, None if complete else _ask_for(current), complete,
                        start.isoformat() if start else None, end.isoformat() if end else None,
                        bool(current.ambiguous_fields), interval_complete)


def propose_business_interval(result, *, sent_at):
    """An owner-review draft only; never a contact-agreed end or authorization.

    Applies only after exact date/start and no ambiguity. Explicit end/duration
    is preserved. No personal owner input flow uses this helper implicitly.
    """
    draft = result.draft
    if (not result.recognized or draft is None or result.ambiguous
            or draft.ambiguous_fields or not draft.date or not draft.start_time):
        return result
    if draft.end_time is not None or draft.duration_minutes is not None:
        return result
    proposed = replace(draft, title=draft.title or 'Встреча', duration_minutes=30, duration_proposed=True)
    start, end, error = _interval(proposed, sent_at)
    if error:
        invalid = replace(draft, ambiguous_fields=tuple(sorted(set(draft.ambiguous_fields) | {error})))
        return IntentResult(True, invalid, _ask_for(invalid), ambiguous=True)
    if start is None or end is None:
        return result
    return IntentResult(True, proposed, None, True, start.isoformat(), end.isoformat(), False, True)


def render_availability(verdict, start=None, end=None, *, zone=DEFAULT_ZONE,
                        availability_only=False, duration_proposed=False):
    """Render only a verdict and the contact's requested interval, never agenda data."""
    unknown = "Сейчас не удаётся проверить календарь"
    if verdict not in ("busy", "potentially_free", "needs_clarification"):
        return unknown
    if verdict == "needs_clarification":
        return _question("На какой день проверить?")
    first = start if isinstance(start, datetime) else _parse_timestamp(start)
    last = end if isinstance(end, datetime) else _parse_timestamp(end)
    if not _aware(first) or not _aware(last) or not timedelta(0) < last - first <= timedelta(hours=8):
        return unknown
    try:
        display_zone = ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return unknown
    first, last = first.astimezone(display_zone), last.astimezone(display_zone)
    interval = f"{first:%d.%m.%Y}, {first:%H:%M}–{last:%H:%M}"
    if first.date() != last.date():
        interval = f"{first:%d.%m.%Y %H:%M}–{last:%d.%m.%Y %H:%M}"
    label = "по Москве" if zone == DEFAULT_ZONE else f"({zone})"
    if verdict == "busy":
        answer = f"В это время занято — {interval} {label}"
        return answer if availability_only else answer + ". Давай подберём другое время"
    return f"В календаре это время свободно — {interval} {label}"
