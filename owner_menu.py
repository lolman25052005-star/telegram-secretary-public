"""Private-owner reply-keyboard routing using original Telegram messages only."""
import asyncio
from dataclasses import dataclass, replace
from time import monotonic

from telegram.ext import ApplicationHandlerStop, MessageHandler, filters

import owner_commands
import owner_context_commands
import dialog_commands
import google_menu
import google_runtime
import ui


AI = ui.BUTTON_AI
CONTEXT = ui.BUTTON_CONTEXT
SUMMARIES = ui.BUTTON_SUMMARIES
NOTIFICATIONS = ui.BUTTON_NOTIFICATIONS
STATUS = ui.BUTTON_STATUS
HELP = ui.BUTTON_HELP
DIALOGS = ui.BUTTON_DIALOGS
SETTINGS = ui.BUTTON_SETTINGS
GROK = ui.BUTTON_GROK
CALENDAR = ui.BUTTON_CALENDAR
MAIL = ui.BUTTON_MAIL
BACK = ui.BUTTON_BACK
HOME = ui.BUTTON_HOME
CANCEL = ui.BUTTON_CANCEL
OPEN_MENU = ui.BUTTON_OPEN_MENU
COLLAPSE_MENU = ui.BUTTON_COLLAPSE_MENU
PAUSE = ui.BUTTON_PAUSE
RESUME = ui.BUTTON_RESUME
MINIAPP = ui.BUTTON_MINIAPP
DRAFTS = ui.BUTTON_DRAFTS
ACTIVE_GROK = 'Активный Грок'
ENTER_USERNAME = dialog_commands.ENTER_USERNAME
BUSINESS_CONTEXT = dialog_commands.BUSINESS_CONTEXT
DIALOG_CONTEXT = dialog_commands.DIALOG_CONTEXT
CLEAR_BUSINESS_CONTEXT = dialog_commands.CLEAR_CONTEXT
CONFIRM_BUSINESS_CONTEXT = dialog_commands.CONFIRM_CONTEXT
SHOW = 'Посмотреть'
EDIT = 'Изменить'
CLEAR = 'Удалить'
CONFIRM_CLEAR = 'Да, удалить'
CONNECT = 'Подключить здесь'
TEST = 'Тест'
NOW = 'Создать сейчас'
SCHEDULE = 'Расписание'
MODEL = 'Модель диалога'
GLOBAL_MODEL = 'Общая модель'
AUTO = 'Автоматически'
LUNA = 'Luna (экономнее)'
SOL = 'Sol (дороже)'
MEMORY = 'Посмотреть память'
CLEAR_MEMORY = 'Очистить память'
CONFIRM_MEMORY = 'Да, очистить память'
DOWNLOAD = 'Скачать TXT'
EXCLUDE = 'Исключить из автоответов'
INCLUDE = 'Вернуть автоответы'
ENABLE_STYLE = 'Включить Грок'
DISABLE_STYLE = 'Выключить Грок'
MOCK = dialog_commands.GROK_LABELS['mock']
AGGRESSIVE = dialog_commands.GROK_LABELS['aggressive']
AGGRESSIVE_MOCK = dialog_commands.GROK_LABELS['aggressive_mock']
CONFIRM_STYLE = dialog_commands.GROK_CONFIRM
STYLE_VALUES = {MOCK: 'mock', AGGRESSIVE: 'aggressive', AGGRESSIVE_MOCK: 'aggressive_mock'}
NEXT = 'Следующие диалоги'
PREVIOUS = 'Предыдущие диалоги'
CLEAR_LIST = dialog_commands.CLEAR_LIST
CONFIRM_LIST = dialog_commands.CONFIRM_LIST
UNDO_LIST = dialog_commands.UNDO_LIST
STATE_KEY = 'owner_menu_state'
CALLBACKS_KEY = 'owner_menu_callbacks'
TTL_SECONDS = 600

CONTEXT_KEYBOARD = ui.menu_keyboard([[SHOW, EDIT], [CLEAR]])
CONFIRM_KEYBOARD = ui.menu_keyboard([[CONFIRM_CLEAR]])
NOTIFICATIONS_KEYBOARD = ui.menu_keyboard([[CONNECT, TEST]])
SUMMARY_KEYBOARD = ui.menu_keyboard([[NOW, SCHEDULE]])
INPUT_KEYBOARD = ui.menu_keyboard([], placeholder='Отправьте обычный текст')
RESERVED = frozenset({AI, CONTEXT, SUMMARIES, NOTIFICATIONS, STATUS, HELP, BACK, HOME, CANCEL,
                      OPEN_MENU, COLLAPSE_MENU, PAUSE, RESUME, MINIAPP, DRAFTS, ACTIVE_GROK, ENTER_USERNAME,
                      BUSINESS_CONTEXT, DIALOG_CONTEXT, CLEAR_BUSINESS_CONTEXT, CONFIRM_BUSINESS_CONTEXT,
                      SHOW, EDIT, CLEAR, CONFIRM_CLEAR, CONNECT, TEST, NOW, SCHEDULE,
                      ui.BUTTON_TEST, ui.BUTTON_SUMMARY, DIALOGS, SETTINGS, MODEL, GLOBAL_MODEL,
                      AUTO, LUNA, SOL, MEMORY, CLEAR_MEMORY, CONFIRM_MEMORY, DOWNLOAD,
                      EXCLUDE, INCLUDE, ENABLE_STYLE, DISABLE_STYLE, CONFIRM_STYLE, NEXT, PREVIOUS,
                      GROK, MOCK, AGGRESSIVE, AGGRESSIVE_MOCK, CLEAR_LIST, CONFIRM_LIST, UNDO_LIST,
                      'Грок: агрессивный', 'Выключить режим Грок', 'Да, включить для этого диалога'})
RESERVED |= frozenset(f'Диалог {number}' for number in range(1, 9))
RESERVED |= google_menu.KEYS


@dataclass(frozen=True, slots=True)
class MenuState:
    owner_id: int
    bot_id: int
    chat_id: int
    mode: str
    expires_at: float
    min_message_id: int
    dialog_key: tuple | None = None
    choices: tuple = ()
    offset: int = 0
    revision: int | None = None
    global_revision: int | None = None
    pending_style: str | None = None
    list_revision: int | None = None
    list_through: int | None = None
    control_revision: int | None = None
    google_page: object = None
    google_generation: str | None = None

    @property
    def identity(self):
        return self.owner_id, self.bot_id, self.chat_id


def _identity(update, context):
    if context.application.bot_data.get('owner_stopping'):
        return None
    if not owner_commands.ordinary_owner_message(update):
        from owner_calendar_voice import voice_identity
        return voice_identity(update, owner_id=owner_commands.configured_owner(), bot_id=context.bot.id)
    identity = (update.effective_user.id, context.bot.id, update.effective_chat.id)
    values = (*identity, update.message.message_id)
    if not all(type(value) is int and 0 < value < 2**63 for value in values):
        return None
    return identity


def _current(update, context, state):
    return (context.application.bot_data.get(STATE_KEY) is state
            and _identity(update, context) == state.identity)


def _mode(context, state, mode, **selection):
    changed = replace(state, mode=mode, expires_at=monotonic() + TTL_SECONDS,
                      dialog_key=selection.get('dialog_key'), choices=selection.get('choices', ()),
                      offset=selection.get('offset', 0), revision=selection.get('revision'),
                      global_revision=selection.get('global_revision'),
                      pending_style=selection.get('pending_style'),
                      list_revision=selection.get('list_revision'),
                      list_through=selection.get('list_through'),
                      control_revision=selection.get('control_revision'),
                      google_page=selection.get('google_page'),
                      google_generation=selection.get('google_generation'))
    context.application.bot_data[STATE_KEY] = changed
    return changed


async def _reply(update, context, state, text, keyboard, *, ephemeral=False):
    if not _current(update, context, state):
        return False
    try:
        async with asyncio.timeout(10):
            await ui.menu_reply(update, context, ui.accent_menu_text(text), parse_mode=None,
                                reply_markup=keyboard, ephemeral=ephemeral)
    except Exception:
        return False  # Fixed UI only; never retry or print a private transport error.
    return _current(update, context, state)


async def _invoke(update, context, state, callback, *args, **kwargs):
    if not _current(update, context, state):
        return None
    try:
        async with asyncio.timeout(10):
            result = await callback(update, context, *args, **kwargs)
    except Exception:
        if _current(update, context, state):
            state = _mode(context, state, 'home')
            await _reply(update, context, state,
                         'Не удалось подтвердить результат действия. Оно могло уже выполниться. '
                         'Проверьте результат в соответствующем разделе перед повторным действием. '
                         'Автоматического повтора нет.',
                         ui.main_keyboard())
        return None
    return result if _current(update, context, state) else None


async def _page(update, context, state, mode, text, keyboard, *, ephemeral=False):
    changed = _mode(context, state, mode)
    await _reply(update, context, changed, text, keyboard, ephemeral=ephemeral)
    return changed


async def _home(update, context, state, text='☰ Главное меню\n\nВыберите действие.'):
    return await _page(update, context, state, 'home', text, ui.main_keyboard(), ephemeral=True)


async def _google_worker(update, context, state, selected, text, service):
    from owner_context import OwnerContextIdentity
    try:
        # The handler returns immediately, so incoming Business messages and Back
        # remain responsive while Google is working. Late pages are discarded.
        async with asyncio.timeout(95):
            page = await google_menu.perform(service, OwnerContextIdentity(state.owner_id, state.chat_id),
                selected, text, bot_id=state.bot_id, message_id=state.min_message_id,
                sent_at=update.message.date, guard=lambda: _current(update, context, state))
        if _current(update, context, state):
            changed = _mode(context, state, page.mode, google_page=page,
                            google_generation=service.account.generation)
            await _reply(update, context, changed, page.text, ui.menu_keyboard(page.rows))
    except asyncio.CancelledError:
        raise
    except Exception:
        if _current(update, context, state):
            await _reply(update, context, state,
                'Не удалось подтвердить действие Google. Проверьте события или почту в меню. '
                'Повторная запись автоматически не выполняется.', ui.menu_keyboard([]))


async def _google(update, context, state, text):
    service = google_runtime.current_service(context.application)
    kind = 'mail' if text == google_menu.MAIL or state.mode.startswith('google_mail') else 'calendar'
    if text == BACK:
        # Going back is local and remains available even when Google is offline.
        page = state.google_page if state.mode == 'google_busy' else google_menu.parent_page(state.google_page)
        if page is not None and (service is None or state.google_generation != service.account.generation):
            page = google_menu.home('mail' if page.mode.startswith('google_mail') else 'calendar',
                                    unavailable=service is None)
        if page is None:
            await _home(update, context, state)
        else:
            changed = _mode(context, state, page.mode, google_page=page,
                            google_generation=state.google_generation)
            await _reply(update, context, changed, page.text, ui.menu_keyboard(page.rows))
        return
    if service is None or text in {google_menu.CALENDAR, google_menu.MAIL}:
        page = google_menu.home(kind, unavailable=service is None)
        changed = _mode(context, state, page.mode, google_page=page,
                        google_generation=service.account.generation if service else None)
        await _reply(update, context, changed, page.text, ui.menu_keyboard(page.rows))
        return
    tasks = context.application.bot_data.setdefault('google_menu_tasks', set())
    if len(tasks) >= 2:
        await _reply(update, context, state, 'Предыдущая проверка ещё завершается. '
                     'Повторите выбор немного позже.', ui.menu_keyboard([]))
        return
    selected = state.google_page
    if state.google_generation != service.account.generation:
        page = google_menu.home(kind)
        changed = _mode(context, state, page.mode, google_page=page,
                        google_generation=service.account.generation)
        await _reply(update, context, changed, 'Подключение изменилось. Выберите действие снова.\n\n'
                     + page.text, ui.menu_keyboard(page.rows))
        return
    state = _mode(context, state, 'google_busy', google_page=selected,
                  google_generation=service.account.generation)
    task = asyncio.create_task(_google_worker(update, context, state, selected, text, service))
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def stop_google_menu(application):
    tasks = tuple(application.bot_data.get('google_menu_tasks', ()))
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def admit_google_voice(update, context):
    from owner_calendar_voice import voice_identity
    identity = voice_identity(update, owner_id=owner_commands.configured_owner(), bot_id=context.bot.id)
    saved = context.application.bot_data.get(STATE_KEY)
    service = google_runtime.current_service(context.application)
    if (identity is None or service is None or not isinstance(saved, MenuState)
            or saved.identity != identity or saved.mode != 'google_input'
            or not isinstance(saved.google_page, google_menu.GooglePage)
            or saved.expires_at <= monotonic()
            or update.message.message_id <= saved.min_message_id
            or saved.google_generation != service.account.generation):
        return None
    changed = replace(saved, min_message_id=update.message.message_id,
                      expires_at=monotonic() + TTL_SECONDS)
    context.application.bot_data[STATE_KEY] = changed
    return changed


def current_google_voice(update, context, state):
    service = google_runtime.current_service(context.application)
    return (service is not None and _current(update, context, state)
            and state.mode == 'google_input' and state.expires_at > monotonic()
            and state.google_generation == service.account.generation)


async def process_google_voice_text(update, context, state, text):
    if not current_google_voice(update, context, state):
        return False
    if text.strip() in RESERVED or text.strip().startswith('/'):
        await _reply(update, context, state, 'Голосом можно заполнить сведения о встрече. '
            'Подтверждение записи выполняется отдельной кнопкой.', ui.menu_keyboard([]))
        return True
    await ui.begin_menu_display(update, context)
    if not current_google_voice(update, context, state):
        return False
    service = google_runtime.current_service(context.application)
    await _google_worker(update, context, state, state.google_page, text, service)
    return True


async def _control(update, context, state, action, *, value=None, key=None, offset=None):
    page = await _invoke(update, context, state, dialog_commands.perform_dialog_action,
                         action, key=key if key is not None else state.dialog_key,
                         value=value, offset=state.offset if offset is None else offset,
                         expected_revision=state.revision,
                         expected_control_revision=state.control_revision,
                         expected_global_revision=state.global_revision,
                         expected_list_revision=state.list_revision,
                         expected_list_through=state.list_through,
                         owner_guard=lambda: _current(update, context, state))
    if isinstance(page, dialog_commands.ControlPage) and _current(update, context, state):
        changed = _mode(context, state, page.mode, dialog_key=page.key, choices=page.choices,
                        offset=page.offset, revision=page.revision,
                        global_revision=page.global_revision, list_revision=page.list_revision,
                        list_through=page.list_through, control_revision=page.control_revision)
        await _reply(update, context, changed, page.text, ui.menu_keyboard(page.rows))


async def _confirm_control(update, context, state, mode, text, button, *, pending_style=None):
    changed = _mode(context, state, mode, dialog_key=state.dialog_key, offset=state.offset,
                    revision=state.revision, global_revision=state.global_revision,
                    pending_style=pending_style, control_revision=state.control_revision)
    await _reply(update, context, changed, text, ui.menu_keyboard([[button]]))


def _owner_model_help():
    try:
        policy = owner_commands.policy_from_environment()
    except owner_commands.OwnerTaskRejected:
        return 'Настройка моделей личных задач сейчас недоступна. '
    if not policy.enabled:
        return 'Личные AI-задачи сейчас выключены. '
    if policy.complex_model:
        return ('Настроен автоматический выбор Luna или Sol по объёму и структуре задачи '
                'вместе с контекстом. ')
    return 'Сейчас настроена Luna; автоматический выбор Sol для личных задач выключен. '


async def _handle(update, context, state, text, expired):
    if text in {PAUSE, RESUME}:
        secretary_control = ui.secretary_control
        state = _mode(context, state, 'home')
        result = await _invoke(update, context, state, secretary_control.perform_control,
                               text == RESUME, owner_guard=lambda: _current(update, context, state))
        if not _current(update, context, state):
            return
        # Apply the emergency control before any best-effort Telegram deletion.
        await ui.begin_menu_display(update, context, delete_command=True)
        if result is True and _current(update, context, state):
            description = ('Секретарь включён. Автоответы будут только на новые входящие сообщения.'
                           if secretary_control.enabled() else
                           'Автоответы приостановлены во всех диалогах. Архив и меню доступны.')
            await _reply(update, context, state, description, ui.main_keyboard())
        elif _current(update, context, state):
            await _reply(update, context, state, 'Не удалось подтвердить изменение. Проверьте статус.',
                         ui.main_keyboard())
    elif text == COLLAPSE_MENU:
        await _page(update, context, state, 'home',
                    'Меню свёрнуто. Ожидание ввода отменено. '
                    'Чтобы вернуться к функциям, нажмите «☰ Открыть меню».',
                    ui.collapsed_keyboard(), ephemeral=True)
    elif text == OPEN_MENU:
        await _home(update, context, state)
    elif text in {HOME, CANCEL}:
        await _home(update, context, state, 'ГЛАВНОЕ МЕНЮ\n\nОжидание ввода отменено. Выберите действие.')
    elif text == BACK:
        if state.mode.startswith('google_'):
            await _google(update, context, state, text)
        elif state.mode in {'await_grok_username', 'grok_matches'}:
            await _control(update, context, state, 'grok_list')
        elif state.mode in {'await_business_context', 'confirm_business_context'}:
            await _control(update, context, state, 'business_context')
        elif state.mode in {'await_dialog_context', 'confirm_dialog_context'}:
            await _control(update, context, state, 'dialog_context')
        elif state.mode == 'business_context':
            await _control(update, context, state, 'settings')
        elif state.mode == 'dialog_context':
            await _control(update, context, state, 'dialog')
        elif state.mode == 'grok_active':
            await _control(update, context, state, 'grok_active_list')
        elif state.mode == 'grok_active_dialogs':
            await _control(update, context, state, 'grok_list')
        elif state.mode == 'confirm_list_clear':
            await _control(update, context, state, 'list', offset=0)
        elif state.mode == 'confirm_style':
            await _control(update, context, state, 'grok')
        elif state.mode == 'grok':
            await _control(update, context, state, 'grok_list')
        elif state.mode in {'dialog_model', 'dialog_memory', 'confirm_memory'}:
            await _control(update, context, state, 'dialog')
        elif state.mode == 'dialog':
            await _control(update, context, state, 'list')
        elif state.mode == 'global_model':
            await _control(update, context, state, 'settings')
        elif state.mode in {'await_context', 'confirm_clear'}:
            await _page(update, context, state, 'context', 'КОНТЕКСТ\n\nВыберите действие со справкой.', CONTEXT_KEYBOARD)
        else:
            await _home(update, context, state)
    elif text == MINIAPP:
        keyboard = ui.miniapp_launch_keyboard()
        if keyboard is None:
            await _home(update, context, state, 'Приложение пока не подключено. Все функции доступны в меню бота.')
        else:
            state = _mode(context, state, 'home')
            await _reply(update, context, state, 'Откройте приложение внутри Telegram кнопкой ниже.', keyboard)
    elif text == AI:
        await _page(update, context, state, 'await_ai',
                    'AI-ЗАДАЧА\n\nОтправьте задачу следующим обычным сообщением: до 3500 символов. '
                    + _owner_model_help() + 'Справка из «Контекста» используется и Luna, и Sol. '
                    'Для выхода нажмите «Назад».', INPUT_KEYBOARD)
    elif text in {google_menu.CALENDAR, google_menu.MAIL} or (state.mode.startswith('google_')
            and (text in google_menu.KEYS or text not in RESERVED)):
        await _google(update, context, state, text)
    elif text == CONTEXT:
        await _page(update, context, state, 'context',
                    'КОНТЕКСТ\n\nЭто явно заданная справка для ваших личных AI-задач. '
                    'Одна справка используется и Luna, и Sol при выборе соответствующей модели. '
                    'Собеседникам эта личная справка не передаётся. '
                    'Выберите действие. Автоматическая память не включена.', CONTEXT_KEYBOARD)
    elif text == SUMMARIES:
        await _page(update, context, state, 'summaries',
                    'СВОДКИ\n\nМожно создать сводку сейчас или посмотреть расписание. '
                    'Результат отправляется в подключённый чат уведомлений.', SUMMARY_KEYBOARD)
    elif text == NOTIFICATIONS:
        await _page(update, context, state, 'notifications',
                    'УВЕДОМЛЕНИЯ\n\nПодключите этот личный чат для важных уведомлений и сводок '
                    'или проверьте отправку.', NOTIFICATIONS_KEYBOARD)
    elif text == DIALOGS:
        await _control(update, context, state, 'list', offset=0)
    elif text == GROK:
        if state.dialog_key is not None and state.mode in {'dialog', 'dialog_context', 'grok'}:
            await _control(update, context, state, 'grok')
        else:
            await _control(update, context, state, 'grok_list', offset=0)
    elif text == ACTIVE_GROK:
        await _control(update, context, state, 'grok_active_list', offset=0)
    elif text == ENTER_USERNAME and state.mode in {'grok_dialogs', 'grok_matches'}:
        prompt = dialog_commands._username_prompt()
        await _page(update, context, state, prompt.mode, prompt.text, INPUT_KEYBOARD)
    elif text == SETTINGS:
        await _control(update, context, state, 'settings')
    elif text == CLEAR_LIST and state.mode == 'dialogs':
        await _control(update, context, state, 'prepare_list_clear')
    elif text == CONFIRM_LIST and state.mode == 'confirm_list_clear':
        # Consume before the owner gate awaits; a failed confirmation cannot
        # later clear a newly opened list or newly arrived activity.
        state = _mode(context, state, 'dialogs', list_revision=state.list_revision,
                      list_through=state.list_through)
        await _control(update, context, state, 'clear_list', offset=0)
    elif state.mode in {'dialogs', 'grok_dialogs', 'grok_active_dialogs', 'grok_matches'} and text in dict(state.choices):
        action = {'dialogs': 'dialog', 'grok_dialogs': 'grok', 'grok_active_dialogs': 'grok_active',
                  'grok_matches': 'grok'}[state.mode]
        await _control(update, context, state, action,
                       key=dict(state.choices)[text])
    elif state.mode in {'dialogs', 'grok_dialogs', 'grok_active_dialogs'} and text in {NEXT, PREVIOUS}:
        action = {'dialogs': 'list', 'grok_dialogs': 'grok_list', 'grok_active_dialogs': 'grok_active_list'}[state.mode]
        await _control(update, context, state, action,
                       offset=max(0, state.offset + (8 if text == NEXT else -8)))
    elif text == MODEL and state.mode == 'dialog':
        await _control(update, context, state, 'model')
    elif text == GLOBAL_MODEL and state.mode == 'settings':
        await _control(update, context, state, 'global_model')
    elif text == BUSINESS_CONTEXT and state.mode == 'settings':
        await _control(update, context, state, 'business_context')
    elif text == DIALOG_CONTEXT and state.mode in {'dialog', 'grok'}:
        await _control(update, context, state, 'dialog_context')
    elif text == SHOW and state.mode in {'business_context', 'dialog_context'}:
        await _control(update, context, state, 'show_' + state.mode)
    elif text == EDIT and state.mode in {'business_context', 'dialog_context'}:
        changed = _mode(context, state, 'await_' + state.mode, dialog_key=state.dialog_key,
                        revision=state.revision, global_revision=state.global_revision,
                        control_revision=state.control_revision)
        await _reply(update, context, changed,
            'ИЗМЕНЕНИЕ СПРАВКИ ДЛЯ ОТВЕТОВ\n\nОтправьте новую справку: от 1 до 800 символов. '
            'Лучше 2–4 коротких факта: например, работа, цены и условия. '
            'Она заменит прежнюю и будет использоваться в ответах людям. '
            'При изменении автоматическая сводка памяти сбросится; сохранённые сообщения останутся. '
            'Личный «🧠 Контекст» не изменится. Для отмены нажмите «Назад».\n\n'
            + dialog_commands.CONTEXT_BUDGET, INPUT_KEYBOARD)
    elif text == CLEAR_BUSINESS_CONTEXT and state.mode in {'business_context', 'dialog_context'}:
        await _confirm_control(update, context, state, 'confirm_' + state.mode,
            'ОЧИСТКА СПРАВКИ ДЛЯ ОТВЕТОВ\n\nУдалить выбранную справку для ответов? '
            'Автоматическая сводка памяти сбросится. Сохранённые сообщения, другие справки '
            'и режим Grok сохранятся. Подтвердите кнопкой '
            '«Да, очистить справку» или нажмите «Назад».', CONFIRM_BUSINESS_CONTEXT)
    elif text == CONFIRM_BUSINESS_CONTEXT and state.mode in {'confirm_business_context', 'confirm_dialog_context'}:
        selected = state.mode.removeprefix('confirm_')
        state = _mode(context, state, selected, dialog_key=state.dialog_key,
                      revision=state.revision, global_revision=state.global_revision,
                      control_revision=state.control_revision)
        await _control(update, context, state, 'clear_' + selected)
    elif text in {AUTO, LUNA, SOL} and state.mode in {'dialog_model', 'global_model'}:
        await _control(update, context, state,
                       'set_model' if state.mode == 'dialog_model' else 'set_global_model',
                       value={AUTO: 'auto', LUNA: 'luna', SOL: 'sol'}[text])
    elif text == MEMORY and state.mode == 'dialog':
        await _control(update, context, state, 'memory')
    elif text == CLEAR_MEMORY and state.mode in {'dialog', 'dialog_memory'}:
        await _confirm_control(update, context, state, 'confirm_memory',
                               'ОЧИСТКА ПАМЯТИ\n\nОчистить контекст выбранного диалога? '
                               'Личная справка «🧠 Контекст» не изменится. '
                               'Архив сообщений и сохранённые TXT останутся. '
                               'Для продолжения нажмите «Да, очистить память».', CONFIRM_MEMORY)
    elif text == CONFIRM_MEMORY and state.mode == 'confirm_memory':
        await _control(update, context, state, 'clear_memory')
    elif text == DOWNLOAD and state.mode in {'dialog', 'dialog_memory'}:
        await _control(update, context, state, 'export')
    elif text in {EXCLUDE, INCLUDE} and state.mode == 'dialog':
        await _control(update, context, state, 'set_excluded', value=text == EXCLUDE)
    elif text in STYLE_VALUES and state.mode == 'grok':
        if not dialog_commands.grok_ready(context):
            await _control(update, context, state, 'grok')
        else:
            await _confirm_control(update, context, state, 'confirm_style',
                                   'ГРОК: ПОДТВЕРЖДЕНИЕ\n\nРежим: ' + text
                                   + '. Включить Grok (xAI) на 20 минут только для выбранного '
                                   'собеседника? Таймер начнётся после подтверждения. '
                                   'Возможна нецензурная лексика; угрозы, ненависть и травля запрещены. '
                                   'Пауза после вашей реплики — 15 минут; она важнее Грок. '
                                   'Исключение диалога сохраняется. Нет искусственного ожидания '
                                   '6 секунд, но AI и сеть занимают время.',
                                   CONFIRM_STYLE, pending_style=STYLE_VALUES[text])
    elif text == CONFIRM_STYLE and state.mode == 'confirm_style':
        # Consume before the first awaited gate: a failed/late confirmation can
        # never survive as a hidden renewal for the next incoming message.
        chosen = state.pending_style
        state = _mode(context, state, 'grok', dialog_key=state.dialog_key,
                      offset=state.offset, revision=state.revision,
                      global_revision=state.global_revision, control_revision=state.control_revision)
        if chosen in dialog_commands.GROK_LABELS:
            await _control(update, context, state, 'set_style', value=chosen)
    elif text == DISABLE_STYLE and state.mode == 'grok_active':
        await _control(update, context, state, 'stop_grok')
    elif text == DISABLE_STYLE and state.mode == 'grok':
        await _control(update, context, state, 'set_style', value='normal')
    elif text in {STATUS, HELP}:
        state = _mode(context, state, 'home')
        await _invoke(update, context, state, ui.status_command if text == STATUS else ui.help_command)
    elif text == SHOW and state.mode == 'context':
        await _invoke(update, context, state, owner_context_commands.perform_owner_context, 'show',
                      display=ui.current_menu_display(update, context))
    elif text == EDIT and state.mode == 'context':
        await _page(update, context, state, 'await_context',
                    'ИЗМЕНЕНИЕ КОНТЕКСТА\n\nОтправьте новую справку обычным сообщением: '
                    'от 1 до 3000 символов. Она заменит прежний контекст. Для выхода нажмите «Назад».',
                    INPUT_KEYBOARD)
    elif text == CLEAR and state.mode == 'context':
        await _page(update, context, state, 'confirm_clear',
                    'УДАЛЕНИЕ КОНТЕКСТА\n\nУдалить сохранённую справку для личных AI-задач? '
                    'Подтвердите кнопкой «Да, удалить» или нажмите «Назад».', CONFIRM_KEYBOARD)
    elif text == CONFIRM_CLEAR and state.mode == 'confirm_clear':
        result = await _invoke(update, context, state, owner_context_commands.perform_owner_context, 'clear')
        if result is True and _current(update, context, state):
            await _page(update, context, state, 'context',
                        'КОНТЕКСТ\n\nВыберите следующее действие со справкой.', CONTEXT_KEYBOARD)
    elif text == CONNECT and state.mode == 'notifications':
        state = _mode(context, state, 'home')
        await _invoke(update, context, state, context.application.bot_data[CALLBACKS_KEY]['start'])
    elif (text == TEST and state.mode == 'notifications') or text == ui.BUTTON_TEST:
        await _invoke(update, context, state, context.application.bot_data[CALLBACKS_KEY]['testnotify'])
    elif (text == NOW and state.mode == 'summaries') or text == ui.BUTTON_SUMMARY:
        await _invoke(update, context, state, context.application.bot_data[CALLBACKS_KEY]['summary'])
    elif text == SCHEDULE and state.mode == 'summaries':
        await _reply(update, context, state,
                     'РАСПИСАНИЕ СВОДОК\n\nЕжедневно в 06:00, 15:00 и 21:00 по московскому времени. '
                     'Кнопка «Создать сейчас» использует ту же очередь: одновременно готовится одна сводка.',
                     SUMMARY_KEYBOARD)
    elif text in RESERVED:
        await _home(update, context, state, 'ГЛАВНОЕ МЕНЮ\n\nСначала откройте нужный раздел кнопкой ниже.')
    elif state.mode == 'await_grok_username':
        await _control(update, context, state, 'find_grok_username', value=update.message.text.strip())
    elif state.mode in {'await_business_context', 'await_dialog_context'}:
        if not dialog_commands.valid_context(update.message.text):
            await _reply(update, context, state,
                'Справка не сохранена. Нужен обычный текст от 1 до 800 символов. '
                'Отправьте исправленный текст или нажмите «Назад».', INPUT_KEYBOARD)
        else:
            selected = state.mode.removeprefix('await_')
            state = _mode(context, state, selected, dialog_key=state.dialog_key,
                          revision=state.revision, global_revision=state.global_revision,
                          control_revision=state.control_revision)
            await _control(update, context, state, 'set_' + selected, value=update.message.text)
    elif state.mode == 'await_ai':
        result = await _invoke(update, context, state, owner_commands.submit_owner_text, update.message.text)
        if result is True and _current(update, context, state):
            await _home(update, context, state, 'ГЛАВНОЕ МЕНЮ\n\nВыберите следующее действие.')
    elif state.mode == 'await_context':
        result = await _invoke(update, context, state, owner_context_commands.perform_owner_context,
                               'set', text=update.message.text)
        if result is True and _current(update, context, state):
            await _page(update, context, state, 'context',
                        'КОНТЕКСТ\n\nВыберите следующее действие со справкой.', CONTEXT_KEYBOARD)
    else:
        text = ('Время ожидания ввода истекло. ' if expired else '') + (
            'Для выбора действия нажмите «☰ Открыть меню» или отправьте /menu. '
            'Для личной задачи затем выберите «🤖 AI-задача».')
        changed = _mode(context, state, 'home')
        await _reply(update, context, changed, text, None)


async def owner_menu_message(update, context):
    identity = _identity(update, context)
    if identity is None:
        raise ApplicationHandlerStop
    if await ui.check_owner(update) is not True or _identity(update, context) != identity:
        raise ApplicationHandlerStop
    saved = context.application.bot_data.get(STATE_KEY)
    now = monotonic()
    if not isinstance(saved, MenuState) or saved.identity != identity:
        saved = MenuState(*identity, 'home', now + TTL_SECONDS, 0)
    message_id = update.message.message_id
    if message_id <= saved.min_message_id:
        raise ApplicationHandlerStop
    expired = now >= saved.expires_at
    state = replace(saved, mode='home' if expired else saved.mode,
                    dialog_key=None if expired else saved.dialog_key,
                    choices=() if expired else saved.choices,
                    revision=None if expired else saved.revision,
                    global_revision=None if expired else saved.global_revision,
                    pending_style=None if expired else saved.pending_style,
                    list_revision=None if expired else saved.list_revision,
                    list_through=None if expired else saved.list_through,
                    control_revision=None if expired else saved.control_revision,
                    google_page=None if expired else saved.google_page,
                    google_generation=None if expired else saved.google_generation,
                    expires_at=now + TTL_SECONDS, min_message_id=message_id)
    context.application.bot_data[STATE_KEY] = state
    text = update.message.text.strip()
    commands = {'/menu', '/start', '/status', '/help'}
    commands |= {command + '@' + context.bot.username.casefold() for command in tuple(commands)}
    if text not in {PAUSE, RESUME}:
        await ui.begin_menu_display(update, context,
                                    delete_command=text in RESERVED or text.casefold() in commands)
    if not _current(update, context, state):
        raise ApplicationHandlerStop
    if update.message.text.startswith('/'):
        # CommandHandler still receives the real update in group 0. Only the
        # pending menu input is cancelled; no synthetic command/update is made.
        _mode(context, state, 'home')
        return
    await _handle(update, context, state, update.message.text.strip(), expired)
    raise ApplicationHandlerStop


def register_menu_handler(application, *, start, testnotify, summary, grok_ready=None):
    application.bot_data[CALLBACKS_KEY] = {'start': start, 'testnotify': testnotify, 'summary': summary}
    application.bot_data[dialog_commands.GROK_READY_KEY] = grok_ready
    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT,
                                           owner_menu_message), group=-1)
