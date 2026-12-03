"""Owner-authenticated export controls. No Telegram session in the main bot."""
import time

from miniapp_auth import MiniAppError
from owner_chat_exports import ExportError, configured_exports


class OwnerExportServiceMixin:
    def export_store(self, identity):
        self.guard(identity)
        return configured_exports(identity.user_id, lambda:bool(self.guard(identity)))

    def export_data(self, identity):
        self.guard(identity)
        try:
            store = self.export_store(identity)
            if store is None:
                return {'available':False,'catalog':[],'chats':[],'jobs':[],
                        'message':'Личные выгрузки ещё не подключены. Нужен отдельный приватный каталог на сервере.'},0
            data = store.status()
            token = lambda chat_id:self.opaque(identity,'owner_export_chat',chat_id)
            names = {c['chat_id']:c['title'] for c in data['chats']}
            catalog = [{'id':token(c['chat_id']),'name':c['title'],'kind':c['kind']} for c in data['catalog']]
            chats = [{'id':token(c['chat_id']),'name':c['title'],'enabled':bool(c['enabled']),
                      'scheduled':bool(c['scheduled'])} for c in data['chats']]
            jobs = [{'id':self.opaque(identity,'owner_export_job',j['job_id']),
                     'name':names.get(j['chat_id'],'Выбранный чат'),'status':'uncertain' if j['sending_parts'] else j['status'],'error':j['error'],
                     'part_count':j['part_count'],'sent_parts':j['sent_parts'] or 0,'cutoff':j['cutoff']}
                    for j in data['jobs']]
            self.guard(identity)
            return {'available':True,'catalog':catalog,'chats':chats,'jobs':jobs,'revision':data['revision'],
                    'message':'Полный доступный текст выбранного чата придёт только вам. Повторять со сводками: 06:00, 15:00, 21:00 МСК. Медиа и доступ других людей не меняются.'},data['revision']
        except ExportError:
            raise MiniAppError('export_unavailable',503) from None

    async def export_action(self, identity, action, payload, expected, request_id):
        self.guard(identity)
        try:
            store = self.export_store(identity)
            if store is None:
                raise MiniAppError('not_ready',503)
            self.expect(expected,store.status()['revision'])
            chat_id = self.resolve(identity,'owner_export_chat',payload.get('id'))
            if action == 'exports.select':
                if set(payload) != {'id','enabled','scheduled'}:
                    raise MiniAppError('invalid_request')
                store.select(chat_id,enabled=payload['enabled'],scheduled=payload['scheduled'],expected=expected)
                result = {'message':'Выбор чата и расписание выгрузок сохранены.'}
            elif action == 'exports.request':
                if set(payload) != {'id'}:
                    raise MiniAppError('invalid_request')
                job = store.request(chat_id,cutoff=time.time(),key='manual:'+str(request_id))
                result = {'message':'Выгрузка поставлена в очередь. Сбор продолжается страницами; готовые части придут вам в Telegram.',
                          'id':self.opaque(identity,'owner_export_job',job)}
            else:
                raise MiniAppError('unsupported')
            self.guard(identity)
            return result
        except ExportError as error:
            code = str(error)
            if code in {'export_stale','export_catalog_stale','export_not_selected'}:
                raise MiniAppError('stale',409) from None
            if code == 'export_owner_denied':
                raise MiniAppError('unauthorized',401) from None
            raise MiniAppError('export_unavailable',503) from None
