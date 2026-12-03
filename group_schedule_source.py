"""Validated, offline schedule for one explicitly dated semester snapshot.

The module uses only the Python standard library and never fetches a source URL.
The input is a JSON-compatible object with this schema (all dates are explicit;
the module does not infer recurring weeks, a semester, or missing lesson dates)::

    {
        "semester": {"start": "YYYY-MM-DD", "end": "YYYY-MM-DD"},
        "source": {
            "label": "Public source or manually verified export",
            "url": "https://public-university.example.org/schedule",  # optional
            "updated_at": "YYYY-MM-DDTHH:MM:SS+03:00"
        },
        "lessons": [{
            "id": "unique-source-row-id",
            "date": "YYYY-MM-DD", "start": "09:00", "end": "10:30",
            "title": "Subject", "group": "Group identifier",
            "teacher": "Full teacher name", "type": "Lecture",
            "address": "Full address", "building": "Building identifier",
            "room": "Room identifier", "subgroup": "1", "floor": "2",
            "department": "Department", "attire": "Required attire",
            "delivery_mode": "onsite", "original_details": "Original row text",
            "status": "scheduled", "revision": "Description of a change"
        }]
    }

The legacy key "semester" identifies the loaded coverage period, not verified
academic-semester boundaries. Its inclusive start/end must come from the import.
Required lesson fields: id, date, start, end, title, group. Other lesson fields
are optional. Missing or null descriptive fields render as "не указано".
An omitted/null/empty subgroup means the whole group; a selected subgroup sees
whole-group lessons plus its own. Without a selection all subgroups are shown,
with an explicit warning if subgroup-specific lessons are present that day.
status is scheduled (default), changed, or cancelled. A revision is optional
human-readable change text. Cancelled lessons remain visible. Repeated ids are
rejected: imports should contain the latest known version of each source row.
delivery_mode is onsite, remote, or unspecified (default). Department and teacher
are separate source fields; neither is derived from the other. Remote delivery
is explicit and never causes an address to be invented. original_details is an
optional single-line source row, preserved without inference and shown verbatim.

The source timestamp must include an explicit UTC offset. Source URLs are
optional HTTPS references with no user info, query string, or fragment. Local
hosts, private/non-global IP literals, and reserved/local domain suffixes are
rejected without network access. This checks URL syntax, not DNS ownership or
whether a referenced website is actually reachable or anonymously accessible.

Public API: Schedule.from_dict(data), then
Schedule.day_text(query, group, subgroup=None, now=None). Validation and invalid
queries raise ValueError. Query forms: сегодня/today, завтра/tomorrow,
послезавтра/day after tomorrow, DD.MM, DD.MM.YYYY, and YYYY-MM-DD. DD.MM uses the
current Moscow year. Supplied now must be timezone-aware. All day boundaries,
timestamps, and lesson times use Moscow time. This contemporary semester
assistant uses Moscow's UTC+03:00 civil offset and requires no timezone package.
Responses are plain text; the caller should not enable an HTML parse mode.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import ipaddress
import re
from urllib.parse import urlsplit


MOSCOW = timezone(timedelta(hours=3), "Europe/Moscow")
_WEEKDAYS = (
    "понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"
)
_ABSENT = "не указано"


def _mapping(value: object, field: str) -> Mapping:
    if not isinstance(value, Mapping):
        raise ValueError(f"{field}: ожидается объект.")
    return value


def _text(value: object, field: str, *, required: bool = False) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"{field}: обязательное текстовое поле.")
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field}: ожидается строка.")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{field}: управляющие символы не допускаются.")
    value = value.strip()
    if not value:
        if required:
            raise ValueError(f"{field}: значение не должно быть пустым.")
        return None
    return value


def _date(value: object, field: str) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError(f"{field}: нужна дата YYYY-MM-DD.")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field}: несуществующая дата.") from exc


def _time(value: object, field: str) -> time:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        raise ValueError(f"{field}: нужно время HH:MM.")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field}: недопустимое время.") from exc


def _source_url(value: object) -> str | None:
    url = _text(value, "source.url")
    if url is None:
        return None
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError("source.url: некорректный публичный URL.") from exc
    if (
        parts.scheme != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or "?" in url
        or "#" in url
        or "\\" in url
        or any(char.isspace() for char in url)
        or port not in (None, 443)
    ):
        raise ValueError("source.url: нужен публичный HTTPS URL без учётных данных, параметров и фрагмента.")
    host = host.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValueError("source.url: некорректное имя публичного узла.") from exc
        labels = ascii_host.split(".")
        reserved = {"localhost", "local", "internal", "lan", "home", "test", "invalid", "example", "onion"}
        if (
            len(labels) < 2
            or labels[-1] in reserved
            or ascii_host == "home.arpa"
            or ascii_host.endswith(".home.arpa")
            or not re.fullmatch(r"[a-z][a-z0-9-]*", labels[-1])
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        ):
            raise ValueError("source.url: локальные и непубличные адреса не допускаются.")
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("source.url: локальные и непубличные адреса не допускаются.")
    return url


def _timestamp(value: object) -> datetime:
    raw = _text(value, "source.updated_at", required=True)
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("source.updated_at: нужна дата и время ISO с часовым поясом.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("source.updated_at: часовой пояс обязателен.")
    return parsed.astimezone(MOSCOW)


def _key(text: str) -> str:
    return " ".join(text.casefold().split())


def _query_date(query: str, now: datetime) -> date:
    cleaned = _text(query, "Дата запроса", required=True).casefold()
    offsets = {
        "сегодня": 0, "today": 0,
        "завтра": 1, "tomorrow": 1,
        "послезавтра": 2, "day after tomorrow": 2,
    }
    if cleaned in offsets:
        try:
            return now.date() + timedelta(days=offsets[cleaned])
        except OverflowError as exc:
            raise ValueError("Дата запроса выходит за допустимый диапазон.") from exc
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", cleaned):
        return _date(cleaned, "Дата запроса")
    matched = re.fullmatch(r"([0-9]{2})\.([0-9]{2})(?:\.([0-9]{4}))?", cleaned)
    if matched:
        day, month, year = matched.groups()
        try:
            return date(int(year) if year else now.year, int(month), int(day))
        except ValueError as exc:
            raise ValueError("Дата запроса: несуществующая дата.") from exc
    raise ValueError("Укажите сегодня, завтра, послезавтра или дату DD.MM, DD.MM.YYYY, YYYY-MM-DD.")


@dataclass(frozen=True)
class _Lesson:
    id: str
    date: date
    start: time
    end: time
    title: str
    group: str
    teacher: str | None
    address: str | None
    building: str | None
    room: str | None
    type: str | None
    department: str | None
    floor: str | None
    attire: str | None
    delivery_mode: str
    original_details: str | None
    subgroup: str | None
    status: str
    revision: str | None


@dataclass(frozen=True)
class Schedule:
    """An immutable, validated snapshot of one semester's explicit lessons."""

    semester_start: date
    semester_end: date
    source_label: str
    source_url: str | None
    updated_at: datetime
    lessons: tuple[_Lesson, ...]

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> Schedule:
        data = _mapping(data, "Расписание")
        semester = _mapping(data.get("semester"), "semester")
        first = _date(semester.get("start"), "semester.start")
        last = _date(semester.get("end"), "semester.end")
        if first > last:
            raise ValueError("semester: конец семестра раньше начала.")
        source = _mapping(data.get("source"), "source")
        label = _text(source.get("label"), "source.label", required=True)
        url = _source_url(source.get("url"))
        updated_at = _timestamp(source.get("updated_at"))
        records = data.get("lessons")
        if not isinstance(records, list):
            raise ValueError("lessons: ожидается список занятий.")
        lessons = []
        seen_ids = set()
        for number, raw in enumerate(records):
            field = f"lessons[{number}]"
            raw = _mapping(raw, field)
            row_id = _text(raw.get("id"), f"{field}.id", required=True)
            if row_id in seen_ids:
                raise ValueError(f"{field}.id: повторяющийся идентификатор занятия.")
            seen_ids.add(row_id)
            day = _date(raw.get("date"), f"{field}.date")
            if not first <= day <= last:
                raise ValueError(f"{field}.date: занятие вне указанного семестра.")
            start = _time(raw.get("start"), f"{field}.start")
            end = _time(raw.get("end"), f"{field}.end")
            if start >= end:
                raise ValueError(f"{field}: окончание занятия должно быть позже начала.")
            status = raw.get("status", "scheduled")
            if not isinstance(status, str) or status not in {"scheduled", "changed", "cancelled"}:
                raise ValueError(f"{field}.status: допустимы scheduled, changed, cancelled.")
            delivery_mode = raw.get("delivery_mode", "unspecified")
            if not isinstance(delivery_mode, str) or delivery_mode not in {"onsite", "remote", "unspecified"}:
                raise ValueError(f"{field}.delivery_mode: допустимы onsite, remote, unspecified.")
            lessons.append(_Lesson(
                id=row_id, date=day, start=start, end=end,
                title=_text(raw.get("title"), f"{field}.title", required=True),
                group=_text(raw.get("group"), f"{field}.group", required=True),
                teacher=_text(raw.get("teacher"), f"{field}.teacher"),
                address=_text(raw.get("address"), f"{field}.address"),
                building=_text(raw.get("building"), f"{field}.building"),
                room=_text(raw.get("room"), f"{field}.room"),
                type=_text(raw.get("type"), f"{field}.type"),
                department=_text(raw.get("department"), f"{field}.department"),
                floor=_text(raw.get("floor"), f"{field}.floor"),
                attire=_text(raw.get("attire"), f"{field}.attire"),
                delivery_mode=delivery_mode,
                original_details=_text(raw.get("original_details"), f"{field}.original_details"),
                subgroup=_text(raw.get("subgroup"), f"{field}.subgroup"),
                status=status,
                revision=_text(raw.get("revision"), f"{field}.revision"),
            ))
        lessons.sort(key=lambda lesson: (lesson.date, lesson.start, lesson.end, lesson.id))
        return cls(first, last, label, url, updated_at, tuple(lessons))

    def day_text(
        self,
        query: str,
        group: str,
        subgroup: str | None = None,
        now: datetime | None = None,
    ) -> str:
        """Render the requested Moscow day, retaining cancellations and changes."""
        group = _text(group, "Группа", required=True)
        subgroup = _text(subgroup, "Подгруппа")
        if now is None:
            local_now = datetime.now(MOSCOW)
        else:
            if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("now: требуется дата и время с часовым поясом.")
            local_now = now.astimezone(MOSCOW)
        day = _query_date(query, local_now)
        header = f"{day:%d.%m.%Y}, {_WEEKDAYS[day.weekday()]} — группа {group}"
        if subgroup:
            header += f", подгруппа {subgroup}"
        lines = [header, "Время занятий: московское (МСК, UTC+03:00)."]
        if not self.semester_start <= day <= self.semester_end:
            lines.extend([
                "",
                "Нет данных: дата вне загруженного периода "
                f"({self.semester_start:%d.%m.%Y}–{self.semester_end:%d.%m.%Y}).",
                "Это не означает, что занятий нет.",
            ])
        else:
            group_lessons = [lesson for lesson in self.lessons if _key(lesson.group) == _key(group)]
            if not group_lessons:
                lines.extend(["", f"Нет данных для группы {group} в загруженном расписании."])
            else:
                day_lessons = [lesson for lesson in group_lessons if lesson.date == day]
                if subgroup:
                    day_lessons = [
                        lesson for lesson in day_lessons
                        if lesson.subgroup is None or _key(lesson.subgroup) == _key(subgroup)
                    ]
                if not subgroup and any(lesson.subgroup for lesson in day_lessons):
                    lines.extend(["", "Подгруппа не выбрана: показаны все подгруппы; часть занятий может не относиться к вам."])
                if not day_lessons:
                    suffix = f" для подгруппы {subgroup}" if subgroup else ""
                    lines.extend(["", f"В загруженном расписании занятий не найдено{suffix} на этот день."])
                for lesson in day_lessons:
                    status = ""
                    if lesson.status == "cancelled":
                        status = "ОТМЕНЕНО — "
                    elif lesson.status == "changed" or lesson.revision:
                        status = "ИЗМЕНЕНО — "
                    lines.extend([
                        "",
                        f"{lesson.start:%H:%M}–{lesson.end:%H:%M} — {status}{lesson.title}",
                        f"Тип занятия: {lesson.type or _ABSENT}",
                        f"Подгруппа: {lesson.subgroup or 'вся группа'}",
                        f"Преподаватель: {lesson.teacher or _ABSENT}",
                        f"Кафедра: {lesson.department or _ABSENT}",
                        "Формат: " + {"onsite": "очно", "remote": "дистанционно", "unspecified": _ABSENT}[lesson.delivery_mode],
                        f"Адрес: {lesson.address or _ABSENT}",
                        f"Корпус: {lesson.building or _ABSENT}",
                        f"Этаж: {lesson.floor or _ABSENT}",
                        f"Аудитория: {lesson.room or _ABSENT}",
                        f"Форма одежды: {lesson.attire or _ABSENT}",
                    ])
                    if lesson.revision:
                        lines.append(f"Изменение: {lesson.revision}")
                    if lesson.original_details:
                        lines.append(f"Строка источника: {lesson.original_details}")
        lines.extend([
            "",
            f"Загруженный период: {self.semester_start:%d.%m.%Y}–{self.semester_end:%d.%m.%Y}.",
            f"Источник: {self.source_label}",
        ])
        if self.source_url:
            lines.append(self.source_url)
        lines.append(f"Данные обновлены: {self.updated_at:%d.%m.%Y %H:%M} МСК.")
        return "\n".join(lines)
