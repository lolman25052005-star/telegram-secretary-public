"""Private-owner controls over registered Business dialogs; no model requests."""
import asyncio
import math
import time
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import Event

import dialog_memory
import owner_commands
import storage
import ui
from text_archive import build_dialog_export


PAGE_SIZE = 8
STORE_KEY = 'dialog_store'
EXPORT_KEY = 'dialog_export_work'
CLOSING_KEY = 'dialog_controls_closing'
MODEL_LABELS = {'auto': 'Авто', 'luna': 'Luna', 'sol': 'Sol'}
GROK_READY_KEY = 'grok_ready'
GROK_LABELS = {'mock': 'Насмешка', 'aggressive': 'Агрессия',
               'aggressive_mock': 'Агрессия+насмешка'}
GROK_CONFIRM = 'Да, включить на 20 минут'
CLEAR_LIST = 'Очистить список'
CONFIRM_LIST = 'Да, очистить список'
UNDO_LIST = 'Отменить очистку списка'
ACTIVE_GROK = 'Активный Грок'
ENTER_USERNAME = 'Ввести @имя'
BUSINESS_CONTEXT = 'Общая справка для ответов'
DIALOG_CONTEXT = 'Справка собеседника'
CLEAR_CONTEXT = 'Очистить справку'
CONFIRM_CONTEXT = 'Да, очистить справку'
CONTEXT_BUDGET = ('Для Luna/Sol справки и память вместе ограничены бюджетом. '
                  'Если проверка бюджета не пройдёт, бот уведомит тебя и не ответит без справки. '
                  'Grok использует справки целиком по своему тарифу.')


@dataclass(frozen=True)
class ControlPage:
    mode: str
    text: str
    rows: tuple = ()
    key: tuple | None = None
    choices: tuple = ()
    offset: int = 0
    revision: int | None = None
    global_revision: int | None = None
    list_revision: int | None = None
    list_through: int | None = None
    control_revision: int | None = None


@dataclass(repr=False)
class ExportWork:
    permit: Event
    task: object = None
    thread_task: object = None


def clipped(value, maximum):
    """Bound plain Telegram display in UTF-16, never split a surrogate pair."""
    source = str(value).encode('utf-8', errors='replace').decode('utf-8')
    result, units = [], 0
    for char in source:
        if ord(char) < 32 and char not in '\n\t':
            char = ' '
        width = 2 if ord(char) > 0xFFFF else 1
        if units + width > maximum:
            return ''.join(result) + '…'
        result.append(char)
        units += width
    return ''.join(result)


def _owner(update, context, owner_guard):
    try:
        if (context.application.bot_data.get(CLOSING_KEY)
                or context.application.bot_data.get('owner_stopping')
                or owner_guard() is not True or not owner_commands.ordinary_owner_message(update)):
            return None
        values = (update.effective_user.id, context.bot.id,
                  update.effective_chat.id, update.message.message_id)
        if not all(type(value) is int and 0 < value < 2**63 for value in values):
            return None
        return values[0]
    except Exception:
        return None


def _key(owner, pair):
    if (not isinstance(pair, tuple) or len(pair) != 2
            or not isinstance(pair[0], str) or not 0 < len(pair[0]) <= 512
            or type(pair[1]) is not int or not 0 < pair[1] < 2**63):
        raise ValueError('invalid_dialog_choice')
    return dialog_memory.DialogKey(owner, *pair)


def _pair(snapshot):
    return snapshot.key.connection_id, snapshot.key.chat_id


def _unavailable(text='Действие не подтверждено. Откройте раздел заново.'):
    return ControlPage('home', 'УПРАВЛЕНИЕ ДИАЛОГАМИ\n\n' + text)


def _runtime_changed(context, owner, key=None):
    runtime = context.application.bot_data.get('business_runtime')
    if runtime is not None:
        if key is None:
            runtime.dialog_changed(owner)
        else:
            runtime.dialog_changed(owner, key.connection_id, key.chat_id)


def _settings(options, notice=''):
    return ControlPage('settings',
                       'НАСТРОЙКИ ОТВЕТОВ\n\n' + notice
                       + f'Общая модель: {MODEL_LABELS[options.mode]}.\n\n'
                       'Действует только в личных чатах с людьми, где разрешены автоответы. '
                       'Личные AI-задачи и справка «🧠 Контекст» имеют отдельные настройки.',
                       (('Общая модель',), (BUSINESS_CONTEXT,)),
                       global_revision=options.revision)


def grok_ready(context):
    """Only an explicitly injected configuration predicate can enable xAI."""
    try:
        callback = context.application.bot_data.get(GROK_READY_KEY)
        return callable(callback) and callback() is True
    except Exception:
        return False


def _grok_status(snapshot):
    remaining = max(0, math.ceil(snapshot.grok_expires_at - time.time()))
    if snapshot.style not in GROK_LABELS or not remaining:
        return 'ВЫКЛЮЧЕН.' + (' Время режима истекло.' if snapshot.grok_expires_at else '')
    remaining = min(1200, remaining)
    return ('ВКЛЮЧЁН — ' + GROK_LABELS[snapshot.style]
            + f'. Осталось: {remaining // 60:02d}:{remaining % 60:02d}.')


def _dialog(snapshot, *, notice=''):
    selected = MODEL_LABELS[snapshot.mode]
    inherited = f' (общая: {MODEL_LABELS[snapshot.global_mode]})' if snapshot.mode == 'auto' else ''
    return ControlPage('dialog',
                       'ДИАЛОГ\n\n' + notice + clipped(snapshot.label, 160)
                       + f'\nОбычная модель: {selected}{inherited}.\nАвтоответы: '
                       + ('исключён.' if snapshot.excluded else 'разрешены настройкой.')
                       + '\nГрок: ' + _grok_status(snapshot),
                       (('Модель диалога',), ('Посмотреть память', 'Скачать TXT'),
                        ('Очистить память',), (DIALOG_CONTEXT,), (ui.BUTTON_GROK,),
                        ('Вернуть автоответы' if snapshot.excluded else 'Исключить из автоответов',)),
                       key=_pair(snapshot), revision=snapshot.revision,
                       global_revision=snapshot.global_revision, control_revision=snapshot.control_revision)


def _grok(snapshot, *, notice='', ready=False):
    return ControlPage('grok',
                       '🔥 ГРОК\n\n' + notice + clipped(snapshot.label, 160)
                       + '\nСтатус: ' + _grok_status(snapshot)
                       + ('\nGrok пока не подключён. Включение недоступно.' if not ready else '')
                       + '\nПровайдер режима: Grok (xAI).'
                       + '\nАвтоответы: ' + ('исключён.' if snapshot.excluded else 'разрешены настройкой.')
                       + '\n\nВыберите режим и подтвердите включение на 20 минут только для этого '
                       'собеседника. Чтение меню не продлевает время; таймер идёт и во время паузы владельца. '
                       'Нет искусственной задержки в 6 секунд: AI и сеть всё равно занимают время. '
                       'Пауза владельца 15 минут важнее режима Грок; исключение из автоответов сохраняется. '
                       'Другие диалоги и личные AI-задачи не изменяются. '
                       'Тон может быть спокойным, если нужно твоё личное решение, '
                       'человек просит прекратить грубость или находится в опасности.',
                       ((GROK_LABELS['mock'],), (GROK_LABELS['aggressive'],),
                        (GROK_LABELS['aggressive_mock'],), ('Выключить Грок',), (DIALOG_CONTEXT,)),
                       key=_pair(snapshot), revision=snapshot.revision,
                       global_revision=snapshot.global_revision, control_revision=snapshot.control_revision)


def _active_grok(snapshot, *, notice=''):
    return ControlPage('grok_active',
                       'АКТИВНЫЙ ГРОК\n\n' + notice + clipped(snapshot.label, 160)
                       + '\nСтатус: ' + _grok_status(snapshot)
                       + '\n\nЗдесь можно выключить режим, в том числе для скрытого диалога. '
                       'Архив, настройки автоответов и видимость списка сохранятся.',
                       (('Выключить Грок',),) if snapshot.style in GROK_LABELS else (),
                       key=_pair(snapshot), revision=snapshot.revision,
                       global_revision=snapshot.global_revision, control_revision=snapshot.control_revision)


def _models(snapshot=None, *, options=None):
    if snapshot is None:
        return ControlPage('global_model',
                           'ОБЩАЯ МОДЕЛЬ BUSINESS\n\nСейчас: ' + MODEL_LABELS[options.mode]
                           + '.\nАвто — выбор по объёму нового сообщения. Luna/Sol — закрепить модель. '
                           'Обе модели используют сохранённую память соответствующего диалога. '
                           'Это настройка будущих ответов; нажатие кнопки не вызывает AI.',
                           (('Автоматически',), ('Luna (экономнее)', 'Sol (дороже)')), global_revision=options.revision)
    return ControlPage('dialog_model',
                       'МОДЕЛЬ ДИАЛОГА\n\n' + clipped(snapshot.label, 160)
                       + '\nСейчас: ' + MODEL_LABELS[snapshot.mode]
                       + '.\nАвтоматически — наследовать общую модель. '
                       'Luna/Sol — закрепить модель только для этого диалога. '
                       'Обе модели используют одну и ту же память этого диалога.',
                       (('Автоматически',), ('Luna (экономнее)', 'Sol (дороже)')), key=_pair(snapshot),
                       revision=snapshot.revision, global_revision=snapshot.global_revision,
                       control_revision=snapshot.control_revision)


def _memory(snapshot):
    entries = tuple(snapshot.recent)[-5:]
    roles = {'human': 'Собеседник', 'owner': 'Вы', 'assistant': 'Бот'}
    excerpts = '\n\n'.join(f'{roles[entry.role]}: {entry.text}' for entry in entries)
    body = ('Сводка:\n' + snapshot.summary + '\n\nПоследние записи:\n' + excerpts)
    return ControlPage('dialog_memory',
                       'ПАМЯТЬ ДИАЛОГА\n\n' + clipped(snapshot.label, 120) + '\n\n'
                       + clipped(body, 2600)
                       + '\n\nЗдесь показан фрагмент сохранённой памяти. '
                       'TXT содержит доступные сохранённые записи; это не вся история Telegram.',
                       (('Скачать TXT', 'Очистить память'),), key=_pair(snapshot),
                       revision=snapshot.revision, global_revision=snapshot.global_revision,
                       control_revision=snapshot.control_revision)


def valid_context(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 800 or '\x00' in value:
        return False
    try:
        value.encode('utf-8')
    except UnicodeError:
        return False
    return True


def _business_context(*, options=None, snapshot=None, show=False, notice=''):
    personal = snapshot is not None
    context_text = snapshot.dialog_context if personal else options.general_context
    title = 'СПРАВКА СОБЕСЕДНИКА' if personal else 'ОБЩАЯ СПРАВКА ДЛЯ ОТВЕТОВ'
    scope = ('Используется в ответах только этому собеседнику вместе с общей справкой для ответов.'
             if personal else 'Используется в ответах людям во всех личных чатах с разрешёнными автоответами.')
    body = ('\n' + clipped(snapshot.label, 160) + '\nГрок: ' + _grok_status(snapshot) if personal else '')
    body += ('\n\n' + scope + '\nЭто отдельная справка: личный «🧠 Контекст» для AI-задач не изменяется. '
             'Лимит этой справки — 800 символов. Лучше 2–4 коротких факта: например, работа, цены и условия.\n'
             + CONTEXT_BUDGET)
    body += ('\n\nСохранено символов: ' + str(len(context_text)) + '.'
             if context_text else '\n\nСправка пока не задана.')
    if show and context_text:
        body += '\n\nСОХРАНЁННАЯ СПРАВКА\n' + context_text
    return ControlPage('dialog_context' if personal else 'business_context', title + '\n\n' + notice + body,
        (('Посмотреть', 'Изменить'), (CLEAR_CONTEXT,)),
        key=_pair(snapshot) if personal else None,
        revision=snapshot.revision if personal else None,
        global_revision=snapshot.global_revision if personal else options.revision,
        control_revision=snapshot.control_revision if personal else None)


def _username_prompt(notice=''):
    return ControlPage('await_grok_username', 'ГРОК ПО @ИМЕНИ\n\n' + notice
        + 'Отправьте точное @имя собеседника. Доступны только уже известные боту личные '
          'разрешённые Business-чаты с людьми. Поиск не загружает чужую историю Telegram. '
          'Для отмены нажмите «Назад».')


async def _connection_allowed(context, key, owner):
    try:
        async with asyncio.timeout(5):
            connection = await context.bot.get_business_connection(key.connection_id)
        return (connection.id == key.connection_id and connection.is_enabled is True
                and connection.user.id == owner and connection.user.is_bot is False)
    except Exception:
        return False


async def _drain(task):
    while task is not None and not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if task is not None and task.done():
        try:
            task.result()
        except BaseException:
            pass


async def stop_dialog_exports(application):
    application.bot_data[CLOSING_KEY] = True
    work = application.bot_data.get(EXPORT_KEY)
    if isinstance(work, ExportWork):
        work.permit.clear()
        if work.task is not None and not work.task.done():
            work.task.cancel()
        await _drain(work.task)


async def _export(update, context, store, snapshot, guard, work):
    try:
        if not guard() or not await _connection_allowed(context, snapshot.key, snapshot.key.owner_id):
            return None
        if not guard() or not store.is_current(snapshot, allow_excluded=True):
            return None
        database = Path(storage.DB_PATH).resolve()
        def connect():
            return sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=1)
        coroutine = asyncio.to_thread(build_dialog_export, snapshot, data_dir=database.parent,
                                      owner_guard=work.permit.is_set, connect=connect)
        try:
            work.thread_task = asyncio.create_task(coroutine, name='secretary-dialog-export-thread')
        except BaseException:
            coroutine.close()
            raise
        try:
            export = await asyncio.shield(work.thread_task)
        except BaseException:
            work.permit.clear()
            await _drain(work.thread_task)
            raise
        if (not guard() or not store.is_current(snapshot, allow_excluded=True)
                or not await _connection_allowed(context, snapshot.key, snapshot.key.owner_id)):
            return None
        if not guard() or not store.is_current(snapshot, allow_excluded=True):
            return None
        with export.open_verified() as file:
            async with asyncio.timeout(10):
                await context.bot.send_document(chat_id=snapshot.key.owner_id, document=file,
                                                filename='dialog.txt',
                                                caption='Сохранённые записи выбранного диалога.')
        if not guard() or not store.is_current(snapshot, allow_excluded=True):
            return None
        return _dialog(snapshot, notice='TXT отправлен и сохранён на сервере.\n\n')
    except asyncio.CancelledError:
        raise
    except Exception:
        return _dialog(snapshot, notice='Выгрузка не подтверждена. Автоматического повтора нет.\n\n') if guard() else None
    finally:
        work.permit.clear()


async def _export_worker(update, context, store, snapshot, guard, work):
    try:
        page = await _export(update, context, store, snapshot, guard, work)
        if page is not None and guard() and store.is_current(snapshot, allow_excluded=True):
            async with asyncio.timeout(10):
                await context.bot.send_message(chat_id=snapshot.key.owner_id,
                                               text=page.text, parse_mode=None)
    except asyncio.CancelledError:
        raise
    except Exception:
        print('Dialog export outcome unconfirmed; no automatic retry.')
    finally:
        work.permit.clear()
        await _drain(work.thread_task)


def _submit_export(update, context, store, snapshot):
    data = context.application.bot_data
    owner, bot_id = snapshot.key.owner_id, context.bot.id
    guard = lambda: (context.bot.id == bot_id
                     and _owner(update, context, lambda: True) == owner)
    if not guard() or data.get(EXPORT_KEY) is not None:
        return
    work = ExportWork(Event())
    work.permit.set()
    data[EXPORT_KEY] = work
    coroutine = _export_worker(update, context, store, snapshot, guard, work)
    try:
        work.task = asyncio.create_task(coroutine, name='secretary-dialog-export-worker')
    except BaseException as failure:
        coroutine.close()
        work.permit.clear()
        if data.get(EXPORT_KEY) is work:
            data.pop(EXPORT_KEY, None)
        if not isinstance(failure, Exception):
            raise
        print('Dialog export could not start; no automatic retry.')
        return
    def finished(task):
        work.permit.clear()
        if data.get(EXPORT_KEY) is work:
            data.pop(EXPORT_KEY, None)
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            print('Dialog export outcome unconfirmed; no automatic retry.')
    work.task.add_done_callback(finished)


async def perform_dialog_action(update, context, action, *, key=None, value=None, offset=0,
                                expected_revision=None, expected_global_revision=None,
                                expected_list_revision=None, expected_list_through=None,
                                expected_control_revision=None,
                                owner_guard=lambda: True):
    owner = _owner(update, context, owner_guard)
    if owner is None or await ui.check_owner(update) is not True:
        return None
    guard = lambda: _owner(update, context, owner_guard) == owner
    if not guard():
        return None
    store = context.application.bot_data.get(STORE_KEY)
    if store is None:
        return _unavailable('Раздел пока недоступен.')
    try:
        command = dialog_memory.OwnerCommand(context.bot.id, owner, update.effective_chat.id, update.message.message_id)
        if action in {'list', 'grok_list', 'grok_active_list', 'prepare_list_clear', 'clear_list', 'undo_list'}:
            if type(offset) is not int or not 0 <= offset <= 10000 or offset % PAGE_SIZE:
                return _unavailable()
            notice = ''
            if action == 'prepare_list_clear':
                view, _ = store.dialog_list_page(owner, limit=1)
                if (type(expected_list_revision) is not int or view.revision != expected_list_revision
                        or type(expected_list_through) is not int
                        or not view.hidden_through < expected_list_through <= view.through):
                    return _unavailable()
                return ControlPage('confirm_list_clear',
                    'ОЧИСТКА СПИСКА ДИАЛОГОВ\n\nСкрыть все диалоги, которые были в списке при его открытии? '
                    'Переписка, память, TXT, автоответы, активный Грок и паузы сохранятся. '
                    'Диалоги с новыми сообщениями останутся видимыми или вернутся в список. '
                    'Выбор собеседника в разделе Грок использует этот же список. '
                    'Включённые режимы можно выключить через «Активный Грок».\n\n'
                    'Подтвердите кнопкой «Да, очистить список».',
                    ((CONFIRM_LIST,),), list_revision=expected_list_revision,
                    list_through=expected_list_through) if guard() else None
            if action in {'clear_list', 'undo_list'}:
                expected_text = CONFIRM_LIST if action == 'clear_list' else UNDO_LIST
                if update.message.text != expected_text or not guard():
                    return _unavailable() if guard() else None
                applied = store.change_list_view(command, expected_revision=expected_list_revision,
                    through=expected_list_through if action == 'clear_list' else None,
                    undo=action == 'undo_list')
                notice = (('Список очищен. История и настройки сохранены.\n\n' if action == 'clear_list'
                           else 'Последняя очистка отменена.\n\n') if applied else
                          'Список не изменён: действие устарело. Проверьте текущий список.\n\n')
                offset = 0
            if not guard():
                return None
            active_only = action == 'grok_active_list'
            if active_only:
                view = None
                snapshots = store.active_grok_page(owner, limit=PAGE_SIZE + 1, offset=offset)
            else:
                view, snapshots = store.dialog_list_page(owner, limit=PAGE_SIZE + 1, offset=offset)
            choices, lines, rows = [], [], []
            for index, item in enumerate(snapshots[:PAGE_SIZE], 1):
                label = f'Диалог {index}'
                choices.append((label, _pair(item)))
                status = (' — Грок: ' + _grok_status(item)
                          if action == 'grok_list' or active_only else '')
                lines.append(f'{label}: {clipped(item.label, 100)}{status}')
                rows.append((label,))
            if offset:
                rows.append(('Предыдущие диалоги',))
            if len(snapshots) > PAGE_SIZE:
                rows.append(('Следующие диалоги',))
            if action not in {'grok_list', 'grok_active_list'}:
                if view.visible_count:
                    rows.append((CLEAR_LIST,))
            if action == 'grok_list':
                rows.append((ACTIVE_GROK,))
                rows.append((ENTER_USERNAME,))
            if active_only:
                mode = 'grok_active_dialogs'
                heading = 'АКТИВНЫЙ ГРОК\n\nВыберите собеседника, чтобы выключить его режим. Скрытые диалоги тоже доступны здесь.\n\n'
                empty = 'Сейчас нет действующих режимов Грок.'
            else:
                mode = 'grok_dialogs' if action == 'grok_list' else 'dialogs'
                heading = ('🔥 ГРОК\n\nВыберите собеседника для настройки режима.\n\n'
                           if action == 'grok_list' else 'ДИАЛОГИ\n\n')
                empty = ('Список пуст. Новый разговор или сообщение снова появится здесь.'
                         if view.hidden_through >= 0 else
                         'Пока нет зарегистрированных личных Business-диалогов с людьми.')
            page = ControlPage(mode, heading + notice
                               + ('\n'.join(lines) if lines else empty),
                               tuple(rows), choices=tuple(choices), offset=offset,
                               list_revision=view.revision if view is not None else None,
                               list_through=view.through if view is not None else None)
        elif action == 'find_grok_username':
            try:
                dialog_memory.normalize_username(value)
            except dialog_memory.DialogMemoryError:
                return _username_prompt('Нужно точное @имя: от 1 до 32 латинских букв, цифр '
                                        'или знаков подчёркивания; без ссылки и пробелов.\n\n')
            matches = store.find_dialogs_by_username(owner, value, limit=PAGE_SIZE + 1)
            if not guard():
                return None
            if not matches:
                return _username_prompt('Совпадений нет. Проверьте @имя; человек должен сначала '
                    'появиться в известном разрешённом личном Business-чате.\n\n')
            if len(matches) > PAGE_SIZE:
                return _username_prompt('Совпадений слишком много. Выберите нужный диалог в общем списке.\n\n')
            choices, rows, lines = [], [], []
            for index, snapshot in enumerate(matches, 1):
                label = f'Диалог {index}'
                choices.append((label, _pair(snapshot)))
                rows.append((label,))
                lines.append(f'{label}: {clipped(snapshot.label, 100)} — подключение {index}; '
                             + 'Грок: ' + _grok_status(snapshot))
            page = ControlPage('grok_matches', 'ГРОК: ИЗВЕСТНЫЕ СОВПАДЕНИЯ\n\n'
                'Выберите конкретный диалог и подключение. Это ещё не включает Grok.\n\n'
                + '\n'.join(lines), tuple(rows), choices=tuple(choices))
        elif action in {'settings', 'global_model', 'set_global_model', 'business_context',
                        'show_business_context', 'set_business_context', 'clear_business_context'}:
            notice = ''
            if action in {'set_global_model', 'set_business_context', 'clear_business_context'}:
                if action == 'set_global_model' and value in MODEL_LABELS:
                    changes = {'mode': value}
                elif action == 'set_business_context' and valid_context(value):
                    changes = {'context_text': value}
                elif action == 'clear_business_context' and update.message.text == CONFIRM_CONTEXT:
                    changes = {'context_text': ''}
                else:
                    return _unavailable()
                if not guard():
                    return None
                applied = store.mutate_options(command, expected_revision=expected_global_revision, **changes)
                if applied:
                    _runtime_changed(context, owner)
                notice = ('Настройка сохранена.\n\n' if applied else
                          'Настройка не изменена: устаревшее или повторное действие. Проверьте текущее значение.\n\n')
            if not guard():
                return None
            options = store.get_options(owner)
            if action.endswith('business_context'):
                page = _business_context(options=options, show=action == 'show_business_context', notice=notice)
            else:
                page = _models(options=options) if action == 'global_model' else _settings(options, notice)
        else:
            selected = _key(owner, key)
            snapshot = store.snapshot(selected)
            if snapshot is None or not guard():
                return _unavailable() if guard() else None
            notice = ''
            if action in {'set_model', 'set_excluded', 'clear_memory', 'set_style', 'stop_grok',
                          'set_dialog_context', 'clear_dialog_context'}:
                if action == 'stop_grok' and update.message.text == 'Выключить Грок':
                    changes = {'style': 'normal'}
                elif action == 'set_model' and value in MODEL_LABELS:
                    changes = {'mode': value}
                elif action == 'set_excluded' and type(value) is bool:
                    changes = {'excluded': value}
                elif action == 'clear_memory' and update.message.text == 'Да, очистить память':
                    changes = {'clear_memory': True}
                elif action == 'set_dialog_context' and valid_context(value):
                    changes = {'context_text': value}
                elif action == 'clear_dialog_context' and update.message.text == CONFIRM_CONTEXT:
                    changes = {'context_text': ''}
                elif (action == 'set_style' and isinstance(value, str)
                      and (value == 'normal' or (value in GROK_LABELS
                           and update.message.text == GROK_CONFIRM))):
                    if value != 'normal' and not grok_ready(context):
                        return _grok(snapshot, notice='Изменение не выполнено.\n\n') if guard() else None
                    changes = {'style': value}
                else:
                    return _unavailable()
                if not guard():
                    return None
                # Reading data is a different revision from changing controls.
                # A memory clear still requires its original data snapshot too.
                data_revision = (expected_revision if action == 'clear_memory'
                                 or expected_control_revision is None else None)
                applied = store.mutate_dialog(selected, command, expected_revision=data_revision,
                                              expected_control_revision=expected_control_revision,
                                              expected_global_revision=expected_global_revision, **changes)
                if applied:
                    _runtime_changed(context, owner, selected)
                if not guard():
                    return None
                snapshot = store.snapshot(selected)
                if snapshot is None:
                    return _unavailable()
                notice = ('Изменение сохранено.\n\n' if applied else
                          'Ничего не изменено: устаревшее или повторное действие. Проверьте текущее значение.\n\n')
            if action in {'grok_active', 'stop_grok'}:
                page = _active_grok(snapshot, notice=notice)
            elif action == 'memory':
                page = _memory(snapshot)
            elif action in {'dialog_context', 'show_dialog_context', 'set_dialog_context', 'clear_dialog_context'}:
                page = _business_context(snapshot=snapshot, show=action == 'show_dialog_context', notice=notice)
            elif action in {'grok', 'set_style'}:
                page = _grok(snapshot, notice=notice, ready=grok_ready(context))
            elif action == 'model':
                page = _models(snapshot)
            elif action == 'export':
                snapshot = store.export_snapshot(selected)
                if snapshot is None or not guard():
                    return None
                _submit_export(update, context, store, snapshot)
                return None  # No Telegram/file await in the update-queue handler.
            elif action in {'dialog', 'set_model', 'set_excluded', 'clear_memory'}:
                page = _dialog(snapshot, notice=notice)
            else:
                return _unavailable()
        return page if guard() else None
    except Exception:
        return _unavailable() if guard() else None
