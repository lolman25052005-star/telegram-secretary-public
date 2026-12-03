"""Complete, private HTML reports. Pure rendering: no files, network or AI calls.

Only caller-verified archive rows enter this module. The report is a bounded
attachment, not a web page hosted publicly; sender text is never executable.
"""
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape


MAX_REPORT_BYTES = 8 * 1024 * 1024
MAX_REPORT_ROWS = 10000


class ReportRejected(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class SummaryReport:
    filename: str
    content: bytes
    row_ids: tuple[int, ...]
    created_at: str


def _text(value):
    value = '' if value is None else str(value)
    if '\x00' in value:
        raise ReportRejected('invalid_report_text')
    value.encode('utf-8', errors='strict')
    return escape(value)


def _value(row, key, default=None):
    return row[key] if key in row.keys() else default


def _identity(row):
    return row['business_connection_id'], row['chat_id'], row['sender_id']


def _valid_topics(rows, topics):
    """Optional synthesis never replaces, drops or attributes the original text."""
    lookup = {row['id']: row for row in rows}
    seen, grouped = set(), {}
    try:
        for topic in topics:
            ids = topic.source_ids
            if (not ids or len(set(ids)) != len(ids)
                    or any(type(n) is not int or n not in lookup or n in seen or lookup[n]['deleted'] for n in ids)
                    or len({_identity(lookup[n]) for n in ids}) != 1
                    or not isinstance(topic.subject, str) or not topic.subject.strip()
                    or not isinstance(topic.summary, str) or not topic.summary.strip()):
                raise ValueError
            _text(topic.subject)
            _text(topic.summary)
            grouped.setdefault(_identity(lookup[ids[0]]), []).append(topic)
            seen.update(ids)
        return grouped
    except (AttributeError, TypeError, ValueError, UnicodeError):
        return {}


def build_summary_report(rows, *, owner_id, topics=(), since=None, now=None):
    """All selected text is preserved or rendering fails, never silent truncation.

    `since` is the preceding successful *delivery* boundary, only for display.
    Selection is pending-row based, so older undelivered messages remain included.
    """
    if (type(owner_id) is not int or not 0 < owner_id < 2**63
            or not rows or len(rows) > MAX_REPORT_ROWS):
        raise ReportRejected('report_limit_or_identity')
    now = now or datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ReportRejected('invalid_report_time')
    now = now.astimezone(timezone.utc)
    created_at = now.isoformat(timespec='seconds')
    ids, groups = set(), OrderedDict()
    for row in rows:
        number = row['id']
        if type(number) is not int or number <= 0 or number in ids:
            raise ReportRejected('invalid_report_source')
        if (not isinstance(row['business_connection_id'], str) or not row['business_connection_id']
                or type(row['chat_id']) is not int or row['chat_id'] <= 0
                or type(row['message_id']) is not int or row['message_id'] <= 0):
            raise ReportRejected('invalid_report_source')
        ids.add(number)
        groups.setdefault(_identity(row), []).append(row)
    topics_by_person = _valid_topics(rows, topics)
    parts, size = [], 0

    def add(value):
        nonlocal size
        data = value.encode('utf-8')
        size += len(data)
        if size > MAX_REPORT_BYTES:
            raise ReportRejected('report_too_large')
        parts.append(data)

    add('''<!doctype html><html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer"><title>Отчёт Telegram Secretary</title>
<style>
:root{color-scheme:light;--ink:#183447;--muted:#5b7182;--line:#dce8ee;--blue:#236486;--paper:#fff}
*{box-sizing:border-box}body{margin:0;background:#edf4f7;color:var(--ink);font:16px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:1000px;margin:40px auto;background:var(--paper);padding:48px;border:1px solid var(--line);border-radius:22px}
.eyebrow{font-size:12px;letter-spacing:.16em;color:var(--blue);text-transform:uppercase}h1{font-size:32px;line-height:1.2;margin:10px 0 18px}h2{font-size:23px;margin:0}h3{font-size:16px;margin:0 0 8px}
.meta,.note,footer{color:var(--muted);font-size:13px}.stats{display:flex;gap:12px;flex-wrap:wrap;margin:24px 0}.stat{background:#eff7fa;padding:12px 20px;border-radius:12px}.stat strong{font-size:23px;margin-right:8px}
nav{padding:18px 22px;background:#f4f8fa;border-radius:12px}nav a{color:var(--blue);text-decoration:none}nav ol{margin:8px 0;padding-left:22px}
.person{border-top:1px solid var(--line);padding-top:28px;margin-top:32px}.identity{margin:6px 0 20px;color:var(--muted);overflow-wrap:anywhere}
.topic{border-left:3px solid #82afa2;background:#f2f8f5;padding:14px 18px;margin:14px 0}.message{border:1px solid var(--line);border-radius:12px;padding:18px;margin:14px 0;break-inside:avoid}
.message-header{display:flex;flex-wrap:wrap;justify-content:space-between;gap:8px;color:var(--muted);font-size:12px;margin-bottom:12px}.badge{border-radius:6px;padding:2px 7px;background:#eaf3f8;color:#24556d}
.text{white-space:pre-wrap;overflow-wrap:anywhere}.original{border-top:1px dashed var(--line);margin-top:14px;padding-top:10px}.caption{font-size:12px;color:var(--muted);margin-bottom:5px}.warning{color:#805a27}footer{border-top:1px solid var(--line);padding-top:18px;margin-top:32px}
@media(max-width:650px){main{margin:0;padding:22px 16px;border:0;border-radius:0}h1{font-size:26px}.message{padding:14px}}
@media print{body{background:white}main{max-width:none;margin:0;padding:0;border:0}nav{display:none}.person{break-before:auto}h2,h3{break-after:avoid}}
</style></head><body><main><header><div class="eyebrow">Telegram Secretary · Личный отчёт</div>
<h1>Переписка за отчётный период</h1>''')
    boundary = _text(since) if since else 'Первый отчёт: все ранее не включённые сообщения'
    add(f'<div class="meta">Предыдущий успешный отчёт: {boundary}<br>Сформировано: {_text(created_at)} (UTC)</div>')
    add('<p class="note">Здесь сохранён весь доступный текст выбранных сообщений. Старые недоставленные сообщения тоже включены; время у каждого сообщения — время записи в архив. Это архив полученных ботом сообщений, а не полная история Telegram до его подключения.</p>')
    add(f'<div class="stats"><div class="stat"><strong>{len(rows)}</strong>сообщений</div><div class="stat"><strong>{len(groups)}</strong>разделов переписки</div></div></header><nav><b>В этом отчёте</b><ol>')
    for index, items in enumerate(groups.values(), 1):
        label = items[-1]['sender_name'] or 'Неизвестный отправитель'
        add(f'<li><a href="#person-{index}">{_text(label)}</a> · {len(items)} сообщений</li>')
    add('</ol></nav>')
    sources = {'voice': 'Голосовое · расшифровка', 'video_note': 'Видеокружок · расшифровка',
               'video': 'Видео · расшифровка аудиодорожки',
               'audio': 'Аудиофайл', 'photo': 'Фотография', 'document': 'Документ'}
    for index, (identity, items) in enumerate(groups.items(), 1):
        latest = items[-1]
        username = '@' + latest['username'] if latest['username'] else 'без username'
        role = 'Владелец' if latest['sender_id'] == owner_id else 'Собеседник'
        add(f'<section class="person" id="person-{index}"><h2>{_text(latest["sender_name"] or "Неизвестный отправитель")}</h2>')
        add(f'<div class="identity">{role} · {_text(username)} · Telegram ID {_text(latest["sender_id"])}<br>Диалог {_text(latest["chat_id"])} · {len(items)} сообщений</div>')
        for topic in topics_by_person.get(identity, ()):
            add(f'<aside class="topic"><h3>{_text(topic.subject)}</h3><div class="text">{_text(topic.summary)}</div><div class="note">AI-сводка; первоисточники приведены ниже полностью.</div></aside>')
        for row in items:
            kind = row['media_type']
            add(f'<article class="message"><div class="message-header"><span>Сообщение {_text(row["message_id"])} · {_text(row["received_at"])}</span><span class="badge">{sources.get(kind, "Текст")}</span></div>')
            if row['deleted']:
                add('<p class="note warning">Сообщение удалено в Telegram; ниже сохранён архивный текст.</p>')
            current, original = row['current_text'] or '', _value(row, 'original_text')
            transcript = _value(row, 'transcript') or ''
            image_text = _value(row, 'image_text') or ''
            if not isinstance(image_text, str) or len(image_text) > 3500:
                raise ReportRejected('invalid_image_archive')
            if current:
                add(f'<div class="text">{_text(current)}</div>')
            if transcript:
                add(f'<div class="caption">{sources.get(kind, "Сохранённая расшифровка")}</div><div class="text">{_text(transcript)}</div>')
            elif kind in ('voice', 'video_note', 'video'):
                add('<p class="note warning">Расшифровка пока отсутствует. Содержимое записи не восстановлено и не заменено догадкой.</p>')
            elif not current:
                add('<p class="note">У сообщения нет сохранённого текстового содержимого.</p>')
            if image_text and not row['deleted']:
                add(f'<div class="caption">Фотография — автоматическое описание и распознанный текст</div><div class="text">{_text(image_text)}</div>')
            elif kind == 'photo':
                add('<p class="note">Актуальное описание фотографии не сохранено.</p>')
            if original is not None and original != current:
                add(f'<div class="original"><div class="caption">Первоначальный текст до редактирования</div><div class="text">{_text(original)}</div></div>')
            summary = row['summary'] or ''
            if summary and summary not in (current, transcript) and identity not in topics_by_person:
                add(f'<p class="caption">Сохранённый анализ сообщения</p><div class="text">{_text(summary)}</div>')
            if row['action_required'] and row['action']:
                add(f'<p class="caption">Сохранённый анализ · требуется действие</p><div class="text">{_text(row["action"])}</div>')
            if row['event_detected']:
                event = ' · '.join(str(row[key]) for key in ('event_date', 'event_time', 'location') if row[key])
                if event:
                    add(f'<p class="caption">Сохранённый анализ · возможное событие</p><div class="text">{_text(event)}</div>')
            add('</article>')
        add('</section>')
    add('<footer>Конфиденциально · отчёт предназначен владельцу. Файл открывается без сети и не загружает внешние ресурсы. Для печати или сохранения в PDF используйте печать браузера.</footer></main></body></html>')
    return SummaryReport('secretary-report-' + now.strftime('%Y%m%d-%H%M%S') + '.html',
                         b''.join(parts), tuple(row['id'] for row in rows), created_at)
