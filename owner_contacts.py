"""Private-owner Telegram contact selection; metadata only, never message a contact."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import math
import re
import secrets
import sqlite3
import time

import storage


CONTACTS_BUTTON = '👥 Контакты'
PICKER_TTL = 600
MAX_REQUESTS_PER_HOUR = 30
_TOKEN = re.compile(r'[A-Za-z0-9_-]{24}')
_CONTACT_ID = re.compile(r'[0-9a-f]{32}')


class ContactSelectionError(ValueError):
    pass


# Public Mini App adapter name; all diagnostics are fixed codes without PII.
ContactPickerError = ContactSelectionError


@dataclass(frozen=True, slots=True)
class PickerRequest:
    token: str
    request_id: int
    target_contact_id: str | None
    expires_at: float


def _positive(value):
    return type(value) is int and 0 < value < 2**63


class OwnerContactRequests:
    def __init__(self, connect=None, *, clock=time.time, directory_factory=None):
        self.connect = connect or (lambda: sqlite3.connect(storage.DB_PATH, timeout=1))
        self.clock = clock
        if directory_factory is None:
            from contact_directory import ContactDirectory
            directory_factory = ContactDirectory
        self.directory_factory = directory_factory

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS owner_contact_requests (
                token TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
                target_contact_id TEXT, created_at REAL NOT NULL, expires_at REAL NOT NULL,
                bot_id INTEGER, request_id INTEGER, source_message_id INTEGER,
                consumed_at REAL, selection_message_id INTEGER,
                UNIQUE(owner_id,bot_id,source_message_id), UNIQUE(owner_id,bot_id,request_id))''')

    def owner_setting(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            return row[0] if row else None

    @staticmethod
    def _owner(db, owner_id):
        if not _positive(owner_id):
            raise ContactSelectionError('invalid_owner')
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if row is None or row[0] != str(owner_id):
            raise ContactSelectionError('owner_changed')

    def _now(self):
        value = self.clock()
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ContactSelectionError('invalid_clock')
        return float(value)

    def _capacity(self, db, owner_id, now):
        # New command admission checks Telegram date, so one-day-old request
        # metadata can be removed without making a stale update actionable.
        db.execute('DELETE FROM owner_contact_requests WHERE owner_id=? AND expires_at<?',
                   (owner_id, now - 86400))
        count = db.execute('''SELECT COUNT(*) FROM owner_contact_requests
            WHERE owner_id=? AND created_at>?''', (owner_id, now - 3600)).fetchone()[0]
        if count >= MAX_REQUESTS_PER_HOUR:
            raise ContactSelectionError('request_limit')

    def issue_link_token(self, owner_id, target_contact_id):
        """Call only from the authenticated owner action for the exact visible card."""
        if not isinstance(target_contact_id, str) or not _CONTACT_ID.fullmatch(target_contact_id):
            raise ContactSelectionError('invalid_target')
        # This read validates the card, never resolves a display name or username.
        self.directory_factory(connect=self.connect).get(owner_id, target_contact_id)
        now, token = self._now(), secrets.token_urlsafe(18)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, owner_id)
            self._capacity(db, owner_id, now)
            db.execute('''INSERT INTO owner_contact_requests
                (token,owner_id,target_contact_id,created_at,expires_at) VALUES(?,?,?,?,?)''',
                (token, owner_id, target_contact_id, now, now + PICKER_TTL))
        return token

    def activate(self, owner_id, bot_id, message_id, *, token=None):
        if not _positive(bot_id) or not _positive(message_id):
            raise ContactSelectionError('invalid_identity')
        if token is not None and (not isinstance(token, str) or not _TOKEN.fullmatch(token)):
            raise ContactSelectionError('invalid_token')
        now = self._now()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, owner_id)
            if db.execute('''SELECT 1 FROM owner_contact_requests
                    WHERE owner_id=? AND bot_id=?
                    AND MAX(source_message_id,COALESCE(selection_message_id,0))>=?''',
                    (owner_id, bot_id, message_id)).fetchone():
                raise ContactSelectionError('duplicate_request')
            if token is None:
                self._capacity(db, owner_id, now)
                token, target, expires = secrets.token_urlsafe(18), None, now + PICKER_TTL
                db.execute('''INSERT INTO owner_contact_requests
                    (token,owner_id,created_at,expires_at) VALUES(?,?,?,?)''',
                    (token, owner_id, now, expires))
            else:
                row = db.execute('''SELECT target_contact_id,expires_at,request_id,consumed_at
                    FROM owner_contact_requests WHERE token=? AND owner_id=?''', (token, owner_id)).fetchone()
                if row is None or row[1] <= now or row[2] is not None or row[3] is not None:
                    raise ContactSelectionError('expired_request')
                target, expires = row[:2]
            request_id = secrets.randbelow(2**31 - 1) + 1
            db.execute('''UPDATE owner_contact_requests
                SET bot_id=?,request_id=?,source_message_id=? WHERE token=? AND owner_id=?''',
                (bot_id, request_id, message_id, token, owner_id))
            db.execute('''UPDATE owner_contact_requests SET consumed_at=?
                WHERE owner_id=? AND bot_id=? AND token<>? AND consumed_at IS NULL
                AND source_message_id<?''', (now, owner_id, bot_id, token, message_id))
            return PickerRequest(token, request_id, target, expires)

    def consume(self, owner_id, bot_id, message_id, request_id, users):
        if (not _positive(bot_id) or not _positive(message_id) or type(request_id) is not int
                or not 0 < request_id < 2**31 or not isinstance(users, (list, tuple))
                or not 1 <= len(users) <= 10):
            raise ContactSelectionError('invalid_selection')
        ids = [item.get('user_id') if isinstance(item, dict) else None for item in users]
        if any(not _positive(value) or value == owner_id for value in ids) or len(set(ids)) != len(ids):
            raise ContactSelectionError('invalid_selection')
        now = self._now()
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, owner_id)
            row = db.execute('''SELECT token,target_contact_id,expires_at,consumed_at,source_message_id
                FROM owner_contact_requests WHERE owner_id=? AND bot_id=? AND request_id=?''',
                (owner_id, bot_id, request_id)).fetchone()
            if row is None or row[2] <= now or row[3] is not None or message_id <= row[4]:
                raise ContactSelectionError('expired_request')
            if row[1] is not None and len(users) != 1:
                raise ContactSelectionError('one_user_required')
            from contact_directory import ContactDirectoryError
            db.execute('SAVEPOINT contact_selection')
            try:
                result = self.directory_factory.accept_telegram_selection(
                    db, owner_id, users, target_contact_id=row[1])
            except ContactDirectoryError as error:
                if str(error) != 'contact_merge_conflict':
                    raise
                # Preserve both cards and consume this selection once. Replayed
                # updates cannot repeat either the merge or its owner notice.
                db.execute('ROLLBACK TO contact_selection')
                result = {'contact_ids': (), 'merged': False, 'conflict': 'confirmed_name'}
            db.execute('RELEASE contact_selection')
            db.execute('''UPDATE owner_contact_requests SET consumed_at=?,selection_message_id=?
                WHERE token=? AND owner_id=?''', (now, message_id, row[0], owner_id))
            return result

    def cancel(self, owner_id, bot_id, message_id):
        if not _positive(bot_id) or not _positive(message_id):
            raise ContactSelectionError('invalid_identity')
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self._owner(db, owner_id)
            db.execute('''UPDATE owner_contact_requests SET consumed_at=?,selection_message_id=?
                WHERE owner_id=? AND bot_id=? AND source_message_id<? AND consumed_at IS NULL''',
                (self._now(), message_id, owner_id, bot_id, message_id))


def create_contact_pick_link(owner_id, target_contact_id=None, *, connect=None):
    """Authenticated Mini App action returns a Telegram start argument, no URL lookup."""
    requests = OwnerContactRequests(connect)
    if target_contact_id is None:
        with closing(requests.connect()) as db:
            requests._owner(db, owner_id)
        return {'start_parameter': 'contacts', 'expires_in': None}
    token = requests.issue_link_token(owner_id, target_contact_id)
    return {'start_parameter': 'contact_link_' + token, 'expires_in': PICKER_TTL}


def ordinary_owner_identity(update, bot_id, *, now=None, owner_setting=None):
    """No writes, denial messages, contact lookups, or handling of forwarded updates."""
    try:
        saved = storage.get_setting('owner_user_id') if owner_setting is None else owner_setting()
        owner = int(saved) if isinstance(saved, str) and saved.isascii() and saved.isdigit() else None
        message, user, chat = update.message, update.effective_user, update.effective_chat
        if (not _positive(owner) or not _positive(bot_id) or message is None
                or message is not update.effective_message or user is None or chat is None
                or type(user.id) is not int or user.id != owner or user.is_bot is not False
                or type(chat.id) is not int or chat.id != owner or chat.type != 'private'
                or not _positive(message.message_id)
                or any(getattr(message, name, None) is not None for name in (
                    'business_connection_id', 'sender_business_bot', 'sender_chat',
                    'forward_origin', 'forward_date', 'forward_from', 'via_bot'))):
            return None
        date = message.date
        timestamp = date.timestamp() if isinstance(date, datetime) and date.tzinfo is not None else None
        current = time.time() if now is None else now
        if timestamp is None or not math.isfinite(timestamp) or not -30 <= current - timestamp <= PICKER_TTL:
            return None
        return owner, bot_id, message.message_id
    except (AttributeError, ValueError, TypeError, OverflowError, sqlite3.Error):
        return None


def picker_keyboard(request, *, ui_facade=None):
    from telegram import KeyboardButton, KeyboardButtonRequestUsers, ReplyKeyboardMarkup
    if ui_facade is None:
        import ui as ui_facade
    return ReplyKeyboardMarkup([
        [KeyboardButton('Выбрать человека' if request.target_contact_id else 'Выбрать людей',
            request_users=KeyboardButtonRequestUsers(request.request_id, user_is_bot=False,
                max_quantity=1 if request.target_contact_id else 10,
                request_name=True, request_username=True))],
        [ui_facade.BUTTON_BACK, ui_facade.BUTTON_HOME]], resize_keyboard=True, is_persistent=True,
        one_time_keyboard=False, input_field_placeholder='Выберите людей кнопкой ниже')


def _requests(context):
    return context.application.bot_data['owner_contact_requests']


def _ui(context):
    facade = context.application.bot_data.get('owner_contacts_ui')
    if facade is None:
        import ui as facade
    return facade


def _identity(update, context):
    identity = ordinary_owner_identity(update, context.bot.id,
        owner_setting=_requests(context).owner_setting)
    if identity is None:
        return None
    state = context.application.bot_data.get('owner_menu_state')
    if (getattr(state, 'identity', None) == (identity[0],identity[1],identity[0])
            and getattr(state, 'min_message_id', 0) > identity[2]):
        return None
    watermark = context.application.bot_data.get('owner_contact_watermark')
    if (isinstance(watermark, tuple) and len(watermark) == 3
            and watermark[:2] == identity[:2] and watermark[2] > identity[2]):
        return None
    return identity


def _menu_takeover(context, identity):
    context.application.bot_data['owner_contact_watermark'] = identity
    context.application.bot_data.pop('owner_menu_state', None)


async def open_contact_picker(update, context, *, token=None):
    menu_reply = _ui(context).menu_reply
    identity = _identity(update, context)
    if identity is None or context.application.bot_data.get('owner_stopping'):
        return
    try:
        request = _requests(context).activate(*identity, token=token)
    except ContactSelectionError as error:
        if str(error) == 'duplicate_request':
            return
        await menu_reply(update, context,
            'Выбор больше не действует. Откройте контакты заново из приложения или меню.')
        return
    except sqlite3.Error:
        await menu_reply(update, context,
            'Сейчас не удалось открыть выбор. Попробуйте снова через «Контакты».')
        return
    _menu_takeover(context, identity)
    await menu_reply(update, context,
        ('Выберите одного человека для этой карточки. Проверяйте имя и профиль перед выбором. '
         'Если он уже добавлен, эти две карточки объединятся; существующий доступ не изменится.'
         if token else 'Выберите до 10 людей в Telegram. Они появятся в ваших контактах секретаря.')
        + '\n\nЭто не отправит им сообщение и не откроет доступ к вашей личной информации.',
        reply_markup=picker_keyboard(request, ui_facade=_ui(context)))


async def start_contact_picker(update, context):
    """Return True for a contacts deep link, including an unauthorized or stale one."""
    text = getattr(getattr(update, 'message', None), 'text', None)
    if not isinstance(text, str):
        return False
    match = re.fullmatch(r'/start(?:@([A-Za-z0-9_]+))?\s+(contacts|contact_link_([A-Za-z0-9_-]{24}))', text)
    if match is None:
        return False
    if match[1] and match[1].casefold() != context.bot.username.casefold():
        return True
    await open_contact_picker(update, context, token=match[3])
    return True


async def receive_shared_users(update, context):
    main_keyboard = _ui(context).main_keyboard
    identity = _identity(update, context)
    if identity is None or context.application.bot_data.get('owner_stopping'):
        return
    shared = getattr(update.message, 'users_shared', None)
    if shared is None:
        return
    users = getattr(shared, 'users', None)
    if not isinstance(users, (list, tuple)) or not 1 <= len(users) <= 10:
        return
    selected = [{'user_id': getattr(user, 'user_id', None),
                 'first_name': getattr(user, 'first_name', None),
                 'last_name': getattr(user, 'last_name', None),
                 'username': getattr(user, 'username', None)} for user in users]
    try:
        result = _requests(context).consume(*identity, getattr(shared, 'request_id', None), selected)
    except (ValueError, sqlite3.Error):
        return  # One-shot request: no repeated writes or repeated delivery on replay.
    # The only awaited operation occurs after the atomic owner-authorized write.
    if _identity(update, context) != identity:
        return
    _menu_takeover(context, identity)
    if result.get('conflict') == 'confirmed_name':
        await context.bot.send_message(chat_id=identity[0],
            text='Карточки пока не объединены: имена для обращения отличаются. '
                 'Проверьте поле «Имя для обращения» в обеих карточках, '
                 'затем снова выберите точного человека через «Связать с Telegram». '
                 'Категории и разрешения не изменены.',
            parse_mode=None, reply_markup=main_keyboard())
        return
    await context.bot.send_message(chat_id=identity[0],
        text=('Карточки объединены. ' if result['merged'] else '')
             + f'Сохранено контактов: {len(result["contact_ids"])}. '
             'Откройте «Контакты» в приложении, чтобы выбрать категорию.'
             '\nДоступ к личным данным отдельно настраивается вами.',
        parse_mode=None, reply_markup=main_keyboard())


def register_contact_handlers(application, *, connect=None, ui_facade=None):
    from telegram.ext import ApplicationHandlerStop, CommandHandler, MessageHandler, filters
    requests = OwnerContactRequests(connect)
    requests.initialize()
    application.bot_data['owner_contact_requests'] = requests
    if ui_facade is None:
        import ui as ui_facade
    application.bot_data['owner_contacts_ui'] = ui_facade

    async def command(update, context):
        await open_contact_picker(update, context)
        raise ApplicationHandlerStop

    async def shared(update, context):
        await receive_shared_users(update, context)
        raise ApplicationHandlerStop

    async def cancel(update, context):
        identity = _identity(update, context)
        if identity is not None and not context.application.bot_data.get('owner_stopping'):
            _requests(context).cancel(*identity)
            context.application.bot_data['owner_contact_watermark'] = identity
        # The normal menu handler in the next group renders its own navigation.

    application.add_handler(CommandHandler('contacts', command,
        filters=filters.UpdateType.MESSAGE), group=-2)
    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.Regex(
        '^' + re.escape(CONTACTS_BUTTON) + '$'), command), group=-2)
    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.StatusUpdate.USERS_SHARED,
        shared), group=-2)
    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.Regex(
        '^(?:' + re.escape(ui_facade.BUTTON_BACK) + '|' + re.escape(ui_facade.BUTTON_HOME) + ')$'), cancel), group=-2)
