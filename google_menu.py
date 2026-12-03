"""Owner-only Google pages. Data stays out of Business AI prompts and summaries."""
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import unicodedata
from zoneinfo import ZoneInfo

from calendar_intent import PROPOSED_DURATION_NOTICE, merge_turn, render_availability
from google_service import SOURCE_NAMES, GoogleServiceError


CALENDAR = '📅 Календарь'
MAIL = '✉️ Почта'
AGENDA = 'Мои события'
ADD = 'Добавить событие'
PROPOSALS = 'Предложения встреч'
CONFIRM = 'Подтвердить запись'
REJECT = 'Отклонить предложение'
CHECK_MAIL = 'Проверить почту'
REFRESH_MAIL = 'Обновить список'
SUMMARIZE_MAIL = 'Сделать сводку'
ALL_MAIL = 'Все ящики'
GMAIL = 'Gmail'
YANDEX = 'Яндекс'
UNIVERSITY = 'Университет'
BACK = 'Назад'
KEYS = frozenset((CALENDAR, MAIL, AGENDA, ADD, PROPOSALS, CONFIRM, REJECT,
                  CHECK_MAIL, REFRESH_MAIL, SUMMARIZE_MAIL, ALL_MAIL, GMAIL, YANDEX, UNIVERSITY))
KEYS |= frozenset(f'Встреча {n}' for n in range(1, 9))
KEYS |= frozenset(f'Письмо {n}' for n in range(1, 9))
KEYS |= frozenset(f'Событие {n}' for n in range(1, 9))
MOSCOW = ZoneInfo('Europe/Moscow')


@dataclass(frozen=True)
class GooglePage:
    mode: str
    text: str = field(repr=False)
    rows: tuple = ()
    draft: object = field(default=None, repr=False)
    choices: tuple = field(default=(), repr=False)
    proposal_id: str | None = None
    revision: int | None = None
    source: str | None = None
    parent: object = field(default=None, repr=False)
    message_id: str | None = field(default=None, repr=False)


def clean(value, limit=500, *, multiline=False):
    text = str(value or '')
    result, units = [], 0
    for char in text[:limit]:
        if (unicodedata.category(char) in {'Cc', 'Cf', 'Cs'}
                and not (multiline and char in '\n\t')):
            continue
        width = 2 if ord(char) > 0xffff else 1
        if units + width > limit:
            break
        result.append(char)
        units += width
    return ''.join(result)


def home(kind, *, unavailable=False):
    if unavailable:
        return GooglePage('google_' + kind,
            'Подключение Google пока недоступно. Настройка выполняется отдельно; '
            'пароли и ключи сюда отправлять не нужно.', ())
    if kind == 'calendar':
        return GooglePage('google_calendar', '📅 Календарь\n\nВаш основной Google Календарь. '
            'Встречи из диалогов записываются только после вашего подтверждения. '
            'Собеседники видят лишь ответ о занятости на предложенное время.',
            ((AGENDA, ADD), (PROPOSALS,)))
    return GooglePage('google_mail', '✉️ Почта\n\nВыберите ящик: покажу последние доступные письма, '
        'включая полученные до подключения. Яндекс и университет появляются здесь после пересылки в Gmail. '
        'Письма открываются только в вашем личном чате. '
        'AI получает текст только по кнопке «Сделать сводку».',
        ((ALL_MAIL, GMAIL), (YANDEX, UNIVERSITY), (CHECK_MAIL,)))


def parent_page(page):
    if page is None or page.mode in {'google_calendar', 'google_mail'}:
        return None
    if isinstance(page.parent, GooglePage):
        return page.parent
    return home('mail' if page.mode.startswith('google_mail') else 'calendar')


def _number(number):
    return ('1️⃣', '2️⃣', '3️⃣', '4️⃣', '5️⃣', '6️⃣', '7️⃣', '8️⃣')[number - 1]


def _require(service, identity, guard):
    if guard() is not True or service.state.current_account(identity) != service.account:
        raise ValueError('google_menu_stale')


def _when(start, end):
    try:
        first = datetime.fromisoformat(start.replace('Z', '+00:00')).astimezone(MOSCOW)
        last = datetime.fromisoformat(end.replace('Z', '+00:00')).astimezone(MOSCOW)
        return f'{first:%d.%m.%Y %H:%M} — {last:%d.%m.%Y %H:%M} (Москва)'
    except (ValueError, TypeError, AttributeError):
        return 'Время уточняется'


async def preview(service, identity, proposal, guard, *, parent=None):
    _require(service, identity, guard)
    if proposal.status == 'created':
        return GooglePage('google_proposal', '✅ Уже добавлено\n\n' + clean(proposal.title)
            + '\n' + _when(proposal.start, proposal.end), (),
            proposal_id=proposal.proposal_id, revision=proposal.revision, parent=parent)
    if proposal.status not in {'awaiting', 'confirmed'}:
        return GooglePage('google_proposal', 'Предложение нельзя записать повторно. '
            'Если результат прошлой попытки неизвестен, проверьте «Мои события».', ())
    verdict = await service.free_busy(proposal.start, proposal.end)
    _require(service, identity, guard)
    text = ('📅 Проверьте встречу\n\n' + clean(proposal.title) + '\n🕒 '
            + _when(proposal.start, proposal.end))
    if proposal.location:
        text += '\n📍 Место: ' + clean(proposal.location)
    if proposal.duration_proposed:
        text += '\n\n⚠️ ' + PROPOSED_DURATION_NOTICE
    text += '\n\n' + render_availability('potentially_free' if verdict == 'free' else verdict,
                                          proposal.start, proposal.end)
    text += '\n\nЗапись только в вашем календаре. Приглашения участникам не отправляются.'
    rows = ((CONFIRM,), (REJECT,)) if verdict == 'free' else ((REJECT,),)
    if verdict != 'free':
        text += '\nВыберите другое время через «Добавить событие» или решите вопрос лично.'
    return GooglePage('google_proposal', text, rows, proposal_id=proposal.proposal_id,
                      revision=proposal.revision, parent=parent)


def _mail_notice(error):
    code = str(error)
    return {
        'source_not_configured': 'Пересылка этого ящика пока не подтверждена. Проверьте её в настройках почты.',
        'source_ambiguous': 'Не удалось однозначно определить ящик. Проверьте ярлыки пересылки в Gmail.',
        'mail_missing': 'Письмо больше недоступно в этом списке. Обновите список.',
        'summary_sensitive': 'В письме найдены данные, которые нельзя безопасно передать AI. Сводка не создана.',
        'summary_limit': 'На сегодня лимит сводок писем достигнут. Текст письма доступен без AI.',
        'summary_unknown': 'Результат запроса AI неизвестен. Повторный платный запрос автоматически не отправляется.',
        'summary_unavailable': 'Сводка сейчас недоступна. Текст письма можно прочитать без AI.',
        'claude_budget': 'Бюджет Claude с учётом удержанных сумм не позволяет новую сводку. Текст письма доступен без ИИ.',
        'claude_accounting': 'Учёт расходов Claude требует проверки. Сводка остановлена; автоматического повтора не будет.',
        'busy': 'Предыдущая проверка ещё завершается. Повторите выбор немного позже.',
    }.get(code, 'Не удалось обновить почту. Проверьте подключение и повторите позже.')


async def mail_list(service, identity, source, guard):
    _require(service, identity, guard)
    notice = ''
    try:
        headers = await service.refresh_recent_mail(identity, source=source, limit=8, guard=guard)
    except GoogleServiceError as error:
        _require(service, identity, guard)
        notice = _mail_notice(error) + '\nПоказаны ранее доступные письма.'
        headers = service.cached_recent_mail(identity, source=source, limit=8)
    _require(service, identity, guard)
    title = SOURCE_NAMES.get(source, ALL_MAIL)
    lines, choices, rows = [f'✉️ Почта · {title}'], [], []
    if notice:
        lines.append(notice)
    for n, item in enumerate(headers[:8], 1):
        button = f'Письмо {n}'
        lines.append(f'{_number(n)} [{SOURCE_NAMES[item.source]}] {clean(item.sender, 120)}\n'
                     + clean(item.subject or 'Без темы', 170) + '\n' + clean(item.date, 75))
        choices.append((button, item.message_id))
        rows.append((button,))
    if not headers:
        lines.append('Доступных писем пока нет. Если письмо есть в исходном ящике, '
                     'убедитесь, что его копия появилась в Gmail в папке этого ящика.')
    rows.append((REFRESH_MAIL,))
    return GooglePage('google_mail_list', '\n\n'.join(lines), tuple(rows),
                      choices=tuple(choices), source=source, parent=home('mail'))


async def perform(service, identity, page, text, *, bot_id, message_id, sent_at, guard):
    """Called only with a current original owner update. No synthetic Telegram update."""
    _require(service, identity, guard)
    if text == CALENDAR:
        return home('calendar')
    if text == MAIL:
        return home('mail')
    if text == BACK:
        return parent_page(page)
    if text == AGENDA:
        now = datetime.now(MOSCOW)
        events = await service.list_events(identity, now.isoformat(),
                                          (now + timedelta(days=7)).isoformat(), limit=8)
        _require(service, identity, guard)
        lines, choices, rows = ['📅 Мои события\n\nБлижайшие 7 дней. Нажмите номер, чтобы открыть детали.'], [], []
        for n, event in enumerate(events[:8], 1):
            first, last = event.get('start', {}), event.get('end', {})
            when = (_when(first['dateTime'], last['dateTime'])
                    if 'dateTime' in first and 'dateTime' in last
                    else clean(first.get('date')) + ' (весь день)')
            lines.append(_number(n) + ' ' + clean(event.get('summary') or 'Без названия', 220) + '\n🕒 ' + when)
            button = f'Событие {n}'
            choices.append((button, event))
            rows.append((button,))
        if not events:
            lines.append('На эти дни событий нет.')
        return GooglePage('google_agenda', '\n\n'.join(lines), (*rows, (ADD, PROPOSALS)),
                          choices=tuple(choices), parent=home('calendar'))
    if page and page.mode == 'google_agenda' and text in dict(page.choices):
        event = dict(page.choices)[text]
        first, last = event.get('start', {}), event.get('end', {})
        when = (_when(first['dateTime'], last['dateTime'])
                if 'dateTime' in first and 'dateTime' in last
                else clean(first.get('date')) + ' (весь день)')
        lines = ['📅 ' + clean(event.get('summary') or 'Без названия', 300), '🕒 ' + when]
        if event.get('location'):
            lines.append('📍 ' + clean(event['location'], 400))
        if event.get('description'):
            lines.append(clean(event['description'], 1800, multiline=True))
        return GooglePage('google_event', '\n\n'.join(lines), (), parent=page)
    if text == ADD:
        return GooglePage('google_input', '📅 Новое событие\n\nРасскажите о встрече текстом или '
            'голосовым сообщением. Я покажу запись перед вашим подтверждением.\n\n'
            'Например: «Название: встреча с Анной; 10 октября с 15:00 до 16:00». '
            'По умолчанию — Москва и текущий год.', ())
    if text == PROPOSALS:
        proposals = service.state.list_calendar(identity, service.account, limit=8)
        lines, choices, rows = ['📅 Предложения встреч\n\nВыберите встречу для проверки и подтверждения.'], [], []
        for n, item in enumerate(proposals, 1):
            button = f'Встреча {n}'
            lines.append(f'{_number(n)} {clean(item.title, 180)}\n🕒 {_when(item.start, item.end)}')
            choices.append((button, (item.proposal_id, item.revision)))
            rows.append((button,))
        if not choices:
            lines.append('Предложений пока нет.')
        return GooglePage('google_proposals', '\n\n'.join(lines), tuple(rows), choices=tuple(choices),
                          parent=home('calendar'))
    if page and page.mode == 'google_proposals' and text in dict(page.choices):
        proposal_id, revision = dict(page.choices)[text]
        proposal = service.state.get_calendar(service.account, proposal_id)
        if proposal is None or proposal.revision != revision:
            return GooglePage('google_calendar', 'Предложение изменилось. Откройте список снова.', ((PROPOSALS,),))
        return await preview(service, identity, proposal, guard, parent=page)
    if page and page.mode == 'google_proposal' and text in {CONFIRM, REJECT}:
        proposal_id, revision = page.proposal_id, page.revision
        if text == REJECT:
            saved = service.state.cancel_calendar(identity, service.account, proposal_id, revision,
                                                   bot_id=bot_id, message_id=message_id)
            return GooglePage('google_calendar', 'Предложение отклонено.' if saved else
                              'Предложение уже изменилось. Проверьте список.', ((PROPOSALS,),))
        # A typed label cannot confirm a busy preview or a non-current choice.
        if (CONFIRM,) not in page.rows:
            return home('calendar')
        if not service.state.confirm_calendar(identity, service.account, proposal_id, revision,
                                               bot_id=bot_id, message_id=message_id):
            return GooglePage('google_calendar', 'Подтверждение устарело. Откройте предложение снова.',
                              ((PROPOSALS,),))
        result = await service.create_confirmed(proposal_id, revision, guard=guard)
        _require(service, identity, guard)
        messages = {
            'created': '✅ Событие добавлено в ваш Google Календарь.',
            'needs_reconfirmation': 'Перед записью занятость изменилась или не удалось её проверить. '
                'Событие не создано. Откройте предложение снова.',
            'unknown': 'Результат записи пока не подтверждён. Повторная запись не выполняется. '
                'Проверьте «Мои события».',
        }
        return GooglePage('google_calendar', messages.get(result,
            'Предложение изменилось. Откройте список снова.'), ((AGENDA, PROPOSALS),))
    if text == CHECK_MAIL:
        result = await service.poll_mail()
        _require(service, identity, guard)
        listed = await mail_list(service, identity, None, guard)
        ready = result in {'ready', 'ok', 'no_changes'}
        status = ('✅ Почта проверена.' if ready else
                  'Проверка новых уведомлений не завершена. Ниже — доступные письма; '
                  'при повторении проверьте подключение.')
        return replace(listed, text=status + '\n\n' + listed.text)
    if text in {ALL_MAIL, GMAIL, YANDEX, UNIVERSITY}:
        source = {ALL_MAIL: None, GMAIL: 'gmail', YANDEX: 'yandex', UNIVERSITY: 'university'}[text]
        return await mail_list(service, identity, source, guard)
    if page and page.mode == 'google_mail_list' and text == REFRESH_MAIL:
        return await mail_list(service, identity, page.source, guard)
    if page and page.mode == 'google_mail_list' and text in dict(page.choices):
        message_id = dict(page.choices)[text]
        try:
            detail = await service.mail_detail(identity, message_id, guard=guard)
        except GoogleServiceError as error:
            _require(service, identity, guard)
            return replace(page, text='ℹ️ ' + _mail_notice(error), rows=((REFRESH_MAIL,),))
        _require(service, identity, guard)
        header = detail.header
        body = detail.text or 'Текстовая версия письма недоступна. Откройте письмо в Gmail.'
        value = clean(body, 2700, multiline=True)
        if len(body.encode('utf-16-le', errors='replace')) // 2 > 2700 or detail.truncated:
            value += '\n\nПоказан фрагмент. Полное письмо доступно в Gmail.'
        heading = ('✉️ ' + clean(header.subject or 'Без темы', 220)
                   + '\nОт: ' + clean(header.sender, 180) + '\n' + clean(header.date, 100)
                   + '\nЯщик: ' + SOURCE_NAMES[header.source])
        rows = () if detail.unavailable else ((SUMMARIZE_MAIL,),)
        if rows:
            value += '\n\n✨ «Сделать сводку» передаст текст этого письма AI. Вложения не отправляются.'
        return GooglePage('google_mail_body', heading + '\n\n' + value, rows,
                          source=page.source, parent=page, message_id=message_id)
    if page and page.mode == 'google_mail_body' and text == SUMMARIZE_MAIL:
        if (SUMMARIZE_MAIL,) not in page.rows or not page.message_id:
            return page
        try:
            summary = await service.summarize_mail(identity, page.message_id, explicit=True, guard=guard)
            _require(service, identity, guard)
            value = '✨ Сводка письма\n\n' + clean(summary.text, 3100, multiline=True)
            if summary.truncated:
                value += '\n\nОбработан доступный фрагмент письма.'
            value += '\n\nСводка AI может ошибаться. «Назад» откроет само письмо.'
        except GoogleServiceError as error:
            _require(service, identity, guard)
            value = 'ℹ️ ' + _mail_notice(error)
        return GooglePage('google_mail_summary', value, (), parent=page,
                          source=page.source, message_id=page.message_id)
    if page and page.mode == 'google_input' and text not in KEYS:
        parsed = merge_turn(text, sent_at=sent_at, draft=page.draft, owner_mode=True)
        if not parsed.complete:
            return GooglePage('google_input', parsed.question, (), draft=parsed.draft)
        _require(service, identity, guard)
        draft = parsed.draft
        proposal = service.state.prepare_calendar(service.account, title=draft.title,
            start=parsed.start, end=parsed.end, time_zone=draft.zone, location=draft.location,
            confirmation_after_message_id=message_id)
        return await preview(service, identity, proposal, guard)
    return home('mail' if page and page.mode.startswith('google_mail') else 'calendar')
