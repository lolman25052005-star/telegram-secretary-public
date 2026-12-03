"""Return an explicitly requested unauthenticated URL to its original sender.

Never takes URLs from documents or sends to a third person. Named local/mail
attachments use a separate bounded resolver; Google Drive stays confirmation-only.
"""
from contextlib import closing
from datetime import datetime, timezone
import asyncio
import hashlib
import re
import sqlite3
from urllib.parse import urlsplit

import storage
from public_file_source import PublicFileSource
from official_document_runtime import OfficialDocumentRuntimeMixin
from catalog_file_runtime import CatalogFileRuntimeMixin
from study_library_runtime import StudyLibraryRuntimeMixin
from file_send_policy import requires_confirmation


def requested_public_url(text):
    if not isinstance(text, str) or len(text) > 12000:
        return None
    text = text.strip()
    if len(text) > 2500:
        return None
    # Strip the optional politeness suffix once, before matching; never let
    # overlapping whitespace quantifiers backtrack across an untrusted input.
    text = text.rstrip('.!')
    text = re.sub(r'[, ]+пожалуйста$', '', text, flags=re.I).rstrip()
    # Narrow explicit request, not semantic inference: no mixed task, named
    # third-party recipient, quoted instruction or URL extracted from a file.
    match = re.fullmatch(r'(?:пожалуйста[, ]+)?(?:пришли|отправь|скачай)\s+мне\s+'
        r'(?:(?:этот\s+|эту\s+|это\s+)?(?:файл|фото|фотографию|изображение|документ)\s+)?(https://[^\s<>"\x00-\x20]+)', text, re.I)
    return match.group(1) if match else None


class PublicFileRuntimeMixin(CatalogFileRuntimeMixin, OfficialDocumentRuntimeMixin, StudyLibraryRuntimeMixin):
    async def _public_file_reply(self, context, state, version, snapshot):
        if await self._official_document_reply(context, state, version, snapshot):
            return True
        if await self._study_library_reply(context, state, version, snapshot):
            return True
        if await self._catalog_file_reply(context, state, version, snapshot):
            return True
        if snapshot is None:
            return False
        batch = sorted(state.pending.values(), key=lambda p: p.order)
        if len(batch) != 1:
            return False
        last = batch[-1].message
        if (getattr(last, 'forward_origin', None) is not None or getattr(last,'via_bot',None) is not None
                or getattr(last,'is_automatic_forward',False) or getattr(last,'sender_chat',None) is not None
                or getattr(getattr(last,'from_user',None),'is_bot',True)
                or getattr(getattr(last,'from_user',None),'id',None) != state.key[1]
                or last.chat.id != state.key[1] or last.chat.type != 'private'
                or last.business_connection_id != state.key[0]):
            return False
        text = getattr(last, 'text', None) or getattr(last, 'caption', None)
        url = requested_public_url(text)
        if not url:
            return False
        personal = self._personal_policy(snapshot)
        privacy = self._privacy_snapshot(snapshot)
        # Deterministic file delivery does not require or select an AI model.
        if personal is not None and personal.authority.get('ordinary_reply') is not True:
            return False

        def consume():
            # Discard only the captured request, never a replacement edit or
            # new input that arrived while reading the public file.
            for pending in batch:
                number = pending.message.message_id
                if state.pending.get(number) is pending:
                    state.pending.pop(number, None)
            if not state.pending:
                state.unanswered_since = None

        def authority_current():
            return (self._allowed(state, version) and not state.ingesting
                and self.memory.is_current(snapshot) and self._personal_current(personal)
                and self._privacy_current(privacy, snapshot)
                and all(self._grok_lease_current(state, pending.grok_lease) for pending in batch))

        def current():
            return authority_current() and all(state.pending.get(p.message.message_id) is p for p in batch)

        if not current():
            consume()
            return True
        try:
            authorized = await self._trusted_connection(context, state.key[0], require_reply=True) and current()
        except Exception:
            authorized = False
        if not authorized:
            consume()
            return True
        attempt = hashlib.sha256(f'{state.owner_id}:{state.key}:{last.message_id}'.encode()).hexdigest()
        day = datetime.now(timezone.utc).date().isoformat()
        def finish(status, *, expected=None):
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
                return db.execute('UPDATE public_file_attempts SET state=? WHERE owner_id=? AND attempt=?'
                    + (' AND state=?' if expected is not None else ''),
                    (status,state.owner_id,attempt,*((expected,) if expected is not None else ()))).rowcount > 0
        dispatched = False
        try:
            with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
                db.execute('CREATE TABLE IF NOT EXISTS public_file_attempts(owner_id INTEGER, attempt TEXT, day TEXT, '
                           'state TEXT, PRIMARY KEY(owner_id,attempt))')
                db.execute('BEGIN IMMEDIATE')
                row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                if not row or row[0] != str(state.owner_id): return False
                previous = db.execute('SELECT state FROM public_file_attempts WHERE owner_id=? AND attempt=?',
                                      (state.owner_id,attempt)).fetchone()
                if previous:
                    consume()
                    return True  # Any prior outcome is durable; never retry or claim success.
                if db.execute('SELECT count(*) FROM public_file_attempts WHERE owner_id=? AND day=?',
                              (state.owner_id,day)).fetchone()[0] >= 10: return False
                if not db.execute('INSERT OR IGNORE INTO public_file_attempts VALUES(?,?,?,?)',
                                  (state.owner_id, attempt, day, 'reserved')).rowcount: return False
            # No private text is put in a search engine. Fetch exactly the URL
            # provided by this same interlocutor, without cookies or credentials.
            if not hasattr(self, '_public_file_source'):
                self._public_file_source = PublicFileSource()
            from abuse_limits import admit_work
            admit_work('public_fetch', state.owner_id, state.key[0], state.key[1],
                       'public-file:' + str(last.message_id), size=8*1024*1024)
            fetched = await self._public_file_source.fetch(url, block_drive=True)
            provenance = {'source': 'public', 'original_url': url,
                'source_url': fetched.get('source_url', url)}
            if 'origin_chain' in fetched:
                provenance['origin_chain'] = fetched['origin_chain']
            if requires_confirmation(provenance):
                finish('awaiting_owner', expected='reserved')
                consume()
                await self._private_reply_status_notice(context, state, snapshot, 'file_drive_confirmation')
                return True
            from file_delivery import delivery_kind, send_file
            kind = await delivery_kind(fetched['data'])
            if (not current() or not await self._trusted_connection(context, state.key[0], require_reply=True)
                    or not current()):
                finish('cancelled', expected='reserved')
                consume()
                return True
            if not finish('sending', expected='reserved'):
                consume()
                return True
            consume()
            source_label = fetched.get('source_url', url)
            if len(source_label.encode('utf-16-le')) // 2 > 750:
                source_label = urlsplit(source_label).netloc
            from reply_safety import format_reply
            caption = format_reply(fetched['filename'] + '\nИсточник: ' + source_label
                + '\nАктуальность: версия по ссылке; содержание и дата действия не проверены',
                signature_enabled=not self._signature_hidden(privacy, personal), max_units=1000)
            async def deliver():
                # wait_for schedules a child task; owner input can arrive before
                # it begins. Recheck inside it, not only before scheduling it.
                if not authority_current():
                    return None
                return await send_file(context.bot, chat_id=last.chat.id,
                    business_connection_id=state.key[0], data=fetched['data'], filename=fetched['filename'],
                    caption=caption, kind=kind)
            dispatched = True
            from file_delivery import file_reply_recorder
            record = file_reply_recorder(self, state, snapshot, privacy, personal, last.message_id)
            try:
                sent = await asyncio.wait_for(deliver(), 35)
            except asyncio.CancelledError:
                finish('uncertain', expected='sending')
                raise
            except Exception:
                finish('uncertain', expected='sending')
                return True
            if sent is None:
                finish('cancelled', expected='sending')
                return True
            try:
                finish('sent', expected='sending')
            except Exception:
                pass  # Sending claim survives; uncertain final bookkeeping never retries.
            note = '[Отправлен публичный файл по ссылке собеседника: ' + fetched['filename'] + ']'
            record(sent, note, current=authority_current)
            return True
        except Exception as error:
            # Retain the user's text for the ordinary response. A failed file read
            # is never described as a successful send, and the fetch is not retried.
            from abuse_limits import AbuseRejected
            if str(error) == 'public_file_drive_confirmation':
                consume()
                try:
                    finish('awaiting_owner', expected='reserved')
                    await self._private_reply_status_notice(context, state, snapshot, 'file_drive_confirmation')
                except Exception:
                    pass
                return True
            if isinstance(error, AbuseRejected):
                consume()
                try:
                    finish('limited', expected='reserved')
                    await self._private_reply_status_notice(context, state, snapshot, self._abuse_reason(error))
                except Exception:
                    pass
                return True
            if not dispatched:
                from public_file_source import PublicFileError
                consume()
                try:
                    finish('failed', expected='reserved')
                    from reply_safety import format_reply
                    text = ('Файл больше 8 МБ. Пришли файл меньшего размера или другую ссылку'
                        if isinstance(error, PublicFileError) and str(error) == 'public_file_too_large'
                        else 'Не получилось безопасно получить файл по этой ссылке. Пришли другую ссылку или сам файл')
                    text = format_reply(text, signature_enabled=not self._signature_hidden(privacy, personal))
                    if authority_current() and await self._trusted_connection(context, state.key[0], require_reply=True) and authority_current():
                        await asyncio.wait_for(context.bot.send_message(chat_id=last.chat.id,
                            business_connection_id=state.key[0], text=text, parse_mode=None), 10)
                except Exception:
                    pass  # The claim is terminal even if the one notice was not delivered.
                return True
            return dispatched
