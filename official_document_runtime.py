"""Official public regulations: same-dialogue delivery, never private discovery.

The resolver selects a current listing, not legal applicability. Model output
cannot select a source/recipient, authorize a send, or confirm a document's force.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import logging
import re
import sqlite3
import time

import storage
from abuse_limits import AbuseRejected, RequestScope, bind_scope
from official_documents import (OfficialDocumentResolver, debt_attempt_information_reply, debt_question_with_attachment,
                                canonical_debt_attempt_question, debt_deadline_information_reply, regulation_followup,
                                regulation_request_batch)
from personalization import SemanticDecision
from reply_safety import (format_reply, requires_owner_commitment, contains_identity_denial,
                          IDENTITY_REPLY, decision_reply)

logger = logging.getLogger(__name__)


def _claim(owner, attempt):
    day = datetime.now(timezone.utc).date().isoformat()
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        db.execute('CREATE TABLE IF NOT EXISTS public_file_attempts(owner_id INTEGER, attempt TEXT, day TEXT, '
                   'state TEXT, PRIMARY KEY(owner_id,attempt))')
        db.execute('BEGIN IMMEDIATE')
        row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
        if not row or row[0] != str(owner):
            return 'denied'
        if db.execute('SELECT 1 FROM public_file_attempts WHERE owner_id=? AND attempt=?',
                      (owner, attempt)).fetchone():
            return 'duplicate'
        if db.execute('SELECT count(*) FROM public_file_attempts WHERE owner_id=? AND day=?',
                      (owner, day)).fetchone()[0] >= 10:
            return 'limited'
        db.execute('INSERT INTO public_file_attempts VALUES(?,?,?,?)', (owner, attempt, day, 'reserved'))
        return 'new'


def _finish(owner, attempt, expected, state):
    with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
        return db.execute('UPDATE public_file_attempts SET state=? WHERE owner_id=? AND attempt=? AND state=?',
                          (state, owner, attempt, expected)).rowcount == 1


def _origin(message, state, *, transcribed_voice=False):
    return (getattr(message, 'forward_origin', None) is None and getattr(message, 'via_bot', None) is None
        and not getattr(message, 'is_automatic_forward', False) and getattr(message, 'sender_chat', None) is None
        and not getattr(getattr(message, 'from_user', None), 'is_bot', True)
        and getattr(getattr(message, 'from_user', None), 'id', None) == state.key[1]
        and message.chat.id == state.key[1] and message.chat.type == 'private'
        and message.business_connection_id == state.key[0]
        and not any(getattr(message, key, None) for key in ('document', 'photo', 'video', 'audio'))
        and (transcribed_voice or not (getattr(message, 'voice', None) or getattr(message, 'video_note', None))))


def _source_payload(document):
    return json.dumps({key: getattr(document, key) for key in
        ('title', 'source_url', 'index_url', 'checked_at', 'currentness', 'excerpt', 'partial')},
        ensure_ascii=False, separators=(',', ':'))


def _caption(document, *, signature=False):
    checked = datetime.fromtimestamp(document.checked_at, timezone.utc).strftime('%d.%m.%Y')
    prefix = document.title[:150] + '\n\nОфициальный каталог, проверено ' + checked + '.\n'
    suffix = '\nДействующая редакция отдельно не подтверждена.'
    value = prefix + document.source_url + suffix
    formatted=format_reply(value,signature_enabled=signature,max_units=1000)
    if formatted is None:
        value = prefix + document.index_url + suffix
        formatted=format_reply(value,signature_enabled=signature,max_units=1000)
    return formatted


def _legacy_description_allowed(analysis):
    """Even with style personalisation off, a legal/application claim stays blocked."""
    try:
        value = analysis.semantic_decision
        value = value.model_dump() if hasattr(value, 'model_dump') else value
        decision = SemanticDecision.parse(value)
        return (decision.action == 'ordinary_reply' and not decision.verification_required
                and decision.verification == 'not_needed' and not decision.requires_owner_decision
                and analysis.requires_owner_decision is False)
    except (AttributeError, TypeError, ValueError):
        return False


class OfficialDocumentRuntimeMixin:
    async def _official_document_reply(self, context, state, version, snapshot):
        if snapshot is None:
            return False
        batch = sorted(state.pending.values(), key=lambda item: item.order)
        # Only one already-authorized voice transcript, and only the narrow
        # reference-count question. This enables lookup/text explanation, never
        # a file-send request inferred from ASR or a second transcription call.
        voice_question = (canonical_debt_attempt_question(batch[0].text)
            if len(batch) == 1 and getattr(batch[0].message, 'voice', None) is not None else None)
        voice_information = voice_question is not None
        if not batch or any(not _origin(item.message, state, transcribed_voice=voice_information) for item in batch):
            return False
        pending = batch[-1]
        message = pending.message
        texts = [item.text if voice_information else getattr(item.message, 'text', None) for item in batch]
        paired_question = None if voice_information else debt_question_with_attachment(texts)
        question = texts[0] if voice_information else paired_question or regulation_request_batch(texts)
        followup = None
        privacy = self._privacy_snapshot(snapshot)
        key = getattr(snapshot, 'key', None)
        first_named_reply = False
        if (getattr(key, 'owner_id', None) == state.owner_id
                and (getattr(key, 'connection_id', None), getattr(key, 'chat_id', None)) == state.key):
            retained = getattr(snapshot, 'retained', ())
            if privacy is not None and getattr(privacy, 'managed', False):
                fence = privacy.history_after_sequence
                retained = tuple(entry for entry in retained if entry.sequence > fence)
            first_named_reply = not any(entry.role == 'assistant' and (
                not entry.text.startswith('[Отправлен публичный документ:') or '\n\n' in entry.text)
                for entry in retained)
            followup = regulation_followup(texts, retained)
        if followup is not None:
            question = followup.question
        if question is None or any(item.grok_lease != pending.grok_lease for item in batch):
            return False
        personal = self._personal_policy(snapshot)
        document = None
        lease = pending.grok_lease
        # Public-file authority is independent of the selected AI model. The
        # explanatory request still resolves the owner's explicit mode normally.
        if personal is not None and personal.authority.get('ordinary_reply') is not True:
            return False

        # A category-authorized student need not ask to search the study chats.
        # Ordinary organisational questions go through that existing contextual
        # analysis before any public-file claim/lookup. An explicit regulation,
        # file request or verified-document follow-up keeps the official path.
        explicit_public = (canonical_debt_attempt_question(question) is not None
            or bool(re.search(r'положени|правил|порядок|устав|документ|'
                r'официальн|по\s+закону|действующ\w*\s+норм',question,re.I)))
        if (followup is None and not explicit_public and getattr(self,'academic_retrieval',None) is not None):
            from academic_retrieval import resolve_academic_query
            if resolve_academic_query(question).text:
                evidence=self.academic_retrieval(snapshot,'')
                if not isinstance(evidence,str) and getattr(evidence,'access',False) is True:
                    # The ordinary path repeats all source/privacy/history and
                    # freshness guards, and is the only path allowed to send.
                    return False

        def consume():
            for item in batch:
                if state.pending.get(item.message.message_id) is item:
                    state.pending.pop(item.message.message_id, None)
            if not state.pending:
                state.unanswered_since = None

        academic_current = None
        def current():
            return (self._allowed(state, version) and not state.ingesting
                and self._academic_current(academic_current)
                and all(state.pending.get(item.message.message_id) is item for item in batch)
                and self.memory.is_current(snapshot) and self._personal_current(personal)
                and self._privacy_current(privacy, snapshot)
                and self._grok_lease_current(state, lease)
                and (document is None or document.status != 'found'
                     or 0 <= time.time() - document.checked_at <= 120))

        async def authorized():
            if not current():
                return False
            try:
                return bool(await self._trusted_connection(context, state.key[0], require_reply=True) and current())
            except Exception:
                return False

        if not await authorized():
            consume()
            return True
        attempt = hashlib.sha256(f'official:{state.owner_id}:{state.key}:{message.message_id}'.encode()).hexdigest()
        try:
            claimed = _claim(state.owner_id, attempt)
        except Exception:
            consume()
            return True
        if claimed != 'new':
            consume()
            if claimed == 'limited':
                await self._private_reply_status_notice(context, state, snapshot, 'abuse_limit')
            return True
        scope = RequestScope(state.owner_id, state.key[0], state.key[1], 'official:' + str(message.message_id))
        sent_records = []
        from file_delivery import file_reply_recorder
        record = file_reply_recorder(self, state, snapshot, privacy, personal, message.message_id)
        completed_analysis = None
        stage = 'reserved'
        answer_caption = None
        full_answer_in_caption = False
        document_sent = False

        async def begin_send():
            nonlocal stage
            if not await authorized():
                return False
            if stage == 'reserved':
                if not _finish(state.owner_id, attempt, 'reserved', 'sending'):
                    return False
                stage = 'sending'
            return True

        async def send_document():
            if not current():
                return None
            from file_delivery import send_file
            return await send_file(context.bot, data=document.data, filename=document.filename,
                chat_id=state.key[1], business_connection_id=state.key[0],
                caption=answer_caption or _caption(document, signature=not self._signature_hidden(privacy, personal)))

        async def send_text():
            if not current():
                return None
            return await context.bot.send_message(chat_id=state.key[1], business_connection_id=state.key[0],
                text=reply, parse_mode=None, disable_web_page_preview=True)

        try:
            if not hasattr(self, '_official_documents'):
                self._official_documents = OfficialDocumentResolver()
            with bind_scope(scope):
                if followup is None:
                    document = await self._official_documents.resolve(voice_question or question, scope=scope)
                else:
                    document = await self._official_documents.resolve(question, scope=scope,
                                                                      source_url=followup.source_url)
            if not current():
                _finish(state.owner_id, attempt, stage, 'cancelled')
                return True
            reply = ''
            logistics = ''
            if (getattr(self, 'academic_retrieval', None) is not None
                    and canonical_debt_attempt_question(question) is not None):
                from official_documents import _complete_debt_clause, retake_schedule_query
                if document.status != 'found' or _complete_debt_clause(document) is None:
                    from academic_conversation import retake_announcement
                    evidence = self.academic_retrieval(snapshot, retake_schedule_query(question))
                    guard = getattr(evidence, 'current', None)
                    if callable(guard):
                        academic_current = guard
                        if not current():
                            return True
                        logistics = retake_announcement(evidence)
            if document.status == 'ambiguous':
                options = [value[:150] for value in document.options[:4]]
                reply = 'Уточни, пожалуйста, какое положение нужно: ' + '; '.join(options) + '?'
            elif document.status != 'found':
                reply = ('Не удалось надёжно найти нужный документ в официальном каталоге. '
                         'Пришли точное название положения или ссылку на него.')
                if logistics:
                    reply = 'По положению число попыток пока подтвердить не могу.\n\n' + logistics
            else:
                # Evidence expires within this one operation. Do not label a cached
                # listing as a new verification after waiting for an AI slot.
                if not 0 <= time.time() - document.checked_at <= 120:
                    raise ValueError('official_source_stale')
                grounded_reply = debt_deadline_information_reply(question, document, now=time.time())
                if grounded_reply is None:
                    grounded_reply = debt_attempt_information_reply(question, document, now=time.time())
                if grounded_reply is not None:
                    if logistics:
                        grounded_reply += '\n\n' + logistics
                    if followup is not None or voice_information:
                        grounded_reply = grounded_reply.removeprefix('Положение прикреплено. ')
                    name = getattr(snapshot, 'confirmed_name', '')
                    if first_named_reply and name:
                        from dialog_request import DialogRequest
                        DialogRequest('Имя', recipient_name=name)
                        grounded_reply = name + ', ' + grounded_reply[:1].lower() + grounded_reply[1:]
                    if paired_question:
                        # One Telegram message delivers both requested items. A new
                        # question cannot cancel just the answer after the PDF lands.
                        answer_caption = format_reply(grounded_reply, max_units=1024,
                            signature_enabled=not self._signature_hidden(privacy, personal))
                        full_answer_in_caption = answer_caption is not None
                        if not full_answer_in_caption:
                            compact = debt_attempt_information_reply(question, document, now=time.time(), compact=True)
                            answer_caption = format_reply(compact, max_units=1024,
                                signature_enabled=not self._signature_hidden(privacy, personal))
                if followup is None and not voice_information:
                    # Deliver a newly requested file before AI. A follow-up
                    # or informational voice request must not send attachments.
                    if not await begin_send():
                        return True
                    sent = await asyncio.wait_for(send_document(), 35)
                    if sent is None:
                        return True
                    caption_confirmed = bool(answer_caption and getattr(sent, 'caption', None) == answer_caption)
                    if full_answer_in_caption and caption_confirmed:
                        # Telegram acknowledged the complete answer. A concurrent
                        # pause/clear can cancel memory updates, not undo delivery.
                        if not _finish(state.owner_id, attempt, stage, 'sent'):
                            return True
                        stage = 'sent'
                    note = ('[Отправлен публичный документ: ' + document.title[:150]
                        + '; источник ' + document.source_url + ']')
                    if caption_confirmed:
                        note += '\n\n' + answer_caption
                    if not record(sent, note, current=current, source_current=academic_current):
                        return True
                    refreshed = self._dialog_snapshot(state)
                    if not self._same_delivery_controls(snapshot, refreshed):
                        return True
                    snapshot = refreshed
                    if not current():
                        return True
                    document_sent = True
                    if full_answer_in_caption and caption_confirmed:
                        return True
                if not await authorized():
                    return True
                reply = ('Документ найден в официальном каталоге. Текст для пояснения сейчас '
                         'не удалось прочитать; вывод о содержании делать не буду.')
                if grounded_reply is not None:
                    # This literal source answer is independent of an AI's
                    # conservative owner-decision label. It neither verifies
                    # legal applicability nor sends an unverified model draft.
                    reply = grounded_reply
                if grounded_reply is None and document.excerpt:
                    try:
                        async with self.ai_slots:
                            if not current():
                                return True
                            with bind_scope(scope):
                                prepared = await self._await_analysis(question, state, version, snapshot,
                                    official_document=_source_payload(document), document_sent=document_sent)
                        from business_runtime import PreparedDialogAnalysis, safe_reply
                        if not isinstance(prepared, PreparedDialogAnalysis):
                            raise ValueError('official_analysis_unbound')
                        prior_snapshot = snapshot
                        snapshot = prepared.snapshot
                        personal = prepared.personal_policy
                        privacy = prepared.privacy_lease
                        decision = prepared.personal_decision
                        academic_current = prepared.academic_current
                        # Only the runtime's verified atomic semantic stop may
                        # release the old Grok lease. User changes still fail CAS.
                        if (lease is not None and decision is not None
                                and (decision.metadata.stop_requested or decision.metadata.serious_topic)
                                and getattr(prior_snapshot, 'style', None) == lease.style
                                and getattr(snapshot, 'style', None) == 'normal'
                                and snapshot.control_revision == prior_snapshot.control_revision + 1
                                and snapshot.revision == prior_snapshot.revision + 1
                                and snapshot.global_revision == prior_snapshot.global_revision):
                            lease = None
                        if not current():
                            return True
                        snapshot = self._store_public_document_analysis(state, snapshot, privacy,
                                                                       message, prepared.value)
                        if not current():
                            return True
                        completed_analysis = prepared.value
                        if contains_identity_denial(prepared.value.suggested_reply):
                            reply = IDENTITY_REPLY
                        elif (prepared.value.requires_owner_decision is True
                                or requires_owner_commitment(prepared.value.suggested_reply)):
                            await self._force_owner_draft(context,state,snapshot,personal,privacy,
                                                          batch,prepared.value)
                            reply = decision_reply(question)
                        elif decision is not None and decision.draft_only:
                            if prepared.value.suggested_reply:
                                draft = self._personal_draft(state, batch, decision, prepared.value.suggested_reply)
                                await self._show_personal_draft(context,state,snapshot,draft,batch,decision,privacy)
                            reply = ('Прикладываю документ из официального каталога. '
                                     'Вывод по твоей ситуации требует дополнительной проверки.')
                        elif decision is not None or _legacy_description_allowed(prepared.value):
                            answer = safe_reply(prepared.value,
                                harsh=getattr(snapshot, 'style', 'normal') in {'mock','aggressive','aggressive_mock'},
                                stealth=self._signature_hidden(privacy, personal),
                                owner_style=personal is not None and personal.enabled)
                            if answer:
                                reply = answer
                            else:
                                reply = 'Прикладываю документ. Надёжное пояснение сейчас подготовить не удалось.'
                        else:
                            reply = ('Прикладываю документ из официального каталога. '
                                     'Для автоматического пояснения нужна проверка полномочий и содержания ответа.')
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # A failed model never claims it read/verified a norm. The
                        # fetched public document may still be delivered without AI.
                        reply = 'Прикладываю документ. Надёжное пояснение сейчас подготовить не удалось.'
                if not current() or not 0 <= time.time() - document.checked_at <= 120:
                    return True

            if not await begin_send():
                return True
            if reply:
                if followup is not None or voice_information:
                    reply = reply.replace('Прикладываю документ', 'По указанному документу').replace(
                        'Положение прикреплено.', 'По указанному положению:')
                # Templates and grounded extractive answers obey the same
                # persisted footer setting as model-generated explanations.
                reply = format_reply(reply,signature_enabled=not self._signature_hidden(privacy,personal))
            if reply and len(reply.encode('utf-16-le')) // 2 <= 3500:
                sent = await asyncio.wait_for(send_text(), 15)
                if sent is None:
                    return True
                sent_records.append((sent, reply))
            if _finish(state.owner_id, attempt, stage, 'sent'):
                stage = 'sent'
            return True
        except AbuseRejected as error:
            await self._private_reply_status_notice(context, state, snapshot, self._abuse_reason(error))
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # Source/network/parser failures disclose no URL errors or private
            # material. No paid retry or ordinary-model fallthrough is scheduled.
            logger.warning('Public regulation reply interrupted during %s (%s)', stage, type(error).__name__)
            return True
        finally:
            if stage != 'sent':
                try:
                    _finish(state.owner_id, attempt, stage, 'uncertain' if stage == 'sending' else 'cancelled')
                except Exception:
                    pass
            # Preserve each confirmed outgoing item even if a subsequent text
            # send was uncertain. Never record the unconfirmed explanation.
            try:
                for sent, note in sent_records:
                    record(sent, note, current=current, source_current=academic_current)
            except Exception:
                pass
            finally:
                try:
                    if completed_analysis is not None:
                        await self._notify_public_document_analysis(context, state, version, snapshot,
                            privacy, personal, message, completed_analysis)
                finally:
                    consume()
