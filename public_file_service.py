"""Explicit owner URL input only; no crawling or model-selected network calls."""
import hashlib

from miniapp_auth import MiniAppError
from public_file_source import PublicFileSource
from file_send_policy import requires_confirmation


class PublicFileServiceMixin:
    def public_source(self):
        # One source keeps its two-request semaphore across concurrently opened
        # owner screens. Recreating it per fetch would bypass that bound.
        if not hasattr(self, '_public_file_source'):
            self._public_file_source = PublicFileSource()
        return self._public_file_source

    async def public_file_open(self, identity, payload):
        self.guard(identity)
        from abuse_limits import admit_owner_work
        admit_owner_work('public_fetch', size=8*1024*1024)
        source = await self.public_source().fetch(payload.get('url'))
        self.guard(identity)
        value = {'source': 'public', 'url': source['source_url'], 'filename': source['filename'],
            'original_url': source['origin_chain'][0], 'origin_chain': source['origin_chain'],
            'mime_type': source['mime_type'], 'declared_bytes': len(source['data']),
            'content_sha256': hashlib.sha256(source['data']).hexdigest()}
        return {'id': self.opaque(identity, 'file', value), 'message': 'Файл по ссылке доступен.'}

    async def public_file_bytes(self, identity, value):
        self.guard(identity)
        from abuse_limits import admit_owner_work
        admit_owner_work('public_fetch', size=8*1024*1024)
        source = await self.public_source().fetch(value['original_url'])
        self.guard(identity)
        if (hashlib.sha256(source['data']).hexdigest() != value['content_sha256']
                or source['filename'] != value['filename'] or source['mime_type'] != value['mime_type']
                or source['source_url'] != value['url'] or source['origin_chain'] != value['origin_chain']):
            raise MiniAppError('stale', 409)
        return source['data']

    async def public_file_screen(self, identity, query):
        from miniapp_service import revision
        value = self.resolve(identity, 'file', query.get('id'))
        self.guard(identity)
        cached = self.drafts.get(('public_text', identity.session_id, value['content_sha256']), {})
        recipient_page, _ = self.recipient_data(identity)
        return {'file': {'id': query['id'], 'name': value['filename'], 'source': 'public',
            'mime_type': value['mime_type'], 'size': value['declared_bytes'],
            'status': 'extracted' if cached else 'registered', 'can_read': True, 'can_send': True,
            'requires_confirmation': requires_confirmation(value),
            'text': cached.get('text', ''), 'truncated': cached.get('status') == 'truncated'},
            'recipients': recipient_page['recipients'], 'recipient_page': recipient_page,
            'note': 'Показаны сведения последнего открытия; перед чтением или отправкой файл будет проверен снова. Файл получен по указанной вами HTTPS-ссылке без входа в аккаунт. Содержимое сайта не проверено на достоверность. '
                + ('Источник связан с Google Drive: перед отправкой потребуется подтверждение.' if requires_confirmation(value)
                   else 'Файл отправится выбранному человеку сразу по кнопке «Отправить».')}, revision(value)

    async def public_file_action(self, identity, action, payload, expected, request_id):
        from miniapp_service import revision
        value = self.resolve(identity, 'file', payload.get('id'))
        self.expect(expected, revision(value))
        data = await self.public_file_bytes(identity, value)
        if action == 'file.send':
            return await self.send_file_bytes(identity, value, data, payload, expected, lambda: self.guard(identity), request_id)
        if action not in {'file.read','file.analyze'}:
            raise MiniAppError('unsupported')
        from abuse_limits import admit_owner_work
        admit_owner_work('public_parse', size=len(data))
        from document_reader import read_document
        result = await read_document(data, filename=value['filename'], mime_type=value['mime_type'])
        self.guard(identity)
        if result['status'] not in {'ok','truncated'}:
            return {'message': 'Формат не поддерживается для извлечения текста.', 'read_status': result['status']}
        keys = [k for k in self.drafts if isinstance(k, tuple) and k[0] == 'public_text']
        if len(keys) >= 10: self.drafts.pop(keys[0], None)
        self.drafts[('public_text', identity.session_id, value['content_sha256'])] = result
        if action == 'file.analyze':
            return await self.analyze_file_text(identity, value, result['text'],
                payload.get('question','Кратко разбери содержание файла'), partial=result['status'] == 'truncated',
                source_current=lambda: self.guard(identity))
        return {'message': 'Текст прочитан на сервере. ИИ не вызывался.', 'read_status': result['status']}
