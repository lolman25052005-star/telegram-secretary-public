"""Telegram owner controls over the same durable drafts as the Mini App.

No synthetic Telegram events, peer commands, provider requests or send retries.
Preview capabilities are durable, owner/bot/message/revision bound and contain
only identifiers and hashes. Draft text stays in the existing protected store.
"""
import asyncio
from contextlib import closing
from dataclasses import asdict, dataclass
import hashlib
from html import escape
import json
import re
import secrets
import sqlite3
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import ApplicationHandlerStop, CallbackQueryHandler, MessageHandler, filters

import storage
from dialog_memory import DialogKey, DialogStore
from miniapp_auth import MiniAppError
from owner_contacts import ordinary_owner_identity
from owner_message_templates import draft_card_parts, owner_notice
from personalization import DraftLease, PersonalizationError, PersonalizationStore
from personalization_service import PersonalizationServiceMixin, DRAFT_ERRORS, DRAFT_REASONS
from privacy_vault import PrivacyVault


BUTTON_DRAFTS = '📝 Черновики'
PAGE_SIZE = 6
PREVIEW_TTL = 600
MAX_CARDS = 300
TOKEN = re.compile(r'[A-Za-z0-9_-]{24}')
CALLBACK = re.compile(r'od:(list|open|send|ack|edit|reject):([A-Za-z0-9_-]{1,32})')


def _hash(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _privacy_hash(vault, key):
    return _hash(json.dumps(asdict(vault.snapshot(key)), ensure_ascii=False, sort_keys=True))


def _lease(row):
    return DraftLease(DialogKey(row['owner_id'], row['connection_id'], row['chat_id']),
        row['draft_id'], row['policy_revision'], row['context_epoch'], row['version'], row['global_revision'])


@dataclass(frozen=True)
class ChatDraftIdentity:
    user_id: int
    bot_id: int


class OwnerDraftCards:
    def __init__(self, connect=None, *, clock=time.time):
        self.connect = connect or (lambda: sqlite3.connect(storage.DB_PATH, timeout=1))
        self.clock = clock

    def initialize(self):
        with closing(self.connect()) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS owner_draft_cards (
                token TEXT PRIMARY KEY, owner_id INTEGER NOT NULL, bot_id INTEGER NOT NULL,
                connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL, draft_id TEXT NOT NULL,
                policy_revision INTEGER NOT NULL, context_epoch INTEGER NOT NULL,
                version INTEGER NOT NULL, global_revision INTEGER NOT NULL,
                body_sha TEXT NOT NULL, privacy_sha TEXT NOT NULL, expires_at REAL NOT NULL,
                message_id INTEGER, notification INTEGER NOT NULL DEFAULT 0)''')
            db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS owner_draft_notification_once
                ON owner_draft_cards(owner_id,bot_id,connection_id,chat_id,draft_id,version)
                WHERE notification=1''')
            db.execute('''CREATE TABLE IF NOT EXISTS owner_draft_inputs (
                owner_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, token TEXT NOT NULL,
                min_message_id INTEGER NOT NULL, expires_at REAL NOT NULL,
                PRIMARY KEY(owner_id,bot_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS owner_draft_message_watermarks (
                owner_id INTEGER NOT NULL, bot_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                PRIMARY KEY(owner_id,bot_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS owner_draft_sources (
                owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
                draft_id TEXT NOT NULL, message_ids TEXT NOT NULL,
                PRIMARY KEY(owner_id,connection_id,chat_id,draft_id))''')

    @staticmethod
    def authorize(db, owner):
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if type(owner) is not int or owner <= 0 or row is None or row[0] != str(owner):
            raise MiniAppError('unauthorized', 401)

    def owner_setting(self):
        with closing(self.connect()) as db:
            row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            return row[0] if row else None

    def accept_message(self, owner, bot, message_id):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE'); self.authorize(db, owner)
            return db.execute('''INSERT INTO owner_draft_message_watermarks VALUES(?,?,?)
                ON CONFLICT(owner_id,bot_id) DO UPDATE SET message_id=excluded.message_id
                WHERE excluded.message_id>owner_draft_message_watermarks.message_id''',
                (owner,bot,message_id)).rowcount == 1

    def issue(self, owner, bot, lease, row, privacy_sha, *, notification=False):
        token = secrets.token_urlsafe(18)
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE'); self.authorize(db, owner)
            self._draft_cleanup_trigger(db)
            # Expired capabilities are inert; retain notification tombstones for
            # the draft lifetime so retries/restarts cannot duplicate a notice.
            db.execute('''DELETE FROM owner_draft_cards WHERE expires_at<?
                AND (notification=0 OR NOT EXISTS(SELECT 1 FROM personalization_drafts d
                    WHERE d.owner_id=owner_draft_cards.owner_id
                    AND d.draft_id=owner_draft_cards.draft_id AND d.state IN ('prepared','ready')))''',
                (self.clock()-86400,))
            if db.execute('SELECT count(*) FROM owner_draft_cards WHERE owner_id=? AND expires_at>?',
                          (owner,self.clock())).fetchone()[0] >= MAX_CARDS:
                raise MiniAppError('rate_limited',429)
            inserted = db.execute('''INSERT OR IGNORE INTO owner_draft_cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?)''',
                (token,owner,bot,lease.key.connection_id,lease.key.chat_id,lease.draft_id,
                 lease.revision,lease.context_epoch,lease.version,lease.global_revision,
                 _hash(row['body']),privacy_sha,self.clock()+PREVIEW_TTL,int(notification)))
            return token if inserted.rowcount else None

    @staticmethod
    def _draft_cleanup_trigger(db):
        # Installation occurs only after a real draft exists. Old deployments
        # remain schema-compatible; deleting a dialogue's drafts also deletes
        # this adapter's derivative identifiers and outstanding edit tokens.
        db.execute('''CREATE TRIGGER IF NOT EXISTS owner_draft_derivatives_delete
            AFTER DELETE ON personalization_drafts BEGIN
            DELETE FROM owner_draft_inputs WHERE token IN (SELECT token FROM owner_draft_cards
                WHERE owner_id=OLD.owner_id AND connection_id=OLD.connection_id
                AND chat_id=OLD.chat_id AND draft_id=OLD.draft_id);
            DELETE FROM owner_draft_cards WHERE owner_id=OLD.owner_id
                AND connection_id=OLD.connection_id AND chat_id=OLD.chat_id AND draft_id=OLD.draft_id;
            DELETE FROM owner_draft_sources WHERE owner_id=OLD.owner_id
                AND connection_id=OLD.connection_id AND chat_id=OLD.chat_id AND draft_id=OLD.draft_id;
            END''')

    def activate(self, token, owner, bot, message_id):
        if type(message_id) is not int or message_id <= 0:
            raise MiniAppError('draft_preview_incomplete',409)
        with closing(self.connect()) as db, db:
            self.authorize(db,owner)
            db.execute('''UPDATE owner_draft_cards SET message_id=? WHERE token=?
                AND owner_id=? AND bot_id=? AND message_id IS NULL AND expires_at>?''',
                (message_id,token,owner,bot,self.clock()))

    def get(self, token, owner, bot, *, message_id=None):
        if not isinstance(token,str) or not TOKEN.fullmatch(token):
            raise MiniAppError('draft_context_changed',409)
        with closing(self.connect()) as db:
            db.row_factory=sqlite3.Row; self.authorize(db,owner)
            row=db.execute('SELECT * FROM owner_draft_cards WHERE token=? AND owner_id=? AND bot_id=?',
                (token,owner,bot)).fetchone()
        if row is None or row['expires_at']<=self.clock() or row['message_id'] is None:
            raise MiniAppError('draft_context_changed',409)
        if message_id is not None and row['message_id'] != message_id:
            raise MiniAppError('draft_context_changed',409)
        return dict(row)

    def begin_input(self, token, owner, bot, message_id):
        with closing(self.connect()) as db, db:
            self.authorize(db,owner)
            db.execute('''INSERT INTO owner_draft_inputs VALUES(?,?,?,?,?)
                ON CONFLICT(owner_id,bot_id) DO UPDATE SET token=excluded.token,
                min_message_id=excluded.min_message_id,expires_at=excluded.expires_at''',
                (owner,bot,token,message_id,self.clock()+PREVIEW_TTL))

    def input(self, owner, bot, *, consume=False, message_id=None):
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE'); self.authorize(db,owner)
            row=db.execute('SELECT token,min_message_id,expires_at FROM owner_draft_inputs WHERE owner_id=? AND bot_id=?',
                (owner,bot)).fetchone()
            if row is None:
                return None
            if row[2]<=self.clock():
                db.execute('DELETE FROM owner_draft_inputs WHERE owner_id=? AND bot_id=?',(owner,bot)); return None
            if message_id is not None and message_id<=row[1]:
                raise MiniAppError('draft_context_changed',409)
            if consume:
                db.execute('DELETE FROM owner_draft_inputs WHERE owner_id=? AND bot_id=?',(owner,bot))
            return row[0]

    def cancel_input(self, owner, bot):
        with closing(self.connect()) as db, db:
            self.authorize(db,owner)
            db.execute('DELETE FROM owner_draft_inputs WHERE owner_id=? AND bot_id=?',(owner,bot))


class OwnerDraftService(PersonalizationServiceMixin):
    def __init__(self, application, *, connect=None, ui_facade=None):
        self.application=application
        self.cards=OwnerDraftCards(connect)
        self.cards.initialize()
        self.store=PersonalizationStore(connect=self.cards.connect)
        self.dialogs=application.bot_data.get('dialog_store') or DialogStore()
        self.vault=PrivacyVault()
        self.ui=ui_facade

    def _personal_store(self):
        return self.store

    def guard(self, identity):
        if (not isinstance(identity,ChatDraftIdentity)
                or identity.bot_id != self.application.bot.id
                or self.application.bot_data.get('owner_stopping')):
            raise MiniAppError('unauthorized',401)
        with closing(self.cards.connect()) as db:
            self.cards.authorize(db,identity.user_id)
        # Shared draft delivery also uses this check as an academic owner predicate.
        return True

    async def tell(self, identity, text, *, markup=None):
        self.guard(identity)
        return await asyncio.wait_for(self.application.bot.send_message(chat_id=identity.user_id,
            text=text,parse_mode='HTML',disable_web_page_preview=True,reply_markup=markup),10)

    def current(self, identity, token, message_id=None):
        self.guard(identity)
        receipt=self.cards.get(token,identity.user_id,identity.bot_id,message_id=message_id)
        lease=_lease(receipt)
        status=self.store.draft_status(lease)
        if status!='current':
            raise MiniAppError(DRAFT_ERRORS.get(status,'draft_context_changed'),409)
        row=self.store.get_draft(lease.key,lease.draft_id)
        if (_hash(row['body'])!=receipt['body_sha']
                or _privacy_hash(self.vault,lease.key)!=receipt['privacy_sha']):
            raise MiniAppError('draft_context_changed',409)
        return lease,row

    def find(self, identity, draft_id):
        self.guard(identity)
        if not re.fullmatch('[0-9a-f]{32}',draft_id):
            raise MiniAppError('invalid_request')
        with closing(self.cards.connect()) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute('''SELECT * FROM personalization_drafts WHERE owner_id=? AND draft_id=? LIMIT 2''',
                (identity.user_id,draft_id)).fetchall()
        if len(rows)!=1:
            raise MiniAppError('draft_context_changed',409)
        return _lease(rows[0])

    async def list_page(self, identity, offset=0):
        self.guard(identity)
        if type(offset) is not int or not 0<=offset<=100000:
            raise MiniAppError('invalid_request')
        page=self.store.pending_drafts(identity.user_id,limit=PAGE_SIZE,offset=offset)
        rows=[[InlineKeyboardButton((item['label'] or 'Собеседник')[:60],
            callback_data='od:open:'+item['draft_id'])] for item in page['items']]
        nav=[]
        if offset:
            nav.append(InlineKeyboardButton('← Предыдущие',callback_data=f'od:list:{max(0,offset-PAGE_SIZE)}'))
        if page['has_more']:
            nav.append(InlineKeyboardButton('Следующие →',callback_data=f"od:list:{page['next_offset']}"))
        if nav: rows.append(nav)
        await self.tell(identity,owner_notice('draft',
            'Выберите собеседника, чтобы проверить полный текст.' if rows else 'Нет черновиков, ожидающих решения.',
            status=f"Ожидают решения: {page['pending_count']}"),markup=InlineKeyboardMarkup(rows) if rows else None)

    async def preview(self, identity, lease, *, notification=False, guard=None, source_message_ids=()):
        self.guard(identity)
        if lease.key.owner_id!=identity.user_id or not self.store.is_current(lease):
            raise MiniAppError('draft_context_changed',409)
        snapshot=self.dialogs.export_snapshot(lease.key)
        if snapshot is None or snapshot.excluded:
            raise MiniAppError('draft_revoked',409)
        row=self.store.get_draft(lease.key,lease.draft_id)
        if source_message_ids:
            self.remember_sources(lease,source_message_ids)
        privacy_sha=_privacy_hash(self.vault,lease.key)
        token=self.cards.issue(identity.user_id,identity.bot_id,lease,row,privacy_sha,notification=notification)
        if token is None: return False
        source=self.source_request(lease,snapshot)
        recipient=(snapshot.label or 'Собеседник')+(f' (@{snapshot.username})' if snapshot.username else '')
        parts=draft_card_parts(token,recipient,source,row['body'],
            verification_required=row['metadata']['verification_required'])
        actions=[]
        # Telegram accepts at most 4096 UTF-16 units for a single peer reply.
        # The generator already has its own bound; imported/edited long text is
        # fully shown but must be shortened, never silently truncated on send.
        if row['body'].strip() and len(row['body'].encode('utf-16-le'))<=8192:
            action='ack' if row['metadata']['verification_required'] else 'send'
            label='Проверил текст · отправить' if action=='ack' else 'Отправить'
            actions.append([InlineKeyboardButton(label,callback_data=f'od:{action}:{token}')])
        else:
            parts[-1]+='\n\n⚠️ Текст длиннее лимита Telegram. Нажмите «Изменить», чтобы сократить его.'
        actions += [[InlineKeyboardButton('Изменить',callback_data=f'od:edit:{token}'),
                     InlineKeyboardButton('Отклонить',callback_data=f'od:reject:{token}')],
                    [InlineKeyboardButton('Открыть диалог',url=f'tg://user?id={lease.key.chat_id}')],
                    [InlineKeyboardButton('К списку черновиков',callback_data='od:list:0')]]
        sent=None
        for index,part in enumerate(parts):
            self.guard(identity)
            if (not self.store.is_current(lease) or _privacy_hash(self.vault,lease.key)!=privacy_sha
                    or (guard is not None and guard() is not True)):
                raise MiniAppError('draft_context_changed',409)
            sent=await self.tell(identity,part,
                markup=InlineKeyboardMarkup(actions) if index==len(parts)-1 else None)
        # Unknown delivery leaves the receipt inert; there is no retry loop.
        self.cards.activate(token,identity.user_id,identity.bot_id,getattr(sent,'message_id',None))
        return True

    def remember_sources(self, lease, message_ids):
        if (not isinstance(message_ids,(tuple,list)) or not 1<=len(message_ids)<=100
                or any(type(value) is not int or value<=0 for value in message_ids)):
            raise MiniAppError('invalid_request')
        with closing(self.cards.connect()) as db, db:
            self.cards.authorize(db,lease.key.owner_id)
            self.cards._draft_cleanup_trigger(db)
            db.execute('''INSERT OR IGNORE INTO owner_draft_sources VALUES(?,?,?,?,?)''',
                (lease.key.owner_id,lease.key.connection_id,lease.key.chat_id,lease.draft_id,
                 json.dumps(list(dict.fromkeys(message_ids)))))

    def source_request(self, lease, snapshot):
        with closing(self.cards.connect()) as db:
            row=db.execute('''SELECT message_ids FROM owner_draft_sources
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND draft_id=?''',
                (lease.key.owner_id,lease.key.connection_id,lease.key.chat_id,lease.draft_id)).fetchone()
        ids=json.loads(row[0]) if row else []
        entries={entry.message_id:entry.text for entry in (*snapshot.initial,*snapshot.retained,*snapshot.recent)
                 if entry.role=='human' and entry.message_id in ids}
        # Deduplicate retained/recent overlap, not two separate user messages.
        if entries:
            text='\n'.join(entries[number] for number in ids if number in entries)
            return text[:850]+('… [показано начало; полный запрос в диалоге]' if len(text)>850 else '')
        return 'Исходный текст не сохранился в доступной памяти. Проверьте диалог перед отправкой.'

    async def act(self, identity, action, value, *, message_id, ui_epoch=None):
        if action=='list':
            return await self.list_page(identity,int(value))
        if action=='open':
            return await self.preview(identity,self.find(identity,value))
        lease,row=self.current(identity,value,message_id)
        if action=='edit':
            def input_current():
                return ui_epoch is None or self.application.bot_data.get('owner_draft_ui_epoch')==ui_epoch
            if not input_current(): return
            self.cards.cancel_input(identity.user_id,identity.bot_id)
            sent=await self.tell(identity,owner_notice('draft',
                'Отправьте новый полный текст одним сообщением. Он заменит черновик, но не отправится собеседнику.',
                status='Редактирование · выход кнопкой «Назад»'),markup=self.ui.menu_keyboard([]))
            self.current(identity,value,message_id)
            if not input_current(): return
            self.application.bot_data.pop('owner_menu_state',None)
            self.cards.begin_input(value,identity.user_id,identity.bot_id,getattr(sent,'message_id',message_id))
            return
        self.cards.cancel_input(identity.user_id,identity.bot_id)
        if action=='reject':
            self.store.reject_draft(lease)
            await self.tell(identity,owner_notice('draft','Ответ не отправлялся.',status='Отклонён'))
            return
        if action not in {'send','ack'}:
            raise MiniAppError('invalid_request')
        if len(row['body'].encode('utf-16-le'))>8192:
            raise MiniAppError('draft_too_long')
        if row['metadata']['verification_required'] and action!='ack':
            raise MiniAppError('draft_document_unverified',409)
        # The owner's exact current preview click is the confirmation. The
        # inherited sender rechecks rights and uses the SAME one-way claim as
        # Mini App, so two interfaces cannot deliver two messages.
        result=await self._send_personal_draft(identity,self.store,lease,
            acknowledge_unverified_source=action=='ack')
        try:
            await self.tell(identity,owner_notice('sent',result['message'],status='Отправлен'))
        except Exception:
            # Recipient delivery is already confirmed and durable. A failed
            # private acknowledgement must not turn it into a retryable error.
            print('Draft sent; private confirmation unavailable. No send retry.')

    async def edit_text(self, identity, text, message_id):
        token=self.cards.input(identity.user_id,identity.bot_id,consume=True,message_id=message_id)
        if token is None: return
        lease,_=self.current(identity,token)
        if not text.strip() or len(text)>4000 or len(text.encode('utf-16-le'))>8192:
            raise MiniAppError('draft_too_long')
        fresh=self.store.update_draft(lease,text,owner_edited=True)
        await self.preview(identity,fresh)

    async def error(self, identity, error):
        code=error.code if isinstance(error,MiniAppError) else DRAFT_ERRORS.get(str(error),'unavailable')
        status=('Результат отправки неизвестен' if code=='draft_uncertain' else
                'Отправлен' if code=='draft_already_sent' else 'Отклонён' if code=='draft_rejected' else
                'Устарел' if code in {'draft_context_changed','draft_revoked','draft_expired'} else 'Ошибка')
        detail=DRAFT_REASONS.get(code,{
            'draft_connection_unavailable':'Не удалось проверить подключение. Отправка не начиналась. Откройте актуальный черновик позже.',
            'draft_too_long':'Текст не помещается в сообщение Telegram. Откройте черновик и сократите текст через «Изменить».',
            'draft_document_unverified':'Источник не подтверждён. Отправка возможна после вашей проверки показанного текста.',
            'rate_limited':'Слишком много открытых карточек. Дождитесь завершения текущего действия.',
        }.get(code,'Не удалось подтвердить действие. Проверьте статус черновика в списке.'))
        kind='sent' if code=='draft_already_sent' else 'draft' if code in {
            'draft_rejected','draft_context_changed','draft_revoked','draft_expired','draft_uncertain'} else 'error'
        await self.tell(identity,owner_notice(kind,detail,status=status))


def _spawn(service, identity, coroutine):
    application=service.application
    tasks=application.bot_data.setdefault('owner_draft_tasks',set())
    if len(tasks)>=4:
        coroutine.close(); return False
    async def run():
        try:
            await coroutine
        except asyncio.CancelledError:
            raise
        except Exception as error:
            try: await service.error(identity,error)
            except Exception: pass  # Never retry uncertain notices or log private exceptions.
    task=asyncio.create_task(run())
    tasks.add(task); task.add_done_callback(tasks.discard)
    return True


def register_draft_handlers(application, *, connect=None, ui_facade=None):
    if ui_facade is None:
        import ui as ui_facade
    service=OwnerDraftService(application,connect=connect,ui_facade=ui_facade)
    application.bot_data['owner_draft_service']=service

    async def message(update,context):
        identity=ordinary_owner_identity(update,context.bot.id,owner_setting=service.cards.owner_setting)
        if identity is None or application.bot_data.get('owner_stopping'): return
        owner,bot,number=identity
        text=update.message.text
        if not isinstance(text,str): return
        who=ChatDraftIdentity(owner,bot)
        current_input=service.cards.input(owner,bot)
        # Navigation while an edit prompt is in flight cancels it too. Checking
        # only an already-installed input state would allow a late prompt to
        # capture the owner's next unrelated message.
        application.bot_data['owner_draft_ui_epoch']=application.bot_data.get('owner_draft_ui_epoch',0)+1
        command=text.split('@')[0].strip().casefold()
        is_list=text==BUTTON_DRAFTS or command=='/drafts'
        if command=='/drafts' and '@' in text and text.split('@',1)[1].casefold()!=context.bot.username.casefold():
            return
        if not is_list and current_input is None: return
        if not service.cards.accept_message(owner,bot,number): raise ApplicationHandlerStop
        # Any real menu navigation cancels input; never treat its label as text
        # for the interlocutor. The normal menu handler renders that action.
        reserved={button.text for row in ui_facade.MAIN_KEYBOARD.keyboard for button in row}
        reserved|={ui_facade.BUTTON_BACK,ui_facade.BUTTON_HOME,ui_facade.BUTTON_CANCEL,
            ui_facade.BUTTON_OPEN_MENU,ui_facade.BUTTON_RESUME,ui_facade.BUTTON_MINIAPP,ui_facade.BUTTON_CONTACTS}
        if not is_list and (text in reserved or text.startswith('/')):
            service.cards.cancel_input(owner,bot); return
        application.bot_data.pop('owner_menu_state',None)
        if is_list:
            service.cards.cancel_input(owner,bot)
            _spawn(service,who,service.list_page(who))
        else:
            _spawn(service,who,service.edit_text(who,text,number))
        raise ApplicationHandlerStop

    async def callback(update,context):
        query=update.callback_query
        message=getattr(query,'message',None)
        user=getattr(query,'from_user',None)
        if (user is None or user.is_bot is not False or message is None or message.chat.type!='private'
                or user.id!=message.chat.id or str(user.id)!=service.cards.owner_setting()
                or getattr(message,'business_connection_id',None) is not None
                or getattr(getattr(message,'from_user',None),'id',None)!=context.bot.id
                or getattr(getattr(message,'from_user',None),'is_bot',None) is not True
                or application.bot_data.get('owner_stopping')):
            raise ApplicationHandlerStop
        match=CALLBACK.fullmatch(query.data or '')
        if match is None: raise ApplicationHandlerStop
        who=ChatDraftIdentity(user.id,context.bot.id)
        epoch=application.bot_data.get('owner_draft_ui_epoch',0)+1
        application.bot_data['owner_draft_ui_epoch']=epoch
        accepted=_spawn(service,who,service.act(who,match[1],match[2],message_id=message.message_id,ui_epoch=epoch))
        try:
            await asyncio.wait_for(context.bot.answer_callback_query(query.id,
                text=None if accepted else 'Предыдущее действие ещё завершается. Подождите немного.'),2)
        except Exception: pass
        raise ApplicationHandlerStop

    application.add_handler(MessageHandler(filters.UpdateType.MESSAGE & filters.TEXT,message),group=-3)
    application.add_handler(CallbackQueryHandler(callback,pattern=r'^od:'),group=-3)
    return service


async def notify_new_draft(application, lease, *, guard=None, source_message_ids=()):
    """Runtime hook after a ready draft is stored; call only while its job is current.

    A guard can bind the owner's manual-pause and context-generation fences. It
    is checked before every part. Notification retry is deliberately absent.
    """
    service=application.bot_data.get('owner_draft_service')
    if service is None or not isinstance(lease,DraftLease): return False
    identity=ChatDraftIdentity(lease.key.owner_id,application.bot.id)
    if guard is not None and guard() is not True: return False
    return await service.preview(identity,lease,notification=True,guard=guard,
                                 source_message_ids=source_message_ids)


async def stop_draft_tasks(application):
    tasks=tuple(application.bot_data.get('owner_draft_tasks',()))
    for task in tasks: task.cancel()
    if tasks: await asyncio.gather(*tasks,return_exceptions=True)
