"""Read-only private exports on the already-open collector session."""
import asyncio
from datetime import datetime, timedelta, timezone
import time
import uuid

from academic_collector import CollectionAccessDenied, CollectionFloodWait, TelethonTransport
from owner_chat_exports import ExportError, configured_exports, require


class OwnerExportTransport(TelethonTransport):
    def __init__(self, client):
        super().__init__(client, read_only=True)
        self.catalog_ids = set()

    async def discover(self):
        result = await super().discover()
        self.catalog_ids = {r['id'] for r in result}
        return result

    async def contact_metadata(self):
        from telethon import functions,types
        from contact_directory import MAX_CONTACTS,_display_name
        result=await self._request(self.client(functions.contacts.GetContactsRequest(hash=0)))
        require(isinstance(result,types.contacts.Contacts),'contact_snapshot_invalid')
        require(len(result.contacts)<=MAX_CONTACTS and len(result.users)<=MAX_CONTACTS,'contact_snapshot_limit')
        ids={row.user_id for row in result.contacts}
        return [dict(telegram_user_id=user.id,
            name=_display_name(' '.join(filter(None,(user.first_name,user.last_name)))),
            username=user.username,phone=user.phone)
            for user in result.users if isinstance(user,types.User) and user.id in ids
                and not user.bot and not user.deleted and not user.is_self]

    async def validate_source(self, source_id):
        from telethon import types, utils
        if source_id not in self.catalog_ids:
            raise CollectionAccessDenied()
        entity = await self._request(self.client.get_entity(source_id))
        if (not isinstance(entity, (types.User,types.Chat,types.Channel))
                or isinstance(entity,types.User) and entity.bot
                or utils.get_peer_id(entity) != source_id):
            raise CollectionAccessDenied()
        self.entities[source_id] = await self._request(self.client.get_input_entity(entity))

    @staticmethod
    def record(message):
        result = TelethonTransport.record(message)
        result['media'] = type(message.media).__name__ if getattr(message,'media',None) is not None else None
        result['deleted'] = False
        return result

    async def latest_at(self, chat_id, cutoff):
        # Telegram dates have second resolution. The bounded result is still
        # filtered against the actual cutoff before selecting the last ID.
        until = datetime.fromtimestamp(cutoff,timezone.utc) + timedelta(seconds=1)
        values = await self._request(self.client.get_messages(self.entities[chat_id],limit=100,offset_date=until))
        return max((m.id for m in values if m.date.timestamp() <= cutoff), default=0)

    async def history_to(self, chat_id, cursor, target, limit):
        values = await self._request(self.client.get_messages(self.entities[chat_id],limit=limit,min_id=cursor,max_id=target+1,reverse=True))
        return [self.record(m) for m in values]


class OwnerExportRunner:
    def __init__(self, store, transport, *, page_budget=5, clock=time.time):
        require(type(page_budget) is int and 1 <= page_budget <= 10)
        self.store, self.transport, self.page_budget = store, transport, page_budget
        self.clock, self.catalog_at, self.token = clock, 0, uuid.uuid4().hex
        self.contacts_next=0

    async def call(self, awaitable):
        return await asyncio.wait_for(awaitable,30)

    async def sync_once(self):
        require(self.store.lease(self.token), 'export_worker_busy')
        require(await self.call(self.transport.owner_id()) == self.store.owner_id, 'export_owner_denied')
        if callable(getattr(self.transport,'contact_metadata',None)) and self.clock()>=self.contacts_next:
            self.contacts_next=self.clock()+300
            try:
                from owner_contact_sync import save_contact_snapshot
                records=await self.call(self.transport.contact_metadata())
                require(await self.call(self.transport.owner_id())==self.store.owner_id,'export_owner_denied')
                save_contact_snapshot(self.store,records,now=self.clock())
            except CollectionFloodWait as error:
                self.contacts_next=self.clock()+max(300,error.seconds)
            except ExportError as error:
                if str(error)=='export_owner_denied':raise
                print('Private contact metadata sync unavailable; previous contacts retained.')
            except Exception:
                print('Private contact metadata sync unavailable; previous contacts retained.')
        if not self.catalog_at or self.clock() - self.catalog_at >= 300:
            self.store.catalog(await self.call(self.transport.discover()))
            self.catalog_at = self.clock()
        for job in self.store.pending():
            try:
                require(self.store.lease(self.token), 'export_worker_busy')
                await self.call(self.transport.validate_source(job['chat_id']))
                if job['target_id'] is None:
                    job['target_id'] = await self.call(self.transport.latest_at(job['chat_id'],job['cutoff']))
                    self.store.target(job['job_id'], job['target_id'])
                cursor = job['cursor']
                exhausted = cursor >= job['target_id']
                for _ in range(self.page_budget):
                    if exhausted:
                        break
                    require(self.store.lease(self.token), 'export_worker_busy')
                    page = await self.call(self.transport.history_to(job['chat_id'],cursor,job['target_id'],100))
                    require(isinstance(page,list) and len(page) <= 100, 'export_history_invalid')
                    if page:
                        self.store.page(job['job_id'],page)
                        cursor = page[-1]['id']
                    exhausted = not page or cursor >= job['target_id']
                if exhausted:
                    ids = self.store.reconciliation_ids(job['chat_id'])
                    if ids:
                        latest = await self.call(self.transport.messages(job['chat_id'],ids))
                        require(isinstance(latest,dict) and set(latest) == set(ids),'export_history_invalid')
                        for mid in ids:
                            self.store.refresh(job['chat_id'],mid,latest[mid])
                    await asyncio.to_thread(self.store.seal,job['job_id'],exhausted=True)
            except CollectionFloodWait:
                self.store.error(job['job_id'],'flood_wait')
                break
            except CollectionAccessDenied:
                self.store.error(job['job_id'],'access_denied')
            except (TimeoutError,ConnectionError,OSError):
                self.store.error(job['job_id'],'network')
            except ExportError as error:
                if str(error) in {'export_revoked','export_stale'}:
                    continue
                if str(error) in {'export_owner_denied','export_worker_busy'}:
                    raise
                self.store.error(job['job_id'],'storage_limit' if str(error) in {'export_storage_limit','export_part_limit'} else 'invalid_history')

    def update(self, kind, chat_id, payload):
        if kind == 'delete':
            require(isinstance(payload,list) and len(payload) <= 1000)
            for mid in payload:
                self.store.refresh(chat_id,mid,None)
        elif kind == 'edit':
            self.store.refresh(chat_id,payload['id'],payload)


def configured_runner(client, owner_id):
    store = configured_exports(owner_id, lambda:True, initialize=True)
    return OwnerExportRunner(store,OwnerExportTransport(client)) if store is not None else None
