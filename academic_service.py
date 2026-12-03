"""Authenticated Mini App management for the optional academic collection."""
from academic_knowledge import AcademicError, SOURCES as HISTORICAL_SOURCES
from miniapp_auth import MiniAppError


class AcademicServiceMixin:
    """Host supplies academic_store(identity), guard/opaque/resolve/expect.

    A None store means disabled/unprovisioned. This adapter never creates a
    Telegram session, discovers chats or sends to any source/destination.
    """
    def academic_data(self,identity,query=None):
        self.guard(identity)
        store=self.academic_store(identity)
        if store is None:
            return {'available':False,'revision':0,'sources':[],'catalog':[],
                    'message':'Сбор выключен. Нужны отдельное подключение вашего Telegram и выбор учебных чатов.'},0
        try:
            status=store.status()
            sources=store.sources()
            catalog=store.catalog()
            tokens={item['chat_id']:self.opaque(identity,'academic_chat',item['chat_id']) for item in catalog}
            for source in sources:
                tokens.setdefault(source['source_id'],self.opaque(identity,'academic_chat',source['source_id']))
                tokens.setdefault(source['destination_id'],self.opaque(identity,'academic_chat',source['destination_id']))
            catalog_rows=[{'id':tokens[i['chat_id']],'name':i['title'],'kind':i['kind'],
                          'destination_allowed':i['chat_id']<0 or i['chat_id']==identity.user_id} for i in catalog]
            items=[]
            for source in sources:
                publishers=set(store.known_publishers(source['source_id']))|set(source['publishers'])
                if source['source_id'] not in publishers:
                    publishers.add(source['source_id'])
                items.append({'id':tokens[source['source_id']],'name':source['title'],'destination_id':tokens[source['destination_id']],
                    'destination_name':next((c['title'] for c in catalog if c['chat_id']==source['destination_id']),'Выбранный чат'),
                    'destination_allowed':source['destination_id']<0 or source['destination_id']==identity.user_id,
                    'enabled':source['enabled'],'source_revision':source['revision'],'last_success':source['last_success'],
                    'last_error':source['last_error'],'cursor':source['cursor'],'rule':source['rule'],
                    'initialized':bool(source['initialized']),'start_mode':source['start_mode'],
                    'publisher_ids':[self.opaque(identity,'academic_publisher',(source['source_id'],p)) for p in source['publishers']],
                    'publishers':[{'id':self.opaque(identity,'academic_publisher',(source['source_id'],p)),
                        'name':'Публикация от имени источника' if p==source['source_id'] else f'Автор {p}'} for p in sorted(publishers)]})
            query=query or {}
            access=store.category_access()
            categories=self.academic_categories(identity) if hasattr(self,'academic_categories') else []
            category_access=[{'id':self.opaque(identity,'academic_category',c['category_id']),'name':c['name'],
                              'source_ids':[tokens[s] for s in access.get(c['category_id'],[]) if s in tokens]}
                             for c in categories]
            recipient=None
            if query.get('recipient'):
                key=self.privacy_recipient_key(identity,query['recipient'])
                if key.owner_id!=identity.user_id:
                    raise MiniAppError('unauthorized',401)
                policy=store.policy_for(key)
                recipient={'id':query['recipient'],'source_ids':[tokens[s] for s in policy['source_ids'] if s in tokens],
                           'groups':policy['groups'],'courses':policy['courses'],
                           'historical_sources':policy['historical_sources']}
            self.guard(identity)
            return {'available':True,'revision':status['revision'],'sources':items,'catalog':catalog_rows,
                    'category_access':category_access,'owner_source_ids':[tokens[s] for s in (store.owner_sources() or ()) if s in tokens],
                    'recipient':recipient,'raw_count':status['raw_count'],'facts_count':status['facts_count'],
                    'outbox':status['outbox'],'metrics':status['metrics'],
                    'historical_catalog':[{'id':key,'name':value[1]} for key,value in HISTORICAL_SOURCES.items()],
                    'note':'Выбранные учебные чаты используются только для владельца и явно разрешённых категорий. Остальным контактам исходная переписка недоступна.'},status['revision']
        except AcademicError:
            raise MiniAppError('academic_unavailable',503) from None

    async def academic_action(self,identity,action,payload,expected,request_id=None):
        self.guard(identity)
        store=self.academic_store(identity)
        if store is None:
            raise MiniAppError('not_ready',503)
        try:
            self.expect(expected,store.status()['revision'])
            affected=()
            if action in ('academic.category_access_save','academic.owner_access_save'):
                expected_keys={'source_ids','category_id'} if action=='academic.category_access_save' else {'source_ids'}
                if set(payload)!=expected_keys or not isinstance(payload['source_ids'],list) or len(payload['source_ids'])>30:
                    raise MiniAppError('invalid_request')
                sources=[self.resolve(identity,'academic_chat',s) for s in payload['source_ids']]
                category_id=None
                if action=='academic.category_access_save':
                    category_id=self.resolve(identity,'academic_category',payload['category_id'])
                    categories=self.academic_categories(identity)
                    if category_id not in {c['category_id'] for c in categories}:
                        raise MiniAppError('stale',409)
                store.save_context_access(sources,expected_revision=expected,category_id=category_id)
            elif action=='academic.source_save':
                allowed={'id','destination_id','enabled','rule','publisher_ids'}
                if set(payload)-{'import_history'}!=allowed or type(payload['enabled']) is not bool or not isinstance(payload['publisher_ids'],list) or len(payload['publisher_ids'])>50 or type(payload.get('import_history',False)) is not bool:
                    raise MiniAppError('invalid_request')
                source_id=self.resolve(identity,'academic_chat',payload['id'])
                affected=store.affected_recipients([source_id])
                destination_id=self.resolve(identity,'academic_chat',payload['destination_id'])
                catalog={i['chat_id']:i for i in store.catalog()}
                existing=next((s for s in store.sources() if s['source_id']==source_id),None)
                # A browser cannot invent Telegram IDs or turn a personal chat
                # into an academic source. New IDs come only from discovery.
                if (not existing and (source_id not in catalog or catalog[source_id]['kind'] not in ('group','channel'))
                        or destination_id not in catalog and (not existing or existing['destination_id']!=destination_id)):
                    raise MiniAppError('stale',409)
                publishers=[]
                for token in payload['publisher_ids']:
                    scope,publisher=self.resolve(identity,'academic_publisher',token)
                    if scope!=source_id:
                        raise MiniAppError('invalid_request')
                    publishers.append(publisher)
                store.configure(source_id,title=existing['title'] if existing else catalog[source_id]['title'],
                    destination_id=destination_id,enabled=payload['enabled'],rule=payload['rule'],publishers=publishers,
                    import_history=payload.get('import_history',False),
                    expected_revision=existing['revision'] if existing else None,expected_policy_revision=expected)
            elif action=='academic.source_delete':
                if set(payload)!={'id'}:
                    raise MiniAppError('invalid_request')
                source_id=self.resolve(identity,'academic_chat',payload['id'])
                affected=store.affected_recipients([source_id])
                source=next((s for s in store.sources() if s['source_id']==source_id),None)
                if source is None:
                    raise MiniAppError('stale',409)
                store.forget_source(source_id,expected_revision=source['revision'],expected_policy_revision=expected)
            elif action=='academic.access_save':
                if set(payload)-{'historical_sources'}!={'recipient','source_ids','groups','courses'} or not isinstance(payload['source_ids'],list) or len(payload['source_ids'])>30:
                    raise MiniAppError('invalid_request')
                key=self.privacy_recipient_key(identity,payload['recipient'])
                if key.owner_id!=identity.user_id:
                    raise MiniAppError('unauthorized',401)
                # Resolve against current selected contact metadata too, not a
                # token retained after removing an account from the directory.
                page,_=self.privacy_data(identity,{'id':payload['recipient']})
                if not page['recipients']:
                    raise MiniAppError('stale',409)
                sources=[self.resolve(identity,'academic_chat',s) for s in payload['source_ids']]
                store.grant(key,source_ids=sources,groups=payload['groups'],courses=payload['courses'],expected_revision=expected,
                            historical_sources=payload.get('historical_sources',[]))
                affected=(key,)
            else:
                raise MiniAppError('unsupported')
            self.guard(identity)
            if affected:
                # Host clears derived dialogue memory/archive retrieval fences;
                # a failure leaves durable pending markers blocking any reply.
                self.academic_invalidate(affected)
            runtime=self.application.bot_data.get('business_runtime')
            if runtime is not None:
                runtime.reply_control_changed(identity.user_id)
            return {'message':'Учебные источники и доступ обновлены','revision':store.status()['revision']}
        except AcademicError as error:
            code=str(error)
            if code=='collector_stale_settings':
                raise MiniAppError('stale',409) from None
            if code=='collector_disable_before_delete':
                raise MiniAppError('academic_disable_first',409) from None
            raise MiniAppError('academic_invalid_settings',422) from None
