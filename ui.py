import asyncio
from contextlib import closing
from dataclasses import dataclass, field
import os
import sqlite3
from time import monotonic
from urllib.parse import urlsplit

import media_archive
import secretary_control
import storage

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
    MenuButtonCommands,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ContextTypes,
)

from storage import (
    get_setting,
    get_unsummarized_messages,
)


MOSCOW = ZoneInfo("Europe/Moscow")


BUTTON_STATUS = "📊 Статус"
BUTTON_TEST = "🧪 Тест уведомления"
BUTTON_SUMMARY = "📋 Сводка сейчас"
BUTTON_HELP = "ℹ️ Помощь"
BUTTON_AI = "🤖 AI-задача"
BUTTON_CONTEXT = "🧠 Контекст"
BUTTON_SUMMARIES = "📋 Сводки"
BUTTON_NOTIFICATIONS = "🔔 Уведомления"
BUTTON_DIALOGS = "💬 Диалоги"
BUTTON_CONTACTS = "👥 Контакты"
BUTTON_DRAFTS = "📝 Черновики"
BUTTON_SETTINGS = "⚙️ Настройки"
BUTTON_GROK = "🔥 Грок"
BUTTON_CALENDAR = "📅 Календарь"
BUTTON_MAIL = "✉️ Почта"
BUTTON_BACK = "Назад"
BUTTON_HOME = "Главное меню"
BUTTON_CANCEL = "Отмена"
BUTTON_OPEN_MENU = "☰ Открыть меню"
BUTTON_COLLAPSE_MENU = "Свернуть меню"
BUTTON_PAUSE = '⏸ Приостановить'
BUTTON_RESUME = '▶️ Включить секретаря'
BUTTON_MINIAPP = 'Открыть приложение'


def menu_keyboard(rows, *, placeholder="Выберите действие", navigation=True):
    return ReplyKeyboardMarkup(
        keyboard=[*rows, *([[BUTTON_BACK, BUTTON_HOME]] if navigation else []),
                  [BUTTON_PAUSE],
                  [BUTTON_COLLAPSE_MENU]],
        resize_keyboard=True, is_persistent=True, input_field_placeholder=placeholder,
        one_time_keyboard=False,
    )


MAIN_KEYBOARD = menu_keyboard([[BUTTON_AI, BUTTON_CONTEXT],
     [BUTTON_SUMMARIES, BUTTON_NOTIFICATIONS],
     [BUTTON_DIALOGS, BUTTON_CONTACTS],
     [BUTTON_DRAFTS],
     [BUTTON_SETTINGS, BUTTON_GROK],
     [BUTTON_CALENDAR, BUTTON_MAIL],
     [BUTTON_STATUS, BUTTON_HELP]],
        navigation=False)


def fresh_menu_keyboard(keyboard):
    control = BUTTON_PAUSE if secretary_control.enabled() else BUTTON_RESUME
    return ReplyKeyboardMarkup(
        [[control if button.text in {BUTTON_PAUSE, BUTTON_RESUME} else button for button in row]
        for row in keyboard.keyboard], resize_keyboard=keyboard.resize_keyboard,
        is_persistent=keyboard.is_persistent, one_time_keyboard=False,
        input_field_placeholder=keyboard.input_field_placeholder)


def miniapp_url():
    """Only a deployment-configured HTTPS address can become a Telegram launcher."""
    value = os.getenv('SECRETARY_MINIAPP_URL', '')
    if not isinstance(value, str) or not 0 < len(value) <= 2048 or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
                or parsed.fragment or parsed.query or parsed.port not in {None, 443}
                or parsed.hostname in {'localhost', '127.0.0.1', '::1'}):
            return None
    except ValueError:
        return None
    return value


def main_keyboard():
    keyboard = fresh_menu_keyboard(MAIN_KEYBOARD)
    url = miniapp_url()
    if url is None:
        return keyboard
    return ReplyKeyboardMarkup(
        [[BUTTON_MINIAPP], *keyboard.keyboard],
        resize_keyboard=True, is_persistent=True, one_time_keyboard=False,
        input_field_placeholder=keyboard.input_field_placeholder)


def miniapp_launch_keyboard():
    url = miniapp_url()
    if url is None:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton(BUTTON_MINIAPP, web_app=WebAppInfo(url))]])


def accent_menu_text(text):
    """Accent fixed UI headings only; mail, context and other user data stay unchanged."""
    headings = {
        'ГЛАВНОЕ МЕНЮ': '☰ Главное меню', 'AI-ЗАДАЧА': '🤖 AI-задача',
        'КОНТЕКСТ': '🧠 Контекст', 'ИЗМЕНЕНИЕ КОНТЕКСТА': '🧠 Изменение контекста',
        'УДАЛЕНИЕ КОНТЕКСТА': '🧠 Удаление контекста', 'СВОДКИ': '📋 Сводки',
        'РАСПИСАНИЕ СВОДОК': '🕒 Расписание сводок', 'УВЕДОМЛЕНИЯ': '🔔 Уведомления',
        'ОЧИСТКА ПАМЯТИ': '🧠 Очистка памяти', 'ГРОК: ПОДТВЕРЖДЕНИЕ': '🔥 Грок: подтверждение',
        'ИЗМЕНЕНИЕ СПРАВКИ ДЛЯ ОТВЕТОВ': '🧠 Изменение справки для ответов',
        'ОЧИСТКА СПРАВКИ ДЛЯ ОТВЕТОВ': '🧠 Очистка справки для ответов',
    }
    first, separator, rest = text.partition('\n\n')
    return headings.get(first, first) + separator + rest


def collapsed_keyboard():
    return fresh_menu_keyboard(COLLAPSED_KEYBOARD)


# Compatibility for old command imports. Menu routes always request fresh state.
COLLAPSED_KEYBOARD = ReplyKeyboardMarkup(
    [[BUTTON_OPEN_MENU], [BUTTON_PAUSE]], resize_keyboard=True, is_persistent=True,
    one_time_keyboard=False, input_field_placeholder="Откройте меню для выбора действия")
MENU_DISPLAY_KEY = 'owner_menu_display'
MENU_CARRIER_KEY = 'owner_menu_keyboard_carrier'
MENU_SEND_LOCK_KEY = 'owner_menu_send_lock'
MENU_MESSAGE_LIMIT = 8
MENU_DELETE_SECONDS = 2


@dataclass(eq=False, slots=True)
class MenuDisplay:
    identity: tuple
    source_message_id: int
    message_ids: list = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class MenuCarrier:
    identity: tuple
    message_id: int


def _menu_identity(update, context):
    owner = _ordinary_control_owner(update)
    if owner is None and getattr(getattr(update, 'message', None), 'voice', None) is not None:
        # Display authorization only. Voice can never enter authorize_control or
        # execute a command; its separate handler admits only a current draft.
        from owner_calendar_voice import voice_identity
        saved = get_setting('owner_user_id')
        owner_id = int(saved) if isinstance(saved, str) and saved.isascii() and saved.isdigit() else None
        identity = voice_identity(update, owner_id=owner_id, bot_id=context.bot.id)
        owner = identity[0] if identity else None
    if owner is None or context.application.bot_data.get('owner_stopping'):
        return None
    values = owner, context.bot.id, update.effective_chat.id, update.message.message_id
    return values if all(type(value) is int and 0 < value < 2**63 for value in values) else None


def _display_allowed(application, display, bot):
    try:
        return (isinstance(display, MenuDisplay) and not application.bot_data.get('owner_stopping')
                and get_setting('owner_user_id') == str(display.identity[0])
                and display.identity[0] == display.identity[2] and bot.id == display.identity[1])
    except Exception:
        return False


async def _delete_menu_messages(application, display, bot, message_ids):
    # Only IDs explicitly recorded by this UI; never scan a chat or retry failures.
    try:
        async with asyncio.timeout(MENU_DELETE_SECONDS):
            for message_id in tuple(dict.fromkeys(message_ids))[:MENU_MESSAGE_LIMIT]:
                if not _display_allowed(application, display, bot):
                    return
                carrier = application.bot_data.get(MENU_CARRIER_KEY)
                if (isinstance(carrier, MenuCarrier) and carrier.identity == display.identity
                        and carrier.message_id == message_id):
                    continue  # Keep the keyboard until a replacement has actually arrived.
                try:
                    await bot.delete_message(chat_id=display.identity[2], message_id=message_id,
                                             read_timeout=1, write_timeout=1,
                                             connect_timeout=1, pool_timeout=1)
                except Exception:
                    pass
    except TimeoutError:
        pass


async def begin_menu_display(update, context, *, delete_command=False):
    identity = _menu_identity(update, context)
    if identity is None:
        return None
    application = context.application
    old = application.bot_data.get(MENU_DISPLAY_KEY)
    if (isinstance(old, MenuDisplay) and old.identity == identity[:3]
            and old.source_message_id > identity[3]):
        return None  # A delayed command callback cannot replace or erase a newer screen.
    if isinstance(old, MenuDisplay) and (*old.identity, old.source_message_id) == identity:
        return old
    display = MenuDisplay(identity[:3], identity[3])
    application.bot_data[MENU_DISPLAY_KEY] = display
    if isinstance(old, MenuDisplay) and old.identity == display.identity:
        previous, old.message_ids = old.message_ids, []
        await _delete_menu_messages(application, old, context.bot, previous)
    if delete_command:
        await _delete_menu_messages(application, display, context.bot, [display.source_message_id])
    return display


def current_menu_display(update, context):
    identity = _menu_identity(update, context)
    display = context.application.bot_data.get(MENU_DISPLAY_KEY)
    return display if (identity and isinstance(display, MenuDisplay)
                       and (*display.identity, display.source_message_id) == identity) else None


async def _remember_menu_message(application, display, bot, message, *, ephemeral=False, keyboard=False):
    if (not isinstance(message, Message) or type(message.message_id) is not int
            or not 0 < message.message_id < 2**63 or message.chat.type != 'private'
            or message.chat.id != display.identity[2] or message.from_user is None
            or message.from_user.id != display.identity[1] or message.from_user.is_bot is not True
            or message.business_connection_id is not None):
        return
    if keyboard and application.bot_data.get(MENU_DISPLAY_KEY) is display:
        previous = application.bot_data.get(MENU_CARRIER_KEY)
        application.bot_data[MENU_CARRIER_KEY] = MenuCarrier(display.identity, message.message_id)
        if (isinstance(previous, MenuCarrier) and previous.identity == display.identity
                and previous.message_id != message.message_id):
            await _delete_menu_messages(application, display, bot, [previous.message_id])
    if (ephemeral or application.bot_data.get(MENU_DISPLAY_KEY) is not display
            or len(display.message_ids) >= MENU_MESSAGE_LIMIT):
        await _delete_menu_messages(application, display, bot, [message.message_id])
    else:
        display.message_ids.append(message.message_id)


async def menu_reply(update, context, text, *, ephemeral=False, **kwargs):
    display = current_menu_display(update, context)
    if display is None:
        display = await begin_menu_display(update, context)
    if (display is None or not _display_allowed(context.application, display, context.bot)
            or context.application.bot_data.get(MENU_DISPLAY_KEY) is not display):
        return False
    keyboard = isinstance(kwargs.get('reply_markup'), ReplyKeyboardMarkup)
    if keyboard:
        kwargs['reply_markup'] = fresh_menu_keyboard(kwargs['reply_markup'])
        ephemeral = False
    lock = context.application.bot_data.setdefault(MENU_SEND_LOCK_KEY, asyncio.Lock())
    async with asyncio.timeout(10), lock:
        if (context.application.bot_data.get(MENU_DISPLAY_KEY) is not display
                or not _display_allowed(context.application, display, context.bot)):
            return False
        message = await update.effective_message.reply_text(text, **kwargs)
        await _remember_menu_message(context.application, display, context.bot, message,
                                     ephemeral=ephemeral, keyboard=keyboard)
    return context.application.bot_data.get(MENU_DISPLAY_KEY) is display


async def send_menu_text(application, display, text):
    """A queued context part belongs to its original screen, including after await."""
    if (application.bot_data.get(MENU_DISPLAY_KEY) is not display
            or not _display_allowed(application, display, application.bot)):
        return False
    message = await application.bot.send_message(chat_id=display.identity[2], text=text, parse_mode=None,
                                                 link_preview_options=LinkPreviewOptions(is_disabled=True))
    await _remember_menu_message(application, display, application.bot, message)
    return application.bot_data.get(MENU_DISPLAY_KEY) is display


async def check_owner(update: Update) -> bool:
    """Only original owner-private commands; untrusted traffic stays silent."""
    return _ordinary_control_owner(update) is not None


def _ordinary_control_owner(update: Update):
    # UI owns its read-only gate; importing owner_commands here would introduce
    # a reverse dependency because that handler already imports ui.check_owner.
    try:
        saved = get_setting('owner_user_id')
        if (not isinstance(saved, str) or not 0 < len(saved) <= 20
                or not saved.isascii() or not saved.isdigit() or int(saved) <= 0):
            return None
        owner = int(saved)
        message, user, chat = update.message, update.effective_user, update.effective_chat
        if (message is None or message is not update.effective_message
                or message.business_connection_id is not None or message.sender_business_bot is not None
                or user is None or user.is_bot is not False or type(user.id) is not int
                or chat is None or chat.type != 'private' or type(chat.id) is not int
                or user.id != owner or chat.id != owner or not isinstance(message.text, str)):
            return None
        return owner
    except (AttributeError, TypeError, ValueError, sqlite3.Error):
        return None


async def authorize_control(update: Update) -> bool:
    owner = _ordinary_control_owner(update)
    if owner is None:
        return False
    if await check_owner(update) is not True:
        return False
    return _ordinary_control_owner(update) == owner


async def show_menu(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """
    Показывает основную клавиатуру.
    """

    if not await authorize_control(update):
        return

    await begin_menu_display(update, context, delete_command=True)
    await menu_reply(update, context,
        "<b>☰ Главное меню</b>\n\n"
        "Выберите кнопку ниже. Для личной задачи нажмите «🤖 AI-задача», "
        "затем отправьте текст обычным сообщением.",
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(), ephemeral=True,
    )


def _status_database():
    """Read only counts and two nonsecret settings; never create a missing DB."""
    unavailable = ("проверка недоступна", "недоступно", "настройка недоступна", "настройка недоступна")
    try:
        database = Path(storage.DB_PATH).resolve()
        if not database.is_file():
            return ("не найдена", "недоступно", "настройка недоступна", "настройка недоступна")
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0.25)) as db:
            deadline = monotonic() + 0.25
            db.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            settings = dict(db.execute("SELECT key, value FROM settings "
                                       "WHERE key IN ('notification_chat_id', 'auto_reply_enabled')"))
            pending = db.execute("SELECT COUNT(*) FROM messages WHERE summarized = 0").fetchone()[0]
        notification = "настроен" if settings.get("notification_chat_id") else "не настроен"
        # Match BusinessRuntime._allowed exactly; do not invent different casing rules.
        enabled = settings.get("auto_reply_enabled") not in {"0", "false", "off"}
        auto_reply = "настроено: включены" if enabled else "настроено: выключены"
        return "доступна", str(pending), notification, auto_reply
    except (OSError, sqlite3.Error, ValueError):
        return unavailable


def _status_media_count():
    """Flat bounded metadata scan; no media reads, recursion or followed file links."""
    count = 0
    try:
        with os.scandir(media_archive.MEDIA_DIR) as entries:
            for index, entry in enumerate(entries):
                if index >= 1000:
                    return f"не менее {count} (проверка ограничена)"
                if entry.is_file(follow_symlinks=False):
                    count += 1
        return str(count)
    except FileNotFoundError:
        return "0"
    except OSError:
        return "проверка недоступна"


def _status_feature_flag(name):
    value = os.getenv(name, "0")
    return {"0": "настроено: выключено", "1": "настроено: включено"}.get(value, "ошибка настройки")


async def status_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """Show configured state and bounded local counts; no provider or network probe."""
    if not await authorize_control(update):
        return
    database_status, pending_text, notification_status, auto_reply = _status_database()
    important = "настроены" if notification_status == "настроен" else "настройка не подтверждена"
    media_count = _status_media_count()
    owner_ask = _status_feature_flag("SECRETARY_OWNER_ASK_ENABLED")
    voice = _status_feature_flag("SECRETARY_VOICE_ENABLED")
    now = datetime.now(MOSCOW)
    status_text = (
        "<b>📊 Статус секретаря</b>\n\n"
        "<b>Процесс бота:</b> отвечает\n"
        f"<b>Чат уведомлений:</b> {notification_status}\n"
        f"<b>База данных:</b> {database_status}\n"
        f"<b>Сообщений до сводки:</b> {pending_text}\n"
        f"<b>Сохранённых медиафайлов:</b> {media_count}\n\n"
        f"<b>Автоответы:</b> {auto_reply}\n"
        f"<b>Важные уведомления:</b> {important}\n"
        f"<b>Личные AI-задачи:</b> {owner_ask}\n"
        f"<b>Распознавание голосовых:</b> {voice}\n"
        "<b>Контроль изменений:</b> настроен\n"
        "<b>Контроль удалений:</b> настроен\n\n"
        "<b>Сводки (настроено):</b>\n06:00 · 15:00 · 21:00\n\n"
        "Это настройки. Приём Business-сообщений здесь не проверяется.\n\n"
        f"<b>Московское время:</b> {now.strftime('%d.%m.%Y %H:%M:%S')}"
    )
    await menu_reply(update, context, status_text, parse_mode=ParseMode.HTML)


async def help_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
):
    """
    Показывает описание кнопок и команд.
    """

    if not await authorize_control(update):
        return

    help_text = (
        "<b>ℹ️ Помощь по кнопкам</b>\n\n"
        "Кнопки управления предназначены только для владельца в этом личном чате.\n\n"
        "<b>☰ Открыть меню</b> разворачивает панель. <b>Свернуть меню</b> оставляет "
        "стартовую кнопку и аварийную паузу, прекращая ожидание ввода. "
        "Маленькая кнопка меню Telegram рядом с полем ввода содержит «Открыть панель управления».\n\n"
        "<b>🤖 AI-задача</b> — нажмите кнопку и отправьте задачу обычным текстом, "
        "до 3500 символов. Ответ придёт в этот личный чат.\n"
        "<b>🧠 Контекст</b> — посмотреть, изменить или удалить явно заданную справку "
        "для ваших задач. До 3000 символов; удаление требует подтверждения.\n"
        "<b>📋 Сводки</b> — создать сводку сейчас или посмотреть расписание.\n"
        "<b>🔔 Уведомления</b> — подключить этот чат и проверить уведомление.\n"
        "<b>💬 Диалоги</b> — выбрать известный личный Business-диалог: модель, память, "
        "текстовая выгрузка и исключение из автоответов.\n"
        "<b>👥 Контакты</b> — выбрать людей через Telegram и добавить их в справочник. "
        "Категории и доступ к информации настраиваются отдельно в приложении.\n"
        "<b>⚙️ Настройки</b> — общая модель Business-ответов. "
        "Настройки личных AI-задач не изменяются.\n"
        "<b>📅 Календарь</b> — события на ближайшую неделю, предложения встреч и новая запись. "
        "Нажмите номер события, чтобы открыть детали. Сведения можно продиктовать; "
        "запись выполняется только после отдельного подтверждения.\n"
        "<b>✉️ Почта</b> — последние доступные письма Gmail и подключённых пересылкой ящиков. "
        "В карточке письма кнопка «Сделать сводку» передаст его текст AI; "
        "обычный просмотр не запускает AI.\n"
        "<b>🔥 Грок</b> — выбрать собеседника и один из трёх режимов: Насмешка, Агрессия "
        "или Агрессия+насмешка. После подтверждения Grok (xAI) включается на 20 минут "
        "только для этого человека. В меню видны режим, остаток времени и выключение. "
        "Без подключения Grok включение недоступно. Чтение меню не продлевает время. "
        "Нет искусственной задержки в 6 секунд; AI и сеть занимают время. "
        "После вашей реплики пауза 15 минут важнее Грок; исключения сохраняются.\n"
        "<b>📊 Статус</b> — посмотреть настройки и состояние бота.\n\n"
        "<b>Назад</b> возвращает к предыдущему разделу и отменяет текущий ввод. "
        "<b>Главное меню</b> тоже прекращает ожидание текста. "
        "Ожидание ввода также заканчивается через 10 минут.\n\n"
        "Голосовые Business-сообщения, важные уведомления, сохранение изменений "
        "и удалений работают по текущим настройкам; их состояние видно в «📊 Статус».\n\n"
        "Сводка отмечает включённые сообщения обработанными после успешной отправки "
        "всех частей. Старые команды продолжают работать. "
        "Память Business-диалогов отделена от вашей личной справки «🧠 Контекст». "
        "Загрузка документов для AI-задач не включена."
    )

    await menu_reply(update, context,
        help_text,
        parse_mode=ParseMode.HTML,
    )


async def register_commands(
    application: Application,
):
    """
    Регистрирует стандартное меню команд Telegram.
    """

    commands = [
        BotCommand(
            "start",
            "Активировать AI помощника",
        ),
        BotCommand(
            "menu",
            "Открыть панель управления",
        ),
        BotCommand(
            "contacts",
            "Добавить людей через Telegram",
        ),
        BotCommand("drafts", "Посмотреть и отправить черновики"),
        BotCommand(
            "status",
            "Проверить состояние системы",
        ),
        BotCommand(
            "testnotify",
            "Проверить уведомления",
        ),
        BotCommand(
            "summary",
            "Создать сводку сейчас",
        ),
        BotCommand(
            "ask",
            "Личная AI-задача владельца",
        ),
        BotCommand(
            "context",
            "Контекст для личных задач",
        ),
        BotCommand(
            "help",
            "Помощь по кнопкам",
        ),
    ]

    await application.bot.set_my_commands(
        commands
    )
    # Keep native chat commands alongside the independently configured Main
    # Mini App in the bot profile and the app launcher in our expanded menu.
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    owner = get_setting('owner_user_id')
    if (isinstance(owner, str) and owner.isascii() and owner.isdigit()
            and 0 < len(owner) <= 20 and 0 < int(owner) < 2**63):
        # A historical per-chat Web App override would otherwise hide commands
        # even after the bot-wide default above has been restored.
        await application.bot.set_chat_menu_button(chat_id=int(owner), menu_button=MenuButtonCommands())
