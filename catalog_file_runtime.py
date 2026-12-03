"""One named attachment to the requesting person; never an unrestricted agent.

Automatic delivery is restricted to the exact requesting business conversation.
Other sources require the owner's explicit file selection and approval.
"""
import asyncio
from dataclasses import dataclass
import hashlib
import re
import unicodedata

from abuse_limits import AbuseRejected, admit_work
from dialog_memory import DialogKey
from file_service import archived_bytes, catalog
from google_files import GoogleFileSource
from official_document_runtime import _claim, _finish, _origin
from file_request_review import FileRequestReviews, PEER_REPLY


@dataclass(frozen=True)
class NamedFileRequest:
    filename: str
    source: str = 'all'


def requested_catalog_file(text):
    if not isinstance(text, str) or len(text) > 300 or '\n' in text or '\r' in text:
        return None
    match = re.fullmatch(
        r'\s*(?:пожалуйста[, ]+)?(?:пришли|отправь)\s+мне\s+'
        r'(?:файл|документ|фото|фотографию|изображение)\s+(.+?)'
        r'(?:\s+(из\s+(?:telegram|телеграма?|gmail|почты)|с\s+(?:google\s+диска|гугл\s*диска)))?'
        r'\s*', text, re.I)
    if not match:
        return None
    name = match.group(1)
    # Deliberately no paths, globbing, filenames inferred from prose or commands.
    if (name.startswith(('"', "'", '«', '`')) or any(c in name for c in ':/\\*?<>|\x00')
            or re.search(r'\s+(?:и|а\s+также)\s+(?:файл|документ|фото|фотографию|изображение)\s+', name, re.I)
            or not re.fullmatch(r'.+\.[A-Za-z0-9]{1,12}', name)
            or any(unicodedata.category(c) in {'Cc', 'Cf', 'Cs'} for c in name)):
        return None
    from file_catalog import normalize_exact_filename
    try:
        name = normalize_exact_filename(name)
    except ValueError:
        return None
    origin = (match.group(2) or '').casefold()
    source = ('telegram' if 'telegram' in origin or 'телеграм' in origin else
              'gmail' if 'gmail' in origin or 'почты' in origin else
              'drive' if origin else 'all')
    return NamedFileRequest(name, source)


def _item_version(item):
    return tuple(item.get(key) for key in ('owner_id', 'connection_id', 'chat_id', 'message_id',
        'asset_id', 'source_revision', 'revision', 'status', 'archived', 'filename',
        'mime_type', 'declared_bytes', 'media_type', 'content_sha256'))


class CatalogFileRuntimeMixin:
    def _catalog_store(self):
        return catalog()

    def _catalog_google(self, context):
        from google_runtime import current_service, RUNTIME_KEY
        application = context.application
        service = current_service(application)
        if service is None and application.bot_data.get(RUNTIME_KEY) is not None:
            raise ValueError('file_source_unavailable')
        return service

    async def _catalog_file_reply(self, context, state, version, snapshot):
        if snapshot is None:
            return False
        batch = sorted(state.pending.values(), key=lambda value: value.order)
        if len(batch) != 1 or not _origin(batch[0].message, state):
            return False
        pending = batch[0]
        message = pending.message
        request = requested_catalog_file(getattr(message, 'text', None))
        if request is None:
            return False
        personal, privacy = self._personal_policy(snapshot), self._privacy_snapshot(snapshot)
        def epoch():
            getter=getattr(self,'connection_epoch',None)
            return getter(state.key[0]) if callable(getter) else getattr(self,'_catalog_connection_epoch',0)
        connection_epoch = epoch()
        # Deterministic file delivery does not require or select an AI model.
        if personal is not None and personal.authority.get('ordinary_reply') is not True:
            return False

        def consume():
            if state.pending.get(message.message_id) is pending:
                state.pending.pop(message.message_id, None)
            if not state.pending:
                state.unanswered_since = None

        def current():
            return (self._allowed(state, version) and not state.ingesting
                and epoch() == connection_epoch
                and state.pending.get(message.message_id) is pending
                and self.memory.is_current(snapshot) and self._personal_current(personal)
                and self._privacy_current(privacy, snapshot)
                and self._grok_lease_current(state, pending.grok_lease))

        async def target_current():
            return bool(current() and await self._trusted_connection(context, state.key[0],
                        require_reply=True) and current())

        try:
            if not await target_current():
                consume()
                return True
        except Exception:
            consume()
            return True
        attempt = hashlib.sha256(f'catalog:{state.owner_id}:{state.key}:{message.message_id}'.encode()).hexdigest()
        try:
            claim = _claim(state.owner_id, attempt)
        except Exception:
            consume()
            return True
        if claim != 'new':
            consume()
            if claim == 'limited':
                await self._private_reply_status_notice(context, state, snapshot, 'abuse_limit')
            return True

        stage = 'reserved'
        selected, source_snapshot, service, store, data = None, None, None, None, None
        response = ''
        sent_record = None
        from file_delivery import file_reply_recorder
        record = file_reply_recorder(self, state, snapshot, privacy, personal, message.message_id)
        source_check = lambda: True
        lookup_current = lambda: True
        try:
            admit_work('catalog_search', state.owner_id, state.key[0], state.key[1],
                       'catalog-search:' + str(message.message_id))
            candidates = []
            if request.source in {'all', 'telegram'}:
                store = self._catalog_store()
                # Scope before lookup, then independently validate every result.
                candidates = [{**item, 'source': 'telegram'} for item in
                    store.find_exact(state.owner_id, request.filename,
                        connection_id=state.key[0], chat_id=state.key[1])
                    if (item.get('owner_id'),item.get('connection_id'),item.get('chat_id')) ==
                       (state.owner_id,state.key[0],state.key[1])]
            if not current(): return True
            if len(candidates) == 1:
                item=candidates[0]
                if (item.get('archived') and item['status'] in {'registered','extracted'}
                        and 0 < item['declared_bytes'] <= 8*1024*1024):
                    selected=item
            if selected is None:
                FileRequestReviews().create(self._dialog_key(state),message.message_id,
                    request.filename,request.source,control_revision=getattr(snapshot,'control_revision',0))
                # Identical for absent, ambiguous and private sources. No Gmail
                # search, headers, existence check or bytes on peer authority.
                response=PEER_REPLY
            else:
                source_snapshot=self.memory.export_snapshot(self._dialog_key(state))
                captured=_item_version(selected)
                def telegram_current():
                    fresh=store.get(state.owner_id,selected['asset_id'])
                    return (source_snapshot is not None and not source_snapshot.excluded
                        and self.memory.is_current(source_snapshot) and fresh is not None
                        and (fresh.get('owner_id'),fresh.get('connection_id'),fresh.get('chat_id')) ==
                            (state.owner_id,state.key[0],state.key[1])
                        and _item_version(fresh)==captured)
                source_check=telegram_current
                if (not source_check() or not await self._trusted_connection(context,
                        state.key[0],require_reply=False) or not current() or not source_check()):
                    return True
                admit_work('catalog_file_read',state.owner_id,state.key[0],state.key[1],
                    'catalog-read:'+str(message.message_id),size=selected['declared_bytes'])
                data=await archived_bytes(selected)
                if (not current() or not source_check() or not await self._trusted_connection(context,
                        state.key[0],require_reply=False) or not current() or not source_check()):
                    return True

            if data is not None:
                if (type(data) is not bytes or len(data) != selected['declared_bytes']
                        or not 0 < len(data) <= 8 * 1024 * 1024
                        or selected.get('content_sha256') and hashlib.sha256(data).hexdigest() != selected['content_sha256']):
                    raise ValueError('file_changed')
                from file_delivery import delivery_kind, send_file
                admit_work('file_delivery', state.owner_id, state.key[0], state.key[1],
                           'catalog-delivery:' + str(message.message_id), size=len(data))
                kind = await delivery_kind(data)
                if not current() or not source_check():
                    return True
            if (selected is not None and data is not None and selected['source'] == 'telegram'
                    and not await self._trusted_connection(context, selected['connection_id'], require_reply=False)):
                return True
            if not await target_current() or not source_check() or not lookup_current():
                return True
            if not _finish(state.owner_id, attempt, 'reserved', 'sending'):
                return True
            stage = 'sending'
            async def deliver():
                if not current() or not source_check() or not lookup_current():
                    return None
                if data is not None:
                    from reply_safety import format_reply
                    caption=format_reply('Файл из этого диалога',
                        signature_enabled=not self._actual_stealth(privacy,personal),max_units=1024)
                    return await send_file(context.bot, data=data, filename=selected['filename'],
                        chat_id=state.key[1], business_connection_id=state.key[0], kind=kind,caption=caption)
                return await context.bot.send_message(chat_id=state.key[1], business_connection_id=state.key[0],
                    text=response, parse_mode=None, disable_web_page_preview=True)
            if response:
                from reply_safety import format_reply
                response=format_reply(response,signature_enabled=not self._actual_stealth(privacy,personal))
            if data is not None or response:
                sent = await asyncio.wait_for(deliver(), 35)
                if sent is None:
                    return True
                note = ('[Отправлен файл: ' + selected['filename'] + ']' if data is not None else response)
                sent_record = (sent, note)
                if _finish(state.owner_id, attempt, stage, 'sent'):
                    stage = 'sent'
            return True
        except AbuseRejected as error:
            await self._private_reply_status_notice(context, state, snapshot, self._abuse_reason(error))
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            # No AI fallback pretending delivery succeeded and no private provider
            # errors in chat/logs. The owner sees a bounded generic status only.
            if current():
                await self._private_reply_status_notice(context, state, snapshot, 'file_unavailable')
            return True
        finally:
            if stage != 'sent':
                try:
                    _finish(state.owner_id, attempt, stage, 'uncertain' if stage == 'sending' else 'cancelled')
                except Exception:
                    pass
            try:
                if sent_record is not None:
                    sent, note = sent_record
                    record(sent, note, current=current,
                           takeover_note='В этом диалоге отправлен файл.' if data is not None else None)
            finally:
                consume()
