"""Owner-only Gmail file views. Mail contents never enter a Business search."""
import hashlib

from miniapp_auth import MiniAppError
from google_files import GoogleFileSource, GoogleFileError
from file_send_policy import requires_confirmation


class CloudFileServiceMixin:
    def file_sources(self):
        # An existing service object can outlive a disconnected/replaced account.
        # Reuse its local account guard; listing source status does no network I/O.
        from google_service import GoogleServiceError
        service = self.google_service()
        ready = service is not None
        if ready:
            try:
                service._guard()
            except GoogleServiceError:
                ready = False
        return [{'id': 'telegram', 'title': 'Файлы диалогов Telegram', 'status': 'ready'},
                {'id': 'gmail', 'title': 'Вложения Gmail',
                 'status': 'ready' if ready else 'not_connected'},
                {'id': 'drive', 'title': 'Личный диск', 'status': 'not_connected'}]

    def gmail_selection(self, identity, value):
        service = self.google(identity)
        if (not isinstance(value, dict) or value.get('source') != 'gmail'
                or value.get('generation') != service.account.generation):
            raise MiniAppError('stale', 409)
        return service

    def gmail_current(self, identity, value):
        self.gmail_selection(identity, value)
        return True

    def gmail_file_projection(self, identity, value):
        return {'id': self.opaque(identity, 'file', value), 'name': value['filename'],
            'mime_type': value['mime_type'], 'size': value['declared_bytes'], 'source': 'gmail',
            'requires_confirmation': requires_confirmation(value),
            'status': 'registered', 'preview': '', 'can_read': value['readable'], 'can_send': value['readable']}

    async def gmail_files_screen(self, identity, query):
        from miniapp_service import revision
        service = self.google(identity)
        source = GoogleFileSource(service.client)
        if query.get('id'):
            value = self.resolve(identity, 'file', query['id'])
            self.gmail_selection(identity, value)
            self.gmail_current(identity, value)
            digest = self.drafts.get(('gmail_digest',identity.session_id,revision(value)), '')
            cached = self.drafts.get(('gmail_text', identity.session_id, digest), {})
            item = self.gmail_file_projection(identity, value)
            item.update(text=cached.get('text', ''), truncated=cached.get('status') == 'truncated',
                        status='extracted' if cached else 'registered')
            recipient_page, _ = self.recipient_data(identity)
            recipients = recipient_page['recipients']
            return {'file': item, 'recipients': recipients, 'recipient_page': recipient_page,
                'note': 'Вложение Gmail. Чтение и отправка доступны до 8 МиБ; для встроенных в письмо файлов — до 375 КиБ. Файл отправится выбранному человеку сразу по кнопке «Отправить».'}, revision(value)
        search = query.get('search', '')
        if query.get('offset', '0') not in (0, '0') or query.get('dialog'):
            raise MiniAppError('invalid_request')
        generation=service.account.generation
        if not isinstance(search,str) or len(search)>100 or '\x00' in search:raise MiniAppError('invalid_request')
        cached=self.drafts.get(('gmail_search',identity.session_id,generation,search))
        return (cached or {'items':[],'source':'gmail','sources':self.file_sources(),'offset':0,
            'has_more':False,'search':search,'note':'Нажмите «Найти», чтобы обновить список вложений Gmail.'}),0

    async def gmail_file_search(self,identity,payload):
        """Explicit POST: remote search and accounting cannot run on a GET."""
        self.guard(identity)
        if set(payload)!={'search'}:raise MiniAppError('invalid_request')
        search=payload['search']
        if not isinstance(search,str) or len(search)>100 or '\x00' in search:raise MiniAppError('invalid_request')
        service=self.google(identity);generation=service.account.generation
        from abuse_limits import admit_owner_work
        admit_owner_work('gmail_file_search')
        items=await GoogleFileSource(service.client).search(search)
        self.guard(identity)
        if self.google(identity).account.generation!=generation:raise MiniAppError('stale',409)
        result={'items':[self.gmail_file_projection(identity,{**item,'generation':generation}) for item in items],
            'source':'gmail','sources':self.file_sources(),'offset':0,'has_more':False,'search':search,
            'note':'До 20 вложений из последних 20 подходящих писем. Поиск по имени файла. Чтение и отправка запускаются только по кнопке.'}
        keys=[key for key in self.drafts if isinstance(key,tuple) and key[0]=='gmail_search']
        if len(keys)>=10:self.drafts.pop(keys[0],None)
        self.drafts[('gmail_search',identity.session_id,generation,search)]=result
        return result

    async def gmail_file_action(self, identity, action, payload, expected, request_id):
        from miniapp_service import revision
        value = self.resolve(identity, 'file', payload.get('id'))
        service = self.gmail_selection(identity, value)
        from abuse_limits import admit_owner_work
        admit_owner_work('gmail_file_action', size=value['declared_bytes'])
        data = await GoogleFileSource(service.client).read(value['message_id'], value['attachment_id'])
        self.gmail_current(identity, value)
        digest = hashlib.sha256(data).hexdigest()
        known=self.drafts.get(('gmail_digest',identity.session_id,revision(value)), '')
        self.expect(expected, revision(value))
        if known and digest!=known:raise MiniAppError('stale',409)
        if action == 'file.send':
            return await self.send_file_bytes(identity, value, data, payload, expected,
                lambda: self.gmail_current(identity, value), request_id)
        if action not in {'file.read', 'file.analyze'}:
            raise MiniAppError('unsupported')
        from document_reader import read_document
        result = await read_document(data, filename=value['filename'], mime_type=value['mime_type'])
        self.gmail_current(identity, value)
        if result['status'] not in {'ok', 'truncated'}:
            return {'message': 'Этот формат не удалось прочитать. Поддерживаются текстовые PDF, DOCX, TXT, MD и CSV.',
                    'read_status': result['status']}
        # Text cache lives only in this authenticated session. No mail bytes on disk.
        cache_keys = [key for key in self.drafts if isinstance(key, tuple) and key[0] == 'gmail_text']
        if len(cache_keys) >= 20:
            self.drafts.pop(cache_keys[0], None)
        digest_keys=[key for key in self.drafts if isinstance(key,tuple) and key[0]=='gmail_digest']
        if len(digest_keys)>=20:self.drafts.pop(digest_keys[0],None)
        self.drafts[('gmail_digest',identity.session_id,revision(value))]=digest
        self.drafts[('gmail_text', identity.session_id, digest)] = result
        if action == 'file.analyze':
            return await self.analyze_file_text(identity, value, result['text'],
                payload.get('question', 'Кратко разбери содержание файла'), partial=result['status'] == 'truncated',
                source_current=lambda: self.gmail_current(identity, value))
        return {'message': 'Вложение прочитано локально. ИИ не вызывался.', 'read_status': result['status']}


def google_file_error(exc):
    if str(exc) == 'google_file_invalid': return MiniAppError('invalid_request')
    if str(exc) == 'google_file_too_large': return MiniAppError('file_too_large', 413)
    if str(exc) == 'google_file_not_found': return MiniAppError('stale', 409)
    return MiniAppError('unavailable', 503)
