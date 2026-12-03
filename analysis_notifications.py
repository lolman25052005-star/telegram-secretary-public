"""Lossless HTML parts for important notices and summaries; no I/O or AI calls."""
from html import escape

from change_notifications import SIGNATURE, TELEGRAM_LIMIT, _split_plain, utf16_units
from owner_message_templates import TITLES


IMPORTANT_TITLE = "ВАЖНОЕ СООБЩЕНИЕ"
SUMMARY_TITLE = "СВОДКА AI ПОМОЩНИКА ВИКТОРА"


def _record_parts(metadata, fields, budget):
    """Each record fragment carries its identity; only plain field text is split."""
    plain, markup = metadata
    fields = tuple(fields)
    # Validate every field before any part can be delivered, including surrogates.
    for label, body in fields:
        utf16_units(label)
        utf16_units(body)
    prefix_size = utf16_units(plain + "\n\n")
    full_plain = plain + "\n\n" + "\n\n".join(f"{label}:\n{body}" for label, body in fields)
    if utf16_units(full_plain) <= budget:
        yield (full_plain, markup + "\n\n" + "\n\n".join(
            f"<b>{escape(label)}:</b>\n{escape(body)}" for label, body in fields))
        return
    for label, body in fields:
        available = budget - prefix_size - utf16_units(label + ":\n")
        # Metadata comes from Telegram, but reject malformed oversized saved data.
        if available < 2:
            raise ValueError("analysis_notification_metadata_limit")
        chunks = _split_plain(body, available) if body else ("",)
        for chunk in chunks:
            yield (plain + f"\n\n{label}:\n" + chunk,
                   markup + f"\n\n<b>{escape(label)}:</b>\n" + escape(chunk))


def _pages(title, records, *, count=None, compact_metadata=False):
    heading_plain = title + "\n\n"
    heading_html = f"<b>{escape(title)}</b>\n\n"
    if count is not None:
        heading_plain += f"Новых сообщений: {count}\n\n"
        heading_html += f"<b>Новых сообщений:</b> {count}\n\n"
    footer = "\n\n" + SIGNATURE
    budget = TELEGRAM_LIMIT - utf16_units(heading_plain + footer)
    pages, current, used, previous_metadata = [], [], 0, None
    for metadata, fields in records:
        for plain, markup in _record_parts(metadata, fields, budget):
            full_plain, full_markup = plain, markup
            if compact_metadata and current and metadata == previous_metadata:
                plain = plain[len(metadata[0]) + 2:]
                markup = markup[len(metadata[1]) + 2:]
            size = utf16_units(plain)
            if current and used + 2 + size > budget:
                pages.append(heading_html + "\n\n".join(current) + escape(footer))
                current, used = [], 0
                plain, markup = full_plain, full_markup
                size = utf16_units(plain)
            used += size + (2 if current else 0)
            current.append(markup)
            previous_metadata = metadata
    if current:
        pages.append(heading_html + "\n\n".join(current) + escape(footer))
    return tuple(pages)


def important_parts(sender, analysis, *, source_message_id=None, owner_controls=False):
    username = "@" + sender.username if sender.username else "отсутствует"
    plain = (f"Отправитель: {sender.full_name}\nUsername: {username}\n"
             f"Telegram ID: {sender.id}\n\nВажность: {analysis.importance}/10")
    markup = (f"<b>Отправитель:</b> {escape(sender.full_name)}\n"
              f"<b>Username:</b> {escape(username)}\n"
              f"<b>Telegram ID:</b> <code>{escape(str(sender.id))}</code>\n\n"
              f"<b>Важность:</b> {escape(str(analysis.importance))}/10")
    title=IMPORTANT_TITLE
    if owner_controls:
        semantic=getattr(analysis,'semantic_decision',None)
        action=semantic.get('action') if isinstance(semantic,dict) else getattr(semantic,'action',None)
        kind='help' if (action in {'help_request','academic_task'}
            or (analysis.action or '').startswith('Просьба помочь')) else 'decision' if analysis.requires_owner_decision else 'important'
        title=TITLES[kind]
        lead=('Новая просьба о помощи. Проверьте, что требуется.' if kind=='help' else
              'Нужно ваше решение. Ответьте собеседнику или проверьте черновик.' if kind=='decision' else
              'Получено важное сообщение. Ознакомьтесь с подробностями.')
        plain=lead+f'\n\nОтправитель: {sender.full_name}\nUsername: {username}'
        markup='<b>'+escape(lead)+'</b>'+f'\n\n<b>Отправитель:</b> {escape(sender.full_name)}\n<b>Username:</b> {escape(username)}'
        if type(sender.id) is int and 0<sender.id<2**63:
            plain+='\nОткрыть диалог'
            markup+=f'\n<a href="tg://user?id={sender.id}">Открыть диалог</a>'
    fields = [("Суть", analysis.summary)]
    if analysis.action_required:
        fields.append(("Требуется действие", analysis.action or ""))
    if analysis.event_detected:
        fields.append(("Событие", ""))
        for label, value in (("Дата", analysis.event_date), ("Время", analysis.event_time),
                             ("Место", analysis.location)):
            if value:
                fields.append((label, value))
    return _pages(title, [((plain, markup), fields)])


def summary_parts(rows, topics=()):
    if not rows:
        return (f"<b>{SUMMARY_TITLE}</b>\n\nНовых сообщений нет.\n\n{SIGNATURE}",)

    lookup = {row['id']: row for row in rows}
    if len(lookup) != len(rows):
        raise ValueError('invalid_summary_source')

    def identity(row):
        return row['business_connection_id'], row['chat_id'], row['sender_id']

    # The synthesis validator owns exact coverage of its bounded subset. This
    # last display check also makes malformed direct callers fall back without
    # erasing records, mixing senders, or reintroducing deleted source text to AI.
    grouped = {}
    try:
        for topic in topics:
            ids = topic.source_ids
            if (not ids or any(type(number) is not int or number not in lookup
                               or number in grouped or lookup[number]['deleted'] for number in ids)
                    or len(set(ids)) != len(ids)
                    or len({identity(lookup[number]) for number in ids}) != 1):
                raise ValueError('invalid_summary_topic')
            for value in (topic.subject, topic.summary):
                if not isinstance(value, str) or not value.strip():
                    raise ValueError('invalid_summary_topic')
                utf16_units(value)
            grouped.update((number, topic) for number in ids)
    except (AttributeError, TypeError, ValueError, UnicodeError):
        grouped = {}

    senders = {}
    positions = {row['id']: index + 1 for index, row in enumerate(rows)}
    for row in rows:
        senders.setdefault(identity(row), []).append(row)

    def saved_fields(source_rows):
        actions = list(dict.fromkeys(item['action'] or '' for item in source_rows if item['action_required']))
        if actions:
            yield ('Действие', '\n\n'.join(actions))
        # Keep event fields associated with their own source. Flattening separate
        # dates and times can silently imply a new, incorrect date/time pairing.
        event_rows = [item for item in source_rows if item['event_detected'] and
                      any(item[key] for key in ('event_date', 'event_time', 'location'))]
        for item in event_rows:
            if len(source_rows) > 1:
                yield ('Событие из сообщения', str(positions[item['id']]))
            for label, key in (('Дата', 'event_date'), ('Время', 'event_time'), ('Место', 'location')):
                if item[key]:
                    yield (label, item[key])

    def records():
        for dialogue_number, sender_rows in enumerate(senders.values(), 1):
            # The first seen sender/dialogue determines block order; topics and
            # unsynthesized records keep their first source order inside it.
            row = sender_rows[0]
            username = "@" + row["username"] if row["username"] else "без username"
            deleted = ' [УДАЛЕНО]' if all(item['deleted'] for item in sender_rows) else ''
            importance = max(item['importance'] for item in sender_rows)
            plain = (f"• {row['sender_name']}{deleted}\n{username} | {row['sender_id']}\n"
                     f"Важность: {importance}/10\nСообщений от собеседника: {len(sender_rows)}")
            markup = (f"• <b>{escape(row['sender_name'])}</b>{deleted}\n{escape(username)} | "
                      f"<code>{escape(str(row['sender_id']))}</code>\n"
                      f"Важность: {escape(str(importance))}/10\n"
                      f"Сообщений от собеседника: {len(sender_rows)}")
            if sum(key[2] == row['sender_id'] for key in senders) > 1:
                # Separate verified connections/chats of the same human remain
                # distinct even when name, importance and row counts coincide.
                plain += f'\nРаздел диалога: {dialogue_number}'
                markup += f'\nРаздел диалога: {dialogue_number}'
            emitted, topic_number = set(), 0
            for row in sender_rows:
                topic = grouped.get(row['id'])
                if topic is not None:
                    if row['id'] in emitted:
                        continue
                    emitted.update(topic.source_ids)
                    source_rows = sorted((lookup[number] for number in topic.source_ids),
                                         key=lambda item: positions[item['id']])
                    topic_number += 1
                    fields = [(f'Тема {topic_number}', topic.subject), ('Суть', topic.summary)]
                else:
                    source_rows = [row]
                    label = f"Отдельное сообщение {positions[row['id']]}"
                    if row['deleted']:
                        label += ' [УДАЛЕНО]'
                    fields = [(label, 'Без объединения по теме.'), ('Суть', row['summary'] or '')]
                    # A failed model call must not hide details/questions that
                    # were absent from the earlier per-message brief analysis.
                    text = row['current_text'] or ''
                    if text and text != (row['summary'] or ''):
                        fields.append(('Исходный текст', text))
                stamps = [f"Сообщение {positions[item['id']]}: {item['received_at']}"
                          for item in source_rows if 'received_at' in item.keys() and item['received_at']]
                if stamps:
                    fields.append(('Время записи в архив', '\n'.join(stamps)))
                fields.extend(saved_fields(source_rows))
                yield ((plain, markup), fields)

    return _pages(SUMMARY_TITLE, records(), count=len(rows), compact_metadata=True)
