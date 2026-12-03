"""Optional, separate owner-account collection worker. Not a Business responder.

The worker refuses to log in. An explicit owner-run authorization command creates
the secret session separately; a bot process never loads that session.
"""
import argparse
import asyncio
from datetime import datetime, timezone
import getpass
import json
import logging
import os
from pathlib import Path
import stat
import sys
import time
import uuid

from academic_collection import AcademicCollectionStore, MAX_SOURCES, _id
from academic_knowledge import AcademicError, _regular, _require

TELETHON_VERSION = '1.45.0'
MAX_PAGE = 100
MAX_SOURCE_CYCLE = 1000
RECONCILE_SECONDS = 300


class CollectionFloodWait(Exception):
    def __init__(self, seconds):
        self.seconds=max(1,min(int(seconds),86400))


class CollectionAccessDenied(Exception):
    pass


class CollectorRunner:
    """Transport-injected worker; offline fakes exercise the real state machine."""
    def __init__(self, store, transport, *, request_timeout=30, source_limit=MAX_SOURCE_CYCLE,
                 deliveries=100, lease_token=None, read_only=False):
        _require(1 <= request_timeout <= 60 and 1 <= source_limit <= 1000 and 1 <= deliveries <= 100)
        _require(type(read_only) is bool, 'collector_mode_invalid')
        self.store,self.transport=store,transport
        self.read_only=read_only
        self.request_timeout,self.source_limit,self.deliveries=request_timeout,source_limit,deliveries
        self.token=lease_token or uuid.uuid4().hex
        self._started=False

    async def _call(self, task):
        return await asyncio.wait_for(task, self.request_timeout)

    def _current(self, source):
        return any(s['source_id']==source['source_id'] and s['enabled']
                   and s['revision']==source['revision'] for s in self.store.sources())

    def ingest(self, source, message, *, reconciliation=False):
        return self.store.ingest(source['source_id'],message['id'],
            sent_at=message['date'],text=message.get('text',''),edit_at=message.get('edit_date'),
            sender_id=message.get('sender_id'),reply_to=message.get('reply_to'),
            forwarded=bool(message.get('forwarded',False)),service=bool(message.get('service',False)),
            source_revision=source['revision'],copy=not self.read_only and message['id']>source.get('copy_after_id',0),
            count_duplicate=not reconciliation)

    async def sync_once(self):
        _require(self.store.lease(self.token), 'collector_already_running')
        if not self._started:
            if not self.read_only:
                self.store.recover_uncertain()
            self._started=True
        if await self._call(self.transport.owner_id()) != self.store.owner_id:
            raise AcademicError('collector_session_owner_mismatch')
        for source in self.store.sources():
            if not source['enabled'] or source['backoff_until']>self.store.clock():
                continue
            cursor=source['cursor']
            try:
                # Validate that the stable source is still a group/channel and
                # destination is not a bot. No join, message search or autoanswer.
                if self.read_only:
                    await self._call(self.transport.validate_source(source['source_id']))
                else:
                    await self._call(self.transport.validate(source['source_id'],source['destination_id']))
                if source['destination_id']>0 and source['destination_id']!=self.store.owner_id:
                    raise CollectionAccessDenied()
                if not source['initialized']:
                    latest=await self._call(self.transport.latest_id(source['source_id']))
                    if not self.store.initialize_source(source['source_id'],latest,source['revision']):
                        continue
                    source=next(s for s in self.store.sources() if s['source_id']==source['source_id'])
                    cursor=source['cursor']
                read=0
                while read<self.source_limit and self._current(source):
                    _require(self.store.lease(self.token),'collector_already_running')
                    page=await self._call(self.transport.history(source['source_id'],cursor,min(MAX_PAGE,self.source_limit-read)))
                    _require(isinstance(page,list) and len(page)<=MAX_PAGE,'collector_transport_invalid')
                    last=cursor
                    for message in page:
                        _require(type(message.get('id')) is int and message['id']>last,'collector_history_order_invalid')
                        outcome=self.ingest(source,message)
                        if outcome=='ignored':
                            break
                        last=message['id']
                        read+=1
                    if not self._current(source):
                        break
                    self.store.sync_status(source['source_id'],cursor=last,revision=source['revision'])
                    cursor=last
                    if len(page)<MAX_PAGE:
                        break
                if self._current(source) and self.store.clock()-source['last_reconciled']>=RECONCILE_SECONDS:
                    # Re-read a bounded recent window, catching edits/deletes
                    # missed during outages. Older deletions need Telegram's
                    # retained update difference and cannot be guaranteed forever.
                    ids=self.store.reconciliation_ids(source['source_id'],limit=100)
                    if ids:
                        latest=await self._call(self.transport.messages(source['source_id'],ids))
                        _require(isinstance(latest,dict) and set(latest)==set(ids),'collector_transport_invalid')
                        for mid in ids:
                            if latest[mid] is None:
                                self.store.delete(source['source_id'],mid,source_revision=source['revision'],copy=not self.read_only)
                            else:
                                _require(latest[mid].get('id')==mid,'collector_transport_invalid')
                                self.ingest(source,latest[mid],reconciliation=True)
                    self.store.reconciled(source['source_id'],source['revision'])
                    self.store.sync_status(source['source_id'],cursor=cursor,revision=source['revision'])
            except CollectionFloodWait as error:
                self.store.sync_status(source['source_id'],error='flood_wait',backoff=error.seconds,revision=source['revision'])
            except CollectionAccessDenied:
                self.store.sync_status(source['source_id'],error='access_denied',backoff=3600,revision=source['revision'])
            except (TimeoutError,ConnectionError,OSError):
                self.store.sync_status(source['source_id'],error='network',backoff=60,revision=source['revision'])
            except AcademicError as error:
                if str(error) not in ('collector_storage_limit','collector_outbox_limit','collector_disk_limit'):
                    raise
                self.store.sync_status(source['source_id'],error='storage_limit',backoff=3600,revision=source['revision'])
        # A read-only worker never claims/replays even a pre-existing outbox.
        for _ in range(0 if self.read_only else self.deliveries):
            _require(self.store.lease(self.token),'collector_already_running')
            item=self.store.claim()
            if not item:
                break
            if not self.store.delivery_current(item):
                self.store.finish(item['operation'],status='cancelled',error='revoked')
                continue
            try:
                # Stable random_id is given to MTProto as extra deduplication,
                # but uncertain results still never trigger blind replay.
                result=await self._call(self.transport.send(item['destination_id'],item['body'],item['random_id']))
                if type(result) is int and result>0:
                    self.store.finish(item['operation'],status='sent',result_id=result)
                else:
                    self.store.finish(item['operation'],status='uncertain',error='result_unknown')
            except CollectionFloodWait as error:
                self.store.defer(item,error.seconds)
                break
            except CollectionAccessDenied:
                self.store.finish(item['operation'],status='failed',error='access_denied')
            except (TimeoutError,ConnectionError,OSError):
                self.store.finish(item['operation'],status='uncertain',error='network')
                break
        return self.store.status()

    async def update(self, kind, source_id, payload):
        if not self.store.lease(self.token):
            return
        for source in self.store.sources():
            if not source['enabled'] or not source['initialized'] or source['source_id']!=source_id or source['backoff_until']>self.store.clock():
                continue
            if kind=='delete':
                _require(isinstance(payload,list) and len(payload)<=1000,'collector_transport_invalid')
                for mid in payload:
                    self.store.delete(source_id,mid,source_revision=source['revision'],copy=not self.read_only)
            elif kind in ('new','edit'):
                self.ingest(source,payload)
            return
        # Unknown/ambiguous chat IDs never delete every source with the same ID.


def private_directory(path):
    """Server POSIX guard. Windows authorisation needs an explicitly private ACL.

    This optional production worker intentionally fails closed on Windows; the
    pure store accepts a test/private-export ACL verifier supplied by its caller.
    """
    try:
        info=_regular(Path(path),directory=True)
        return os.name=='posix' and info.st_uid==os.getuid() and stat.S_IMODE(info.st_mode)&0o077==0
    except (OSError,AcademicError):
        return False


def secret_json(path):
    path=Path(path).absolute()
    info=_regular(path)
    _require(private_directory(path.parent) and info.st_size<=64000,'collector_secret_permissions')
    _require(os.name=='posix' and info.st_uid==os.getuid() and stat.S_IMODE(info.st_mode)&0o077==0,
             'collector_secret_permissions')
    try:
        value=json.loads(path.read_text(encoding='utf-8'))
    except (OSError,UnicodeError,ValueError):
        raise AcademicError('collector_config_invalid') from None
    _require(isinstance(value,dict),'collector_config_invalid')
    return value


class TelethonTransport:
    def __init__(self, client, *, read_only=False):
        self.client=client
        self.entities={}
        self.read_only=read_only

    @staticmethod
    def record(message):
        return {'id':message.id,'date':message.date.isoformat(),
                'edit_date':message.edit_date.isoformat() if getattr(message,'edit_date',None) else None,
                'text':getattr(message,'message','') or '', 'sender_id':message.sender_id,
                'reply_to':getattr(message,'reply_to_msg_id',None),
                'forwarded':getattr(message,'fwd_from',None) is not None,'service':getattr(message,'action',None) is not None}

    async def _request(self, awaitable):
        from telethon import errors
        try:
            return await awaitable
        except errors.FloodWaitError as error:
            raise CollectionFloodWait(error.seconds) from None
        except (errors.ChatAdminRequiredError,errors.ChannelPrivateError,errors.ChatWriteForbiddenError,
                errors.UserBannedInChannelError,errors.PeerIdInvalidError):
            raise CollectionAccessDenied() from None
        except errors.RPCError:
            raise ConnectionError('telegram_request_failed') from None

    async def owner_id(self):
        me=await self._request(self.client.get_me())
        if me is None or me.bot:
            return None
        return me.id

    async def validate(self, source_id, destination_id):
        from telethon import types, utils
        source=await self._request(self.client.get_entity(source_id))
        destination=await self._request(self.client.get_entity(destination_id))
        if (not isinstance(source,(types.Channel,types.Chat)) or utils.get_peer_id(source)!=source_id
                or isinstance(destination,types.User) and (destination.bot or not getattr(destination,'is_self',False))
                or utils.get_peer_id(destination)!=destination_id):
            raise CollectionAccessDenied()
        self.entities[source_id]=await self._request(self.client.get_input_entity(source))
        self.entities[destination_id]=await self._request(self.client.get_input_entity(destination))

    async def validate_source(self, source_id):
        from telethon import types, utils
        source=await self._request(self.client.get_entity(source_id))
        if not isinstance(source,(types.Channel,types.Chat)) or utils.get_peer_id(source)!=source_id:
            raise CollectionAccessDenied()
        self.entities[source_id]=await self._request(self.client.get_input_entity(source))

    async def discover(self):
        from telethon import types,utils
        dialogs=await self._request(self.client.get_dialogs(limit=200))
        result=[]
        for dialog in dialogs:
            entity=dialog.entity
            if isinstance(entity,types.User) and entity.bot:
                continue
            kind='channel' if isinstance(entity,types.Channel) and entity.broadcast else 'group' if isinstance(entity,(types.Channel,types.Chat)) else 'user'
            name=' '.join((dialog.name or 'Без названия').split())[:80] or 'Без названия'
            result.append({'id':utils.get_peer_id(entity),'title':name,'kind':kind})
        return result

    async def history(self, source_id, after_id, limit):
        messages=await self._request(self.client.get_messages(self.entities[source_id],limit=limit,min_id=after_id,reverse=True))
        return [self.record(m) for m in messages]

    async def latest_id(self, source_id):
        messages=await self._request(self.client.get_messages(self.entities[source_id],limit=1))
        return messages[0].id if messages else 0

    async def messages(self, source_id, ids):
        messages=await self._request(self.client.get_messages(self.entities[source_id],ids=ids))
        return {mid:self.record(m) if m is not None else None for mid,m in zip(ids,messages)}

    async def send(self, destination_id, text, random_id):
        _require(not self.read_only, 'collector_read_only')
        from telethon import functions, types
        peer=self.entities.get(destination_id)
        if peer is None:
            raise CollectionAccessDenied()
        response=await self._request(self.client(functions.messages.SendMessageRequest(
            peer=peer,message=text,random_id=random_id,no_webpage=True)))
        if isinstance(response,types.UpdateShortSentMessage):
            return response.id
        for update in getattr(response,'updates',()):
            if isinstance(update,types.UpdateMessageID) and update.random_id==random_id:
                return update.id
        return None


def _client(config):
    import telethon
    _require(telethon.__version__==TELETHON_VERSION,'collector_client_version_mismatch')
    _require(set(config)=={'owner_id','api_id','api_hash','session','database'},'collector_config_invalid')
    _require(type(config['owner_id']) is int and config['owner_id']>0
             and type(config['api_id']) is int and config['api_id']>0
             and isinstance(config['api_hash'],str) and len(config['api_hash'])==32,'collector_config_invalid')
    session=Path(config['session']).absolute()
    database=Path(config['database']).absolute()
    _require(session.suffix=='.session' and database.suffix=='.sqlite'
             and private_directory(session.parent) and private_directory(database.parent),
             'collector_secret_permissions')
    for path in (session,database):
        _require(not path.is_relative_to(Path(__file__).parent.absolute()),'collector_private_path_required')
        if path.exists():
            info=_regular(path)
            _require(info.st_uid==os.getuid() and stat.S_IMODE(info.st_mode)&0o077==0,'collector_secret_permissions')
    # No unbounded SDK retries, implicit flood sleeps or raw API log output.
    logging.getLogger('telethon').disabled=True
    return telethon.TelegramClient(str(session),config['api_id'],config['api_hash'],
        request_retries=0,connection_retries=2,retry_delay=2,timeout=15,
        auto_reconnect=True,sequential_updates=False,flood_sleep_threshold=0,
        raise_last_call_error=True,catch_up=False,entity_cache_limit=500)


async def run(config, *, authorize=False, once=False, discover=False, read_only=False):
    os.umask(0o077)
    client=_client(config)
    export_task=None
    export_runner=None
    await asyncio.wait_for(client.connect(),30)
    try:
        if authorize:
            _require(sys.stdin.isatty() and sys.stdout.isatty(),'collector_owner_terminal_required')
            _require(not await client.is_user_authorized(),'collector_session_already_authorized')
            phone=getpass.getpass('Номер Telegram (ввод скрыт): ')
            await asyncio.wait_for(client.send_code_request(phone),30)
            code=getpass.getpass('Код из Telegram (ввод скрыт): ')
            from telethon.errors import SessionPasswordNeededError
            try:
                await asyncio.wait_for(client.sign_in(phone,code),30)
            except SessionPasswordNeededError:
                password=getpass.getpass('Пароль двухэтапной проверки (ввод скрыт): ')
                await asyncio.wait_for(client.sign_in(password=password),30)
            me=await client.get_me()
            if me.id!=config['owner_id'] or me.bot:
                await client.log_out()
                raise AcademicError('collector_session_owner_mismatch')
            return {'authorized':True,'collection_started':False}
        _require(await asyncio.wait_for(client.is_user_authorized(),30),'collector_owner_authorization_required')
        transport=TelethonTransport(client,read_only=read_only)
        _require(await transport.owner_id()==config['owner_id'],'collector_session_owner_mismatch')
        store=AcademicCollectionStore(config['database'],owner_id=config['owner_id'],
            owner_guard=lambda:True,private_guard=private_directory)
        if discover:
            store.replace_catalog(await asyncio.wait_for(transport.discover(),45))
            return {'catalog_ready':True}
        runner=CollectorRunner(store,transport,read_only=read_only)
        _require(store.lease(runner.token),'collector_already_running')
        # Optional private exports share this already-authorized client, never
        # its session file with the main bot or a second Telegram client.
        from owner_export_collector import configured_runner
        try:
            export_runner=configured_runner(client,config['owner_id'])
        except Exception:
            print('Private exports are not provisioned; academic collection continues.')
        async def export_loop():
            while True:
                try:
                    await export_runner.sync_once()
                except Exception:
                    print('Private export collection unavailable; inspect owner status.')
                await asyncio.sleep(30)
        if export_runner is not None and not once:
            export_task=asyncio.create_task(export_loop(),name='owner-private-exports')
        def private_export_update(kind,chat_id,payload):
            if export_runner is not None:
                try:
                    export_runner.update(kind,chat_id,payload)
                except Exception:
                    print('Private export update unavailable; academic collection continues.')
        from telethon import events
        async def message_update(event):
            try:
                await runner.update('edit' if isinstance(event,events.MessageEdited.Event) else 'new',event.chat_id,transport.record(event.message))
                if export_runner is not None and isinstance(event,events.MessageEdited.Event):
                    from owner_export_collector import OwnerExportTransport
                    private_export_update('edit',event.chat_id,OwnerExportTransport.record(event.message))
            except AcademicError:
                # Diagnostics are fixed codes, never an event/error repr.
                for s in store.sources():
                    if s['source_id']==event.chat_id:
                        store.sync_status(s['source_id'],error='storage_limit',backoff=3600,revision=s['revision'])
        async def deletion_update(event):
            await runner.update('delete',event.chat_id,list(event.deleted_ids))
            private_export_update('delete',event.chat_id,list(event.deleted_ids))
        client.add_event_handler(message_update,events.NewMessage())
        client.add_event_handler(message_update,events.MessageEdited())
        client.add_event_handler(deletion_update,events.MessageDeleted())
        # Library session persists Telegram's pts/qts/seq state. Handler+local
        # ID dedup and bounded history reconciliation supplement difference.
        await asyncio.wait_for(client.catch_up(),45)
        while True:
            result=await runner.sync_once()
            if once:
                if export_runner is not None:
                    await export_runner.sync_once()
                return result
            await asyncio.sleep(30)
    finally:
        if export_task is not None:
            export_task.cancel()
            await asyncio.gather(export_task,return_exceptions=True)
        await client.disconnect()


def main():
    parser=argparse.ArgumentParser(description='Optional owner-run academic collector; no AI calls.')
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--authorize',action='store_true',help='Owner-only terminal sign-in; does not collect or send.')
    parser.add_argument('--once',action='store_true')
    parser.add_argument('--read-only',action='store_true',help='Collect selected sources without any Telegram sends, including queued copies.')
    parser.add_argument('--discover',action='store_true',help='Owner-authorized metadata catalog only; no message collection or sending.')
    args=parser.parse_args()
    try:
        _require(sum((args.authorize,args.once,args.discover))<=1,'collector_flags_invalid')
        result=asyncio.run(run(secret_json(args.config),authorize=args.authorize,once=args.once,discover=args.discover,read_only=args.read_only))
        # No IDs, names, source text or session details in ordinary diagnostics.
        print(json.dumps({'ok':True,'authorized':bool(result.get('authorized')),'model_calls':0}))
    except Exception:
        raise SystemExit('collector_stopped; inspect private owner status/configuration') from None


if __name__=='__main__':
    main()
