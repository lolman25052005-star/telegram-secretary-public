"""Bounded edit/delete HTML notices with injected, independent delivery attempts.

No Telegram/config/storage imports or I/O at import time. All caller-supplied
text is plain text: split it before escaping, never cut rendered HTML/entities.
"""
import asyncio
from dataclasses import dataclass
from html import escape
import math


TELEGRAM_LIMIT = 4096
MAX_PARTS = 32
MAX_CONTENT_UNITS = 65536
SIGNATURE = "— AI помощник Виктора"
MISSING_TEXT = "[текст отсутствует]"
TITLES = {"edit": "СООБЩЕНИЕ ИЗМЕНЕНО", "delete": "СООБЩЕНИЕ УДАЛЕНО"}


class NotificationAuthorizationLost(Exception):
    """Fixed, content-free outcome; never treat it as an independent send error."""


class NotificationRejected(ValueError):
    pass


def require(condition, code):
    if not condition:
        raise NotificationRejected(code)


def utf16_units(text):
    """Conservative parsed-text budget; also rejects invalid Unicode surrogates."""
    require(isinstance(text, str), "invalid_notification_text")
    try:
        return len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise NotificationRejected("invalid_notification_unicode") from None


@dataclass(frozen=True)
class NotificationIdentity:
    sender_id: int
    sender_name: str
    username: str | None
    chat_id: int
    message_id: int

    def __post_init__(self):
        require(all(type(value) is int and 0 < value < 2**63
                    for value in (self.sender_id, self.message_id)), "invalid_notification_identity")
        require(type(self.chat_id) is int and 0 < abs(self.chat_id) < 2**63,
                "invalid_notification_identity")
        require(isinstance(self.sender_name, str) and len(self.sender_name) <= 1024
                and (self.username is None or isinstance(self.username, str)
                     and len(self.username) <= 1024), "invalid_notification_identity")


def _metadata(identity):
    username = "@" + identity.username if identity.username else "отсутствует"
    fields = (("Отправитель", identity.sender_name or "[имя отсутствует]", False),
              ("Username", username, False), ("Telegram ID", str(identity.sender_id), True),
              ("Чат", str(identity.chat_id), True), ("Сообщение", str(identity.message_id), True))
    plain = "\n".join(f"{label}: {value}" for label, value, _ in fields)
    require(utf16_units(plain) <= 1536, "notification_metadata_limit")
    markup = "\n".join(f"<b>{label}:</b> "
                       + (f"<code>{escape(value)}</code>" if code else escape(value))
                       for label, value, code in fields)
    return plain, markup


def _content(value):
    require(value is None or isinstance(value, str), "invalid_notification_text")
    value = MISSING_TEXT if value is None or value == "" else value
    require(len(value) <= 32768, "notification_content_limit")
    return value


def _split_plain(text, budget):
    """Keep every code point/whitespace; prefer a newline or space boundary."""
    require(type(budget) is int and budget >= 2, "notification_metadata_limit")
    start = 0
    while start < len(text):
        end, units, word_end = start, 0, None
        while end < len(text):
            width = 2 if ord(text[end]) > 0xFFFF else 1
            if units + width > budget:
                break
            units += width
            end += 1
            if text[end - 1] in " \n\t":
                word_end = end
        if end < len(text) and word_end is not None and word_end > start + (end - start) // 2:
            end = word_end
        yield text[start:end]
        start = end


def change_parts(kind, identity, *, before=None, after=None, text=None, transcript=None,
                 media_missing=False):
    """Return complete, numbered HTML messages; no arbitrary HTML input accepted."""
    require(kind in TITLES and isinstance(identity, NotificationIdentity), "invalid_notification_kind")
    require(type(media_missing) is bool, "invalid_notification_media_state")
    if kind == "edit":
        sections = [("Было", _content(before)), ("Стало", _content(after))]
    else:
        sections = [("Удалённое сообщение", _content(text))]
    if transcript is not None and transcript != "":
        sections.append(("Расшифровка голосового", _content(transcript)))
    require(sum(utf16_units(body) for _, body in sections) <= MAX_CONTENT_UNITS,
            "notification_content_limit")
    metadata_plain, metadata_html = _metadata(identity)
    title = TITLES[kind]
    footer = ("\n\nВложение пока недоступно в архиве" if media_missing else "") + "\n\n" + SIGNATURE

    def render(number, count, blocks):
        heading = f"{title}\nЧасть {number}/{count}\n\n"
        plain = heading + metadata_plain + "\n\n" + "\n\n".join(
            f"{label}:\n{body}" for label, body in blocks) + footer
        require(utf16_units(plain) <= TELEGRAM_LIMIT, "notification_part_limit")
        markup = f"<b>{title}</b>\nЧасть {number}/{count}\n\n" + metadata_html + "\n\n"
        markup += "\n\n".join(f"<b>{label}:</b>\n{escape(body)}" for label, body in blocks)
        return markup + escape(footer)

    # Preserve one compact notice for the ordinary short before/after case.
    combined = (f"{title}\nЧасть 1/1\n\n" + metadata_plain + "\n\n"
                + "\n\n".join(f"{label}:\n{body}" for label, body in sections) + footer)
    if utf16_units(combined) <= TELEGRAM_LIMIT:
        return (render(1, 1, sections),)
    blocks = []
    for label, body in sections:
        overhead = (f"{title}\nЧасть {MAX_PARTS}/{MAX_PARTS}\n\n" + metadata_plain
                    + f"\n\n{label}:\n" + footer)
        budget = TELEGRAM_LIMIT - utf16_units(overhead)
        for chunk in _split_plain(body, budget):
            blocks.append((label, chunk))
            require(len(blocks) <= MAX_PARTS, "notification_part_count_limit")
    return tuple(render(index, len(blocks), [block]) for index, block in enumerate(blocks, 1))


@dataclass(frozen=True)
class DeliveryResult:
    preparation_ok: bool
    text_total: int
    text_confirmed: int
    text_unknown: int
    media_status: str  # not_requested / confirmed / unavailable / unknown
    authorization_lost: bool = False

    @property
    def complete(self):
        return (not self.authorization_lost and self.preparation_ok
                and self.text_confirmed == self.text_total and self.text_unknown == 0
                and self.media_status in {"not_requested", "confirmed"})


async def deliver_change_notification(*, build_parts, send_html, send_media=None,
                                      timeout_seconds=15, spacing_seconds=1.05,
                                      sleep=asyncio.sleep, guard=None):
    """Try each part once, then media independently; never log or retry errors.

    send_media returns exactly True after a confirmed send, False when no saved
    file exists; a silent None is not evidence that media was delivered.
    Ordinary callback exceptions/timeouts are uncertain delivery, not proof that
    Telegram received nothing. Shutdown cancellation propagates without new sends.
    Pacing is for this sequence only; callers share their chat-level rate limiter.
    """
    require(type(timeout_seconds) in (int, float) and math.isfinite(timeout_seconds)
            and 0 < timeout_seconds <= 30, "invalid_notification_timeout")
    require(type(spacing_seconds) in (int, float) and math.isfinite(spacing_seconds)
            and 1 <= spacing_seconds <= 5, "invalid_notification_spacing")
    def authorized():
        try:
            return guard is None or guard() is True
        except Exception:
            return False

    if not authorized():
        return DeliveryResult(False, 0, 0, 0, "not_requested", True)
    try:
        parts = build_parts()
        require(isinstance(parts, tuple) and 1 <= len(parts) <= MAX_PARTS
                and all(isinstance(part, str) and part for part in parts), "invalid_notification_parts")
        prepared = True
    except Exception:
        # Includes formatting failures: they must not suppress the media attempt.
        parts, prepared = (), False
    confirmed = unknown = attempted = 0

    def aborted():
        return DeliveryResult(prepared, len(parts), confirmed, unknown, "not_requested", True)

    for part in parts:
        if not authorized():
            return aborted()
        if attempted:
            await sleep(spacing_seconds)
        if not authorized():
            return aborted()
        attempted += 1
        try:
            async with asyncio.timeout(timeout_seconds):
                await send_html(part)
            confirmed += 1
        except NotificationAuthorizationLost:
            return aborted()
        except Exception:
            unknown += 1
        if not authorized():
            return aborted()
    media_status = "not_requested"
    if send_media is not None:
        if not authorized():
            return aborted()
        if attempted:
            await sleep(spacing_seconds)
        if not authorized():
            return aborted()
        try:
            async with asyncio.timeout(timeout_seconds):
                sent = await send_media()
            media_status = "confirmed" if sent is True else "unavailable" if sent is False else "unknown"
        except NotificationAuthorizationLost:
            return DeliveryResult(prepared, len(parts), confirmed, unknown, "unknown", True)
        except Exception:
            media_status = "unknown"
    return DeliveryResult(prepared, len(parts), confirmed, unknown, media_status,
                          not authorized())
