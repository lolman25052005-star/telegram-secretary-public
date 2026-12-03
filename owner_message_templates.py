"""Owner-facing HTML only. Never append these decorations to a peer's reply."""
from html import escape


TITLES = {
    'draft': '📝 Черновик', 'help': '📚 Просьба помочь',
    'decision': '📝 Нужно ваше решение', 'important': '🔔 Важное сообщение',
    'summary': '📋 Сводка', 'error': '⚠️ Ошибка', 'sent': '✅ Отправлен',
    'pause': '⏸ Автоответы приостановлены', 'setting': '✅ Настройка сохранена',
}


def quoted(value):
    """Untrusted content is a quoted block, never interpreted as Telegram HTML."""
    return '<blockquote>' + escape(str(value), quote=False) + '</blockquote>'


def owner_notice(kind, summary, *, recipient=None, status=None, detail=None, deadline=None):
    if kind not in TITLES:
        raise ValueError('unknown_owner_template')
    lines = ['<b>' + TITLES[kind] + '</b>', escape(summary, quote=False)]
    if recipient:
        lines += ['<b>Собеседник</b>', quoted(recipient)]
    if deadline:
        lines += ['<b>Срок, указанный в сообщении</b>', quoted(deadline)]
    if status:
        lines.append('<b>Статус:</b> ' + escape(status, quote=False))
    if detail:
        lines.append(quoted(detail))
    return '\n\n'.join(lines)


def split_utf16(text, maximum=2200):
    """Preserve the complete original string and never split a Unicode scalar."""
    if not isinstance(text, str) or maximum < 2:
        raise ValueError('invalid_text')
    text.encode('utf-8')  # Reject lone surrogates, including injected callback text.
    result, chunk, size = [], [], 0
    for character in text:
        width = 2 if ord(character) > 0xffff else 1
        if size + width > maximum:
            result.append(''.join(chunk)); chunk, size = [], 0
        chunk.append(character); size += width
    if chunk or not result:
        result.append(''.join(chunk))
    return result


def draft_card_parts(token, recipient, request, body, *, verification_required=False):
    """Buttons belong only to the last acknowledged part, linked to all text."""
    blocks = split_utf16(body)
    tag = token[:8]
    header = owner_notice('draft', 'Проверьте ответ. Собеседнику он ещё не отправлен.',
        recipient=recipient[:240], status='Ожидает вашего решения')
    if request:
        header += '\n\n<b>Исходный запрос</b>\n' + quoted(request[:900])
    if verification_required:
        header += ('\n\n⚠️ Источник не подтверждён. Отдельная кнопка отправки означает, '
                   'что вы лично проверили показанный текст; это не проверка документа ботом.')
    result = [header + '\n\nКарточка ' + tag]
    for index, block in enumerate(blocks, 1):
        result.append(f'<b>Текст для отправки · {index}/{len(blocks)} · {tag}</b>\n'
                      + '<pre>' + escape(block, quote=False) + '</pre>')
    if len(result)==2 and len(('\n\n'.join(result)).encode('utf-16-le'))<=7600:
        return ['\n\n'.join(result)]
    return result
