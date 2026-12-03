"""Authenticated owner-only storage, disclosure settings and archive import UI."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3

import storage
from miniapp_auth import MiniAppError
from privacy_vault import PrivacyVault, PrivacyError
from storage_dashboard import StorageDashboard, StorageRefused
from owner_chat_exports import ExportCopy, ExportError
from contact_directory import ContactDirectory, ContactDirectoryError
from dialog_memory import DialogKey


class OwnerWorkspaceMixin:
    def workspace_dialogs(self, identity):
        self.guard(identity)
        result = []
        offset=0
        while True:
            _, page = self.dialogs.dialog_list_page(identity.user_id, limit=20, offset=offset, include_hidden=True)
            result.extend(page)
            if len(page) < 20:
                return result
            offset+=20

    def workspace_dialog_page(self,identity,query=None):
        self.guard(identity);query=query or {}
        offset=self.workspace_offset(query)
        search=query.get('query','')
        if not isinstance(search,str) or len(search)>100:raise MiniAppError('invalid_request')
        _,snapshots,total=self.dialogs.search_dialogs(identity.user_id,search,limit=20,offset=offset,include_hidden=True)
        return snapshots,{'total':total,'query':search,'offset':offset,'limit':20,
            'next_offset':offset+20 if offset+20<total else None}

    def recipient_data(self,identity,query=None):
        snapshots,page=self.workspace_dialog_page(identity,query)
        return {**page,'recipients':[{'id':self.opaque(identity,'dialog',s.key),
            'name':s.confirmed_name or s.label or 'Собеседник','username':s.username,'excluded':s.excluded}
            for s in snapshots]},0

    @staticmethod
    def contact_directory():
        return ContactDirectory(lambda: sqlite3.connect(storage.DB_PATH,timeout=2))

    def contact_connections(self, identity):
        self.guard(identity)
        with closing(sqlite3.connect(storage.DB_PATH,timeout=2)) as db:
            return [r[0] for r in db.execute('SELECT DISTINCT connection_id FROM dialog_memory WHERE owner_id=? ORDER BY connection_id',
                (identity.user_id,))]

    @staticmethod
    def workspace_offset(query):
        try:
            offset=int(query.get('offset','0'))
        except (ValueError,TypeError):raise MiniAppError('invalid_request') from None
        if not 0<=offset<=5000:raise MiniAppError('invalid_request')
        return offset

    def contact_scope_keys(self, identity, card, connections):
        available=set(card['connection_ids'])
        if card['telegram_selected']:available.update(connections)
        return [DialogKey(identity.user_id,connection,card['telegram_user_id']) for connection in sorted(available)]

    def privacy_recipient_key(self, identity, token):
        try:return self.resolve(identity,'privacy_recipient',token)
        except MiniAppError:
            # Existing chat-card links used the older dialogue token. Only a
            # currently existing, owner-scoped dialogue is a valid fallback.
            key=self.resolve(identity,'dialog',token)
            if key.owner_id!=identity.user_id or self.dialogs.export_snapshot(key) is None:
                raise MiniAppError('stale',409)
            return key

    def contacts_data(self, identity, query=None):
        from owner_contact_sync import contact_sync_status
        self.guard(identity);query=query or {}
        uncategorized=query.get('uncategorized','0')
        if uncategorized not in ('0','1') or (uncategorized=='1' and (query.get('category') or query.get('id'))):
            raise MiniAppError('invalid_request')
        directory=self.contact_directory()
        page=directory.list_contacts(identity.user_id,query=query.get('query',''),offset=self.workspace_offset(query),
            category_id=self.resolve(identity,'contact_category',query['category']) if query.get('category') else None,
            contact_id=self.resolve(identity,'contact',query['id']) if query.get('id') else None,
            uncategorized=uncategorized=='1')
        connections=self.contact_connections(identity)
        items=[]
        for card in page['items']:
            scopes=[]
            for key in self.contact_scope_keys(identity,card,connections):
                scopes.append({'id':self.opaque(identity,'privacy_recipient',key),
                    'label':f'Подключение {connections.index(key.connection_id)+1}',
                    'pending':key.connection_id not in card['connection_ids']})
            item={'id':self.opaque(identity,'contact',card['contact_id']),'name':card['name'],
                'username':card['username'],'link_state':card['link_state'],
                'confirmed_name':card['confirmed_name'],'private_label':card['private_label'],
                'private_role':card.get('private_role',''),'private_relationship':card.get('private_relationship',''),
                'book_excluded':bool(card.get('book_excluded')),
                'merge_conflict':card.get('merge_conflict',''),
                'category_ids':[self.opaque(identity,'contact_category',value) for value in card['category_ids']],
                'privacy_recipients':scopes,'privacy_recipient_ids':[scope['id'] for scope in scopes]}
            if len(card['connection_ids'])==1:
                key=DialogKey(identity.user_id,card['connection_ids'][0],card['telegram_user_id'])
                item['dialog_id']=self.opaque(identity,'dialog',key)
                speech=self.application.bot_data.get('business_speech')
                if speech is not None:
                    try:
                        preference=speech.store.preference(key)
                        item['voice_reply']={'available':speech.available,'enabled':preference.enabled,'revision':preference.revision}
                    except ValueError:pass
            items.append(item)
        categories=[{'id':self.opaque(identity,'contact_category',item['category_id']),
            'name':item['name'],'count':item['count'],
            'style':item.get('style','auto'),'priority':item.get('priority',100)} for item in page['categories']]
        self.guard(identity)
        return {**{k:page[k] for k in ('total','offset','limit','next_offset','revision')},
            'items':items,'categories':categories,
            'contact_sync':contact_sync_status(identity.user_id),
            'note':'Категории упорядочивают контакты. Доступ к личным сведениям назначается отдельно.'},page['revision']

    def privacy_data(self, identity, query=None):
        self.guard(identity);query=query or {};offset=self.workspace_offset(query)
        directory=self.contact_directory();cards=directory.privacy_candidates(identity.user_id)
        matched={item['contact_id'] for item in directory.privacy_candidates(identity.user_id,query=query.get('query',''))}
        connections=self.contact_connections(identity)
        scope_tokens={connection:self.opaque(identity,'privacy_connection',connection) for connection in connections}
        views={connection:PrivacyVault().overview(identity.user_id,connection) for connection in connections}
        exact=self.privacy_recipient_key(identity,query['id']) if query.get('id') else None
        selected_connection=self.resolve(identity,'privacy_connection',query['connection']) if query.get('connection') else None
        category=self.resolve(identity,'contact_category',query['category']) if query.get('category') else None
        all_recipients=[]
        for card in cards:
            for key in self.contact_scope_keys(identity,card,connections):
                all_recipients.append((key,card))
        visible=[(key,card) for key,card in all_recipients if card['contact_id'] in matched
            and (exact is None or exact==key) and (selected_connection is None or key.connection_id==selected_connection)
            and (category is None or category in card['category_ids'])]
        if exact is not None and not visible:raise MiniAppError('stale',409)
        def base(key,card):
            return {'id':self.opaque(identity,'privacy_recipient',key),'name':card['name'],'username':card['username'],
                'contact_id':self.opaque(identity,'contact',card['contact_id']),
                'connection_id':scope_tokens[key.connection_id],
                'connection_label':f'Подключение {connections.index(key.connection_id)+1}',
                'pending':key.connection_id not in card['connection_ids']}
        recipients=[]
        for key,card in visible[offset:offset+30]:
            view=views[key.connection_id]
            configured=next((item for item in view['recipients'] if item['chat_id']==key.chat_id),{})
            available=[item for item in view['facts'] if item['level']=='public'
                or (configured.get('stealth',False) and key.chat_id in item['allowed_chat_ids'])]
            size=sum(len(item['label'])+len(item['text']) for item in available)
            recipients.append({**base(key,card),'stealth':bool(configured.get('stealth',False)),
                'trusted_group':configured.get('trusted_group','none'),'custom_style':configured.get('custom_style',''),
                'available_fact_ids':[self.opaque(identity,'private_fact',(key.connection_id,item['fact_id'])) for item in view['facts']],
                'revision':view['revision'],'disclosure_chars':size,'disclosure_limit':2400,
                'disclosure_warning':'Справки превышают 2400 символов. Сократите их, чтобы возобновить ответы.' if size>2400 else ''})
        fact_offset=self.workspace_offset({'offset':query.get('fact_offset','0')})
        all_facts=[(connection,item) for connection,view in views.items() for item in view['facts']
            if selected_connection is None or connection==selected_connection]
        # A recipient editor needs all facts in its own connection to preserve
        # grants. The general screen pages facts and only repeats 30 labels per
        # fact; complete opaque grant IDs remain available for an unchanged save.
        if exact is not None:
            all_facts=[(connection,item) for connection,item in all_facts if connection==exact.connection_id]
            fact_offset=0
        fact_limit=40 if exact is not None else 10
        facts=[]
        for connection,item in all_facts[fact_offset:fact_offset+fact_limit]:
                selected=[base(key,card) for key,card in all_recipients
                    if key.connection_id==connection and key.chat_id in item['allowed_chat_ids']]
                facts.append({'id':self.opaque(identity,'private_fact',(connection,item['fact_id'])),
                    'connection_id':scope_tokens[connection],'label':item['label'],'text':item['text'],'level':item['level'],
                    'allowed_recipient_ids':[recipient['id'] for recipient in selected],
                    'selected_recipients':selected[:30] if exact is None else [],
                    'selected_recipients_total':len(selected)})
        version=next(iter(views.values()))['revision'] if views else 0
        if any(v['revision']!=version for v in views.values()):raise MiniAppError('stale',409)
        self.guard(identity)
        return {'recipients':recipients,'facts':facts,'revision':version,
            'facts_total':len(all_facts),'facts_offset':fact_offset,'facts_limit':fact_limit,
            'facts_next_offset':fact_offset+fact_limit if fact_offset+fact_limit<len(all_facts) else None,
            'connections':[{'id':scope_tokens[c],'label':f'Подключение {i+1}'} for i,c in enumerate(connections)],
            'total':len(visible),'offset':offset,'limit':30,'next_offset':offset+30 if offset+30<len(visible) else None,
            'note':'Доступ задаётся только выбранным людям. Для нового контакта применится, когда появится подключённый диалог.'},version

    def storage_data(self, identity, query=None):
        self.guard(identity)
        offset = self.workspace_offset(query or {})
        result = StorageDashboard(Path(storage.DB_PATH).parent).snapshot()
        items = []
        for item in result['items']:
            selected = item.pop('selection')
            items.append({**item, 'id': self.opaque(identity, 'storage_file', selected)})
        result['items'] = items
        try:
            store = self.export_store(identity)
            exports = store.storage_inventory(offset) if store is not None else {'available':False}
            for item in exports.get('items', []):
                selected = item.pop('selection')
                if selected is not None:
                    item['id'] = self.opaque(identity, 'storage_file', selected)
            result['exports'] = exports
        except (ExportError, OSError, sqlite3.Error):
            # Other disk metrics still describe this server when the isolated
            # owner export volume is unavailable. Never substitute zero bytes.
            result['exports'] = {'available':False}
        self.guard(identity)
        # Individual immutable selection identities fence deletion, not volatile disk use.
        return result, 0

    def archive_data(self, identity, query=None):
        snapshots,page = self.workspace_dialog_page(identity,query)
        self.guard(identity)
        with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db:
            total = db.execute('SELECT COUNT(*) FROM messages WHERE sender_id IS NOT NULL').fetchone()[0]
            imported = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='imported_chat_text'").fetchone():
                imported = db.execute('SELECT COUNT(*) FROM imported_chat_text WHERE owner_id=?', (identity.user_id,)).fetchone()[0]
        self.guard(identity)
        return {**page,'messages': total, 'imported_messages': imported,
                'recipients': [{'id': self.opaque(identity, 'dialog', s.key), 'name': s.label or 'Собеседник',
                                'username': s.username} for s in snapshots],
                'max_import_bytes': 16 * 1024 * 1024, 'max_import_records': 5000,
                'note': 'Импорт JSON из Telegram Desktop: выберите личные чаты с людьми. Старую историю Telegram бот самостоятельно получить не может.'}, 0

    @staticmethod
    def contact_error(error):
        code=str(error)
        if code=='contact_owner_denied':return MiniAppError('unauthorized',401)
        if code=='contact_busy':return MiniAppError('busy',409)
        if code in {'contact_stale','contact_unknown','contact_unknown_category','contact_identity_conflict'}:
            return MiniAppError('stale',409)
        return MiniAppError('invalid_request',422)

    async def workspace_screen(self, identity, name, query=None):
        try:
            if name == 'storage':
                return self.storage_data(identity,query)
            if name == 'privacy':
                return self.privacy_data(identity,query)
            if name == 'contacts':
                return self.contacts_data(identity,query)
            return self.archive_data(identity,query)
        except ContactDirectoryError as exc:
            raise self.contact_error(exc) from None
        except PrivacyError as exc:
            raise MiniAppError('stale' if 'stale' in str(exc) else 'unavailable', 409) from None
        except (StorageRefused, OSError, sqlite3.Error):
            raise MiniAppError('unavailable', 503) from None

    async def workspace_action(self, identity, action, payload, expected):
        self.guard(identity)
        try:
            if action.startswith('contact.'):
                directory=self.contact_directory()
                _,actual=self.contacts_data(identity)
                self.expect(expected,actual)
                if action=='contact.name_save':
                    directory.set_name(identity.user_id,self.resolve(identity,'contact',payload.get('id')),payload.get('name'),expected_revision=actual)
                elif action=='contact.voice_reply':
                    from business_speech_store import BusinessSpeechError
                    speech=self.application.bot_data.get('business_speech')
                    if speech is None:raise MiniAppError('unavailable',503)
                    card=directory.list_contacts(identity.user_id,contact_id=self.resolve(identity,'contact',payload.get('id')))['items']
                    if len(card)!=1 or len(card[0]['connection_ids'])!=1:raise MiniAppError('stale',409)
                    key=DialogKey(identity.user_id,card[0]['connection_ids'][0],card[0]['telegram_user_id'])
                    try:
                        speech.store.configure(key,enabled=payload.get('enabled'),expected_revision=payload.get('voice_revision'))
                    except BusinessSpeechError as error:
                        raise MiniAppError('stale' if error.code=='business_speech_stale' else 'invalid_request',409) from None
                    self.guard(identity)
                    return {'message':'Формат сохранён'}
                elif action=='contact.category_save':
                    directory.category_save(identity.user_id,name=payload.get('name'),expected_revision=actual,
                        category_id=self.resolve(identity,'contact_category',payload['id']) if payload.get('id') else None,
                        style=payload.get('style'),priority=payload.get('priority'))
                elif action=='contact.category_delete':
                    directory.category_delete(identity.user_id,self.resolve(identity,'contact_category',payload.get('id')),
                        expected_revision=actual)
                elif action=='contact.category_members':
                    add,remove=payload.get('add_ids',[]),payload.get('remove_ids',[])
                    if not isinstance(add,list) or not isinstance(remove,list) or len(add)+len(remove)>100:
                        raise MiniAppError('invalid_request')
                    directory.category_members(identity.user_id,self.resolve(identity,'contact_category',payload.get('id')),
                        add_ids=[self.resolve(identity,'contact',value) for value in add],
                        remove_ids=[self.resolve(identity,'contact',value) for value in remove],expected_revision=actual)
                elif action=='contact.pick':
                    from owner_contacts import create_contact_pick_link,ContactPickerError
                    username=getattr(self.application.bot,'username',None)
                    if not isinstance(username,str) or re.fullmatch('[A-Za-z0-9_]{5,32}',username) is None:
                        raise MiniAppError('unavailable',503)
                    target=self.resolve(identity,'contact',payload['id']) if payload.get('id') else None
                    try:
                        result=create_contact_pick_link(identity.user_id,target_contact_id=target,
                            connect=lambda:sqlite3.connect(storage.DB_PATH,timeout=2))
                    except ContactPickerError as exc:
                        if str(exc) in {'invalid_owner','owner_changed'}:raise MiniAppError('unauthorized',401) from None
                        if str(exc)=='request_limit':raise MiniAppError('rate_limited',429) from None
                        raise MiniAppError('stale',409) from None
                    self.guard(identity)
                    return {'url':f"https://t.me/{username}?start={result['start_parameter']}",
                        'expires_in':result['expires_in'],'message':'Выберите людей в личном чате секретаря.'}
                else:raise MiniAppError('unsupported')
                self.guard(identity)
                return {'message':'Контакты сохранены. Категории не изменяют доступ к личным сведениям.'}
            if action == 'storage.delete':
                selection = self.resolve(identity, 'storage_file', payload.get('id'))
                if isinstance(selection, ExportCopy):
                    store = self.export_store(identity)
                    if store is None:
                        raise MiniAppError('unavailable',503)
                    store.release_copy(selection)
                    return {'message':'Копия выгрузки удалена. История чата сохранена.'}
                StorageDashboard(Path(storage.DB_PATH).parent).delete(selection)
                return {'message': 'Выбранный файл удалён. Текст переписки сохранён.'}
            _, actual = self.privacy_data(identity)
            self.expect(expected, actual)
            vault = PrivacyVault()
            if action == 'privacy.recipient':
                key = self.privacy_recipient_key(identity,payload.get('id'))
                selected_facts = None
                if 'allowed_fact_ids' in payload:
                    supplied = payload['allowed_fact_ids']
                    if not isinstance(supplied, list) or len(supplied) > 40:
                        raise MiniAppError('invalid_request')
                    selected_facts = []
                    for value in supplied:
                        connection, fact_id = self.resolve(identity, 'private_fact', value)
                        if connection != key.connection_id:
                            raise MiniAppError('invalid_request')
                        selected_facts.append(fact_id)
                vault.set_recipient(key, expected_revision=actual, stealth=payload.get('stealth'),
                    trusted_group=payload.get('trusted_group', 'none'), custom_style=payload.get('custom_style', ''),
                    allowed_fact_ids=selected_facts)
            elif action == 'privacy.fact_save':
                supplied = payload.get('allowed_recipient_ids', [])
                if not isinstance(supplied, list) or len(supplied) > 100:
                    raise MiniAppError('invalid_request')
                keys = [self.privacy_recipient_key(identity,value) for value in supplied]
                if payload.get('id'):
                    connection, fact_id = self.resolve(identity, 'private_fact', payload['id'])
                else:
                    connections=set(self.contact_connections(identity))
                    if payload.get('connection_id'):
                        connection=self.resolve(identity,'privacy_connection',payload['connection_id'])
                        if connection not in connections:raise MiniAppError('stale',409)
                    else:
                        if not connections or (not keys and len(connections)!=1):raise MiniAppError('choose_recipient')
                        connection=keys[0].connection_id if keys else next(iter(connections))
                    fact_id = None
                if any(key.connection_id != connection for key in keys):
                    raise MiniAppError('invalid_request')
                vault.put_fact(identity.user_id, connection, label=payload.get('label'), text=payload.get('text'),
                    level=payload.get('level'), allowed_chat_ids=[key.chat_id for key in keys],
                    fact_id=fact_id, expected_revision=actual)
            elif action == 'privacy.fact_delete':
                connection, fact_id = self.resolve(identity, 'private_fact', payload.get('id'))
                vault.delete_fact(identity.user_id, connection, fact_id, expected_revision=actual)
            else:
                raise MiniAppError('unsupported')
            runtime = self.application.bot_data.get('business_runtime')
            if runtime is not None:
                runtime.reply_control_changed(identity.user_id)
            self.guard(identity)
            return {'message': 'Сохранено. Новые ответы используют обновлённые разрешения.'}
        except PrivacyError as exc:
            raise MiniAppError('stale' if 'stale' in str(exc) else 'invalid_request', 409) from None
        except ContactDirectoryError as exc:
            raise self.contact_error(exc) from None
        except (StorageRefused, ExportError, OSError):
            raise MiniAppError('stale', 409) from None

    async def import_archive(self, identity, raw, recipient_ids, request_id):
        from archive_history import HumanChatMapping, import_telegram_desktop, ArchiveRejected
        from personalization import PersonalizationStore, PersonalizationError
        from dialog_memory import DialogKey
        self.guard(identity)
        if self.lock.locked():
            raise MiniAppError('busy', 409)
        if not isinstance(recipient_ids, list) or not 1 <= len(recipient_ids) <= 200:
            raise MiniAppError('invalid_request')
        mappings = []
        for value in recipient_ids:
            key = self.resolve(identity, 'dialog', value)
            mappings.append(HumanChatMapping(key.owner_id, key.chat_id, key.connection_id, True))
        async with self.lock:
            self.state.claim(identity, request_id, 'archive.import', {'recipients': recipient_ids}, 0)
            def invalidate_inserted(db, inserted):
                self.guard(identity)
                keys=tuple(DialogKey(item.owner_id,item.connection_id,item.chat_id) for item in inserted)
                PersonalizationStore().invalidate_imported_context(db,identity.user_id,keys,
                                                                  event_key=request_id)
                self.guard(identity)
            try:
                result = import_telegram_desktop(raw, owner_id=identity.user_id, mappings=tuple(mappings),
                    connect=lambda: sqlite3.connect(storage.DB_PATH), owner_guard=lambda: self.guard(identity),
                    on_imported=invalidate_inserted)
            except ArchiveRejected:
                raise MiniAppError('archive_invalid', 422) from None
            except PersonalizationError:
                raise MiniAppError('unavailable', 503) from None
            self.guard(identity)
            self.state.finish(identity, request_id)
            return result
