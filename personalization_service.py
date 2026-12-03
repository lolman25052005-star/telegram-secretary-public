"""Owner-only Mini App adapter; public IDs never expose Telegram or database keys."""
import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
import sqlite3
import time
from telegram.error import BadRequest, Forbidden

import storage
from miniapp_auth import MiniAppError, MiniAppCommand
from miniapp_state import fingerprint
from personalization import (PersonalizationStore, PersonalizationError, DraftLease, STYLES, TIMING_FIELDS,
                             DRAFT_TTL_SECONDS, stealth_only)
from privacy_vault import PrivacyVault
from contact_directory import _display_name, _external_username

DRAFT_CONNECTION_SECONDS = 10
DRAFT_SEND_SECONDS = 25
SENT_BOOKKEEPING_WARNING = (
    'Ответ отправлен, но не удалось полностью сохранить его состояние или историю. '
    'Повторная отправка этого черновика заблокирована.'
)
DRAFT_ERRORS = {
    'personalization_stale_expired': 'draft_expired',
    'personalization_stale_revoked': 'draft_revoked',
    'personalization_owner_denied': 'draft_revoked',
    'personalization_unknown_dialogue': 'draft_revoked',
    'personalization_stale_uncertain': 'draft_uncertain',
    'personalization_stale_sent': 'draft_already_sent',
    'personalization_stale_rejected': 'draft_rejected',
    'personalization_stale_failed': 'draft_failed',
    'personalization_stale_missing': 'draft_context_changed',
    'personalization_stale_context': 'draft_context_changed',
    'personalization_stale': 'draft_context_changed',
    'personalization_verification_required': 'draft_document_unverified',
}
DRAFT_REASONS = {
    'draft_expired': 'Срок проверки черновика истёк. Старый ответ не отправляется.',
    'draft_revoked': 'Доступ к этому диалогу или режим ответов отозван.',
    'draft_uncertain': 'Отправка уже началась, но результат не подтверждён. Проверьте диалог; повтор заблокирован.',
    'draft_already_sent': 'Этот ответ уже отправлен.',
    'draft_rejected': 'Этот ответ отклонён.',
    'draft_failed': 'Telegram отклонил отправку. Ответ не отправлен; автоматический повтор отключён.',
    'draft_context_changed': 'Разговор, текст или настройки изменились. Этот ответ больше не отправляется.',
    'draft_paused': 'Секретарь приостановлен. Сначала возобновите его работу.',
}


class PersonalizationServiceMixin:
    def _personal_store(self):
        return PersonalizationStore()

    @staticmethod
    def _timing_revision(lease):
        return int(fingerprint(asdict(lease))[:12], 16)

    async def timing_screen(self, identity, query):
        import secretary_control
        self.guard(identity)
        selected = query.get('id')
        key, snapshot = self._personal_dialog(identity, selected) if selected else (None, None)
        store = self._personal_store().read_only()
        global_settings, selected_settings = store.reply_timing_view(identity.user_id, key)
        effective = {name: getattr(selected_settings, name) for name in TIMING_FIELDS}
        effective.update(wait_for_owner=selected_settings.configured, legacy_timing=not selected_settings.configured)
        stealth = global_settings.global_stealth
        if key is not None:
            privacy, personal = PrivacyVault().snapshot(key), store.snapshot(key)
            stealth = privacy.stealth or (personal.enabled and personal.global_stealth)
        stealth = stealth_only() or stealth
        effective['mode'] = 'stealth' if stealth else 'normal'
        effective['active_wait_seconds'] = (effective['stealth_wait_seconds'] if stealth else
                                            effective['normal_wait_seconds']) if selected_settings.configured else None
        effective['active_owner_pause_seconds'] = (effective['stealth_owner_pause_seconds'] if stealth else
                                                   effective['normal_owner_pause_seconds']) if selected_settings.configured else None
        self.guard(identity)
        version = self._timing_revision(selected_settings)
        return {'available': True, 'ready': True, 'id': selected,
            'name': (snapshot.confirmed_name or snapshot.label or 'Собеседник') if snapshot is not None else None,
            'revision': version, 'global_revision': self._timing_revision(global_settings),
            'configured': selected_settings.configured,
            'global': {name: getattr(global_settings, name) for name in TIMING_FIELDS},
            'overrides': selected_settings.overrides, 'effective': effective,
            'limits': {'wait_min': 0, 'wait_max': 3600, 'wait_step': 1,
                       'burst_min': 0, 'burst_max': 60, 'burst_step': 1},
            'blocked_by_emergency_pause': not secretary_control.enabled()}, version

    async def timing_action(self, identity, payload, expected):
        self.guard(identity)
        if not isinstance(payload, dict) or set(payload) - (TIMING_FIELDS | {'id', 'global_revision'}):
            raise MiniAppError('invalid_request')
        if 'id' in payload and (not isinstance(payload['id'], str) or not payload['id']):
            raise MiniAppError('invalid_request')
        changes = {key: value for key, value in payload.items() if key in TIMING_FIELDS}
        store = self._personal_store()
        key = self._personal_dialog(identity, payload['id'])[0] if payload.get('id') else None
        global_settings, current = store.reply_timing_view(identity.user_id, key)
        self.expect(expected, self._timing_revision(current))
        if key is None:
            store.configure_reply_timing(identity.user_id, expected_revision=current.revision,
                                         expected_effective=current, changes=changes)
        else:
            self.expect(payload.get('global_revision'), self._timing_revision(global_settings))
            store.configure_dialog_timing(key, expected_revision=current.revision,
                expected_global_revision=current.global_revision, expected_effective=current, changes=changes)
        runtime = self.application.bot_data.get('business_runtime')
        if runtime is not None:
            runtime.reply_timing_changed(identity.user_id,
                connection_id=key.connection_id if key is not None else None,
                chat_id=key.chat_id if key is not None else None)
        self.guard(identity)
        return {'message': 'Скорость ответов сохранена. Изменение применяется к новым сообщениям.'}

    def _personal_dialog(self, identity, opaque):
        key = self.resolve(identity, 'dialog', opaque)
        snapshot = self.dialogs.export_snapshot(key)
        if snapshot is None:
            raise MiniAppError('stale', 409)
        return key, snapshot

    def _draft_data(self, identity, key, row, name, username=None):
        lease = DraftLease(key, row['draft_id'], row['policy_revision'], row['context_epoch'],
                           row['version'], row['global_revision'])
        status = self._personal_store().read_only().draft_status(lease)
        current = status == 'current'
        verify = row['metadata']['verification_required']
        enabled = storage.get_setting('auto_reply_enabled') not in {'0', 'false', 'off'}
        blocked = ('draft_paused' if current and not enabled else
                   DRAFT_ERRORS.get(status,'draft_context_changed') if not current else '')
        state = ('expired' if blocked == 'draft_expired' else row['state'])
        return {**{field: row[field] for field in ('body','state','version','created_at','updated_at')},
            'state': state,
            'id': self.opaque(identity, 'personal_draft', lease), 'recipient_name': _display_name(name),
            'recipient_id': self.opaque(identity,'dialog',key), 'recipient_username': _external_username(username),
            'expires_at': row['created_at']+DRAFT_TTL_SECONDS,
            'revision': int(fingerprint(asdict(lease))[:12], 16),
            'can_edit': current, 'can_reject': current,
            'can_send': current and row['state']=='ready' and enabled,
            'requires_verification_ack': verify,
            'doc_verification': 'unavailable' if verify else 'not_needed',
            'blocked_code': blocked, 'blocked_reason': DRAFT_REASONS.get(blocked,''),
            'owner_reviewed_unverified': bool((row.get('owner_review') or {}).get('unverified_source_acknowledged')),
            'body_origin': row.get('body_origin','ai'),
            'task': row['metadata']['task'], 'action': row['metadata']['action']}

    async def personal_screen(self, identity, name, query):
        from provider_clients import available_reply_models
        self.guard(identity)
        store = self._personal_store().read_only()
        try:
            if name == 'timing':
                return await self.timing_screen(identity, query)
            global_settings = store.global_settings(identity.user_id)
            if name == 'drafts' and query.get('id'):
                lease = self.resolve(identity, 'personal_draft', query['id'])
                snapshot = self.dialogs.export_snapshot(lease.key)
                if snapshot is None: raise MiniAppError('stale', 409)
                row = store.get_draft(lease.key, lease.draft_id)
                data = self._draft_data(identity, lease.key, row, snapshot.confirmed_name or snapshot.label or 'Собеседник',snapshot.username)
                return {'available': True, 'ready': True, 'draft': data}, data['revision']
            if name == 'drafts':
                selected = query.get('recipient')
                key = self._personal_dialog(identity,selected)[0] if selected else None
                try:
                    offset = int(query.get('offset','0'))
                except (ValueError,TypeError):
                    raise MiniAppError('invalid_request') from None
                if not 0<=offset<=100000:
                    raise MiniAppError('invalid_request')
                pending = store.pending_drafts(identity.user_id,key=key,offset=offset)
                items = [self._draft_data(identity,row['key'],row,row['label'] or 'Собеседник',row['username'])
                         for row in pending['items']]
                return {'available':True,'ready':True,**pending,'items':items},0
            selected = query.get('id') if name == 'personalization' else query.get('recipient')
            snapshots,page = ([self._personal_dialog(identity, selected)[1]],{}) if selected else self.workspace_dialog_page(identity,query)
            if selected:
                snapshot = snapshots[0]
                policy = store.snapshot(snapshot.key)
                safe = {key: getattr(policy, key) for key in ('enabled','style','parameters','authority',
                    'special_state','special_expires_at','profile','global_revision',
                    'stealth_model','stealth_model_override','category_style')}
                safe['effective_style'] = policy.prompt_style
                groups = {}
                for category in ('observed','desired'):
                    groups[category + '_examples'] = [
                        {'id': self.opaque(identity, 'style_example', (snapshot.key, item['example_id'])),
                         'text': item['text'], 'style': item['style'], 'approved': bool(item['approved']),
                         'origin': item['source']}
                        for style in sorted(STYLES) for item in store.examples(snapshot.key, style=style,
                            category=category, approved_only=False, limit=4)]
                return {'available': True, 'ready': True, 'id': selected, 'reply_models': available_reply_models(),
                    'name': snapshot.confirmed_name or snapshot.label or 'Собеседник', 'policy': safe, 'revision': policy.revision,
                    'calibration': store.calibration_prompt(snapshot.key),
                    'adaptation': store.adaptation_view(snapshot.key), **groups}, policy.revision
            recipients = []
            for snapshot in snapshots:
                policy = store.snapshot(snapshot.key)
                recipients.append({'id': self.opaque(identity, 'dialog', snapshot.key),
                    'name': snapshot.confirmed_name or snapshot.label or 'Собеседник', 'username': snapshot.username,
                    'enabled': policy.enabled, 'style': policy.style, 'special_state': policy.special_state})
            timing = store.global_reply_timing(identity.user_id)
            global_data = {k: v for k, v in asdict(global_settings).items() if k != 'owner_id'}
            global_data.update(normal_wait_seconds=timing.normal_wait_seconds,
                               stealth_wait_seconds=timing.stealth_wait_seconds,
                               normal_owner_pause_seconds=timing.normal_owner_pause_seconds,
                               stealth_owner_pause_seconds=timing.stealth_owner_pause_seconds,
                               timing_auto_enabled=timing.auto_enabled, timing_configured=timing.configured)
            return {'available': True, 'ready': True, 'revision': global_settings.revision,
                'stealth_only': stealth_only(),
                'global': global_data,
                'stealth_model': global_settings.stealth_model, 'stealth_model_ready': True, 'reply_models': available_reply_models(),
                'recipients': recipients,**page}, global_settings.revision
        except PersonalizationError as error:
            if str(error)=='personalization_unavailable':
                raise MiniAppError('unavailable',503) from None
            raise MiniAppError('stale', 409) from None

    async def personal_action(self, identity, action, payload, expected, request_id):
        self.guard(identity)
        store = self._personal_store()
        try:
            if action == 'timing.configure':
                return await self.timing_action(identity, payload, expected)
            if action == 'personalization.global':
                if set(payload) - {'enabled','global_stealth','signature_enabled','stealth_model'}:
                    raise MiniAppError('invalid_request')
                current = store.global_settings(identity.user_id)
                self.expect(expected, current.revision)
                store.configure_global(identity.user_id, expected_revision=current.revision,
                    enabled=payload.get('enabled'), global_stealth=payload.get('global_stealth'),
                    signature_enabled=payload.get('signature_enabled'),
                    stealth_model=payload.get('stealth_model'))
            elif action.startswith('personalization.'):
                key, snapshot = self._personal_dialog(identity, payload.get('id'))
                policy = store.snapshot(key)
                self.expect(expected, policy.revision)
                if action == 'personalization.configure':
                    manual = payload.get('manual_activation', False)
                    style = payload.get('style')
                    if manual:
                        if style == 'troll':
                            from xai_runtime import grok_ready
                            if not grok_ready(): raise MiniAppError('not_ready', 503)
                        token = self.state.confirmation(identity, action, payload, expected)
                        if token is not None:
                            return {'confirmation': {'token': token,
                                'message': 'Включить выбранный стиль для этого человека на 20 минут?'}}
                    store.configure(key, expected_revision=policy.revision,
                        enabled=payload.get('enabled'), style=style, parameters=payload.get('parameters'),
                        authority=payload.get('authority'), manual_activation=manual,
                        expires_at=time.time() + 1200 if manual else None,
                        stealth_model=payload.get('stealth_model'))
                elif action == 'personalization.calibration_answer':
                    style = policy.style if policy.style in STYLES else 'friendly'
                    store.record_calibration_answer(key, expected_revision=policy.revision,
                                                   style=style, text=payload.get('text'))
                elif action == 'personalization.calibration_finish':
                    store.finish_calibration(key, expected_revision=policy.revision)
                elif action == 'personalization.adaptation':
                    if set(payload) != {'id','enabled'} or type(payload.get('enabled')) is not bool:
                        raise MiniAppError('invalid_request')
                    store.configure_adaptation(key,enabled=payload['enabled'],expected_revision=policy.revision)
                elif action == 'personalization.adaptation_rollback':
                    if set(payload) != {'id','version'} or type(payload.get('version')) is not int:
                        raise MiniAppError('invalid_request')
                    store.rollback_adaptation(key,payload['version'],expected_revision=policy.revision)
                elif action == 'personalization.example_delete':
                    if set(payload) != {'id','example_id'}:
                        raise MiniAppError('invalid_request')
                    example_key, example_id = self.resolve(identity,'style_example',payload.get('example_id'))
                    if example_key != key:
                        raise MiniAppError('stale',409)
                    store.delete_example(key,example_id,expected_revision=policy.revision)
                elif action == 'personalization.example_approve':
                    if set(payload) != {'id', 'example_id'}:
                        raise MiniAppError('invalid_request')
                    example_key, example_id = self.resolve(identity, 'style_example', payload.get('example_id'))
                    if example_key != key:
                        raise MiniAppError('stale', 409)
                    # Only the owner's desired wording shown in this card can
                    # become a style example. Historical/AI text and observations
                    # never acquire owner provenance through this action.
                    example = next((item for style in sorted(STYLES)
                        for item in store.examples(key, style=style, category='desired',
                            approved_only=False, limit=4) if item['example_id'] == example_id), None)
                    if example is None or example['approved'] or example['source'] not in {'owner', 'owner_edit'}:
                        raise MiniAppError('stale', 409)
                    store.approve_example(key, example_id, expected_revision=policy.revision)
                else:
                    raise MiniAppError('unsupported')
            elif action.startswith('draft.'):
                try:
                    lease = self.resolve(identity, 'personal_draft', payload.get('id'))
                    self.expect(expected, int(fingerprint(asdict(lease))[:12], 16))
                except MiniAppError as error:
                    if error.code=='stale':
                        raise MiniAppError('draft_context_changed',409) from None
                    raise
                status = store.draft_status(lease)
                if status != 'current':
                    raise MiniAppError(DRAFT_ERRORS.get(status,'draft_context_changed'),409)
                if action == 'draft.edit':
                    body = payload.get('text')
                    if not isinstance(body, str) or len(body.encode('utf-16-le')) > 7000:
                        raise MiniAppError('invalid_request')
                    store.update_draft(lease, body,owner_edited=True)
                elif action == 'draft.reject':
                    store.reject_draft(lease)
                elif action == 'draft.send':
                    if set(payload)-{'id','confirmation_token','acknowledge_unverified_source'}:
                        raise MiniAppError('invalid_request')
                    acknowledged = payload.get('acknowledge_unverified_source',False)
                    if type(acknowledged) is not bool:
                        raise MiniAppError('invalid_request')
                    row = store.get_draft(lease.key, lease.draft_id)
                    if row['metadata']['verification_required'] and not acknowledged:
                        raise MiniAppError('draft_document_unverified',409)
                    snapshot = self.dialogs.export_snapshot(lease.key)
                    try:
                        token = self.state.confirmation(identity, action, payload, expected)
                    except MiniAppError as error:
                        if error.code=='stale':
                            raise MiniAppError('draft_confirmation_expired',409) from None
                        raise
                    if token is not None:
                        return {'confirmation': {'token': token, 'message':
                            'Отправить этому собеседнику показанный текст после твоей проверки?'}}
                    if snapshot is None: raise MiniAppError('draft_revoked', 409)
                    return await self._send_personal_draft(identity, store, lease,
                        acknowledge_unverified_source=acknowledged)
                elif action == 'draft.feedback':
                    tags = {'use','old','too_soft','too_harsh','not_mine','good_meaning_wrong_form'}
                    tag = payload.get('tag')
                    if tag not in tags: raise MiniAppError('invalid_request')
                    store.rate_draft(lease,tag)
                    return {'message':'Оценка манеры сохранена. Черновик можно отправить после проверки.'}
                else:
                    raise MiniAppError('unsupported')
            else:
                raise MiniAppError('unsupported')
            runtime = self.application.bot_data.get('business_runtime')
            if runtime is not None and action.startswith('personalization.'):
                if action == 'personalization.example_approve':
                    runtime.dialog_changed(identity.user_id, key.connection_id, key.chat_id)
                else:
                    runtime.reply_control_changed(identity.user_id)
            self.guard(identity)
            return {'message': 'Сохранено' if action != 'draft.send' else 'Ответ отправлен'}
        except PersonalizationError as error:
            code = DRAFT_ERRORS.get(str(error),'unavailable') if action.startswith('draft.') else 'stale'
            raise MiniAppError(code,503 if code=='unavailable' else 409) from None

    async def _send_personal_draft(self, identity, store, lease, *, acknowledge_unverified_source=False):
        import secretary_control
        from archive_profiles import record_assistant_reply
        key = lease.key
        from academic_integration import configured_store, invalidate_pending
        academic = configured_store(key.owner_id, lambda: bool(self.guard(identity)))
        if not invalidate_pending(academic, self.dialogs, key):
            raise MiniAppError('draft_revoked',409)
        privacy = PrivacyVault().snapshot(key)
        policy = store.snapshot(key)
        runtime = self.application.bot_data.get('business_runtime')
        connection_epoch = getattr(runtime,'_catalog_connection_epoch',None)
        def rights_current():
            return (self.application.bot_data.get('business_runtime') is runtime
                    and getattr(runtime,'_catalog_connection_epoch',None)==connection_epoch)
        try:
            connection = await asyncio.wait_for(
                self.application.bot.get_business_connection(key.connection_id),
                timeout=DRAFT_CONNECTION_SECONDS)
        except Exception:
            # No durable send claim or Telegram send has happened at this stage.
            raise MiniAppError('draft_connection_unavailable', 503) from None
        self.guard(identity)
        rights = getattr(connection, 'rights', None)
        can_reply = getattr(rights, 'can_reply', False) if rights is not None else getattr(connection, 'can_reply', False)
        if (getattr(connection,'id',None) != key.connection_id
                or getattr(getattr(connection,'user',None),'id',None) != key.owner_id
                or getattr(connection,'is_enabled',False) is not True or can_reply is not True
                or not rights_current()):
            raise MiniAppError('draft_revoked', 409)
        if not secretary_control.enabled():
            raise MiniAppError('draft_paused',409)
        status = store.draft_status(lease)
        if status != 'current':
            raise MiniAppError(DRAFT_ERRORS.get(status,'draft_context_changed'),409)
        if not PrivacyVault().is_current(privacy):
            raise MiniAppError('draft_revoked',409)
        body = store.claim_send(lease, owner_confirmed=True,
            acknowledge_unverified_source=acknowledge_unverified_source)
        dispatch_started = False
        def record_stopped():
            try:
                if dispatch_started:
                    store.finish_delivery(lease,outcome='uncertain')
                else:
                    store.cancel_send(lease)
            except Exception:
                # The committed sending claim itself already prevents replay.
                pass
        async def guarded_send():
            nonlocal dispatch_started
            # wait_for schedules a new task: recheck after that scheduling gap,
            # then enter the Telegram call without any intervening await.
            self.guard(identity)
            if not secretary_control.enabled():
                raise MiniAppError('draft_paused',409)
            if not invalidate_pending(academic, self.dialogs, key):
                raise MiniAppError('draft_revoked',409)
            if not rights_current() or not PrivacyVault().is_current(privacy):
                raise MiniAppError('draft_revoked',409)
            if not store.policy_current(policy) or not store.send_claim_current(lease):
                raise MiniAppError('draft_context_changed',409)
            dispatch_started = True
            return await self.application.bot.send_message(chat_id=key.chat_id,
                business_connection_id=key.connection_id,text=body,parse_mode=None,
                disable_web_page_preview=True)
        try:
            sent = await asyncio.wait_for(guarded_send(),timeout=DRAFT_SEND_SECONDS)
        except asyncio.CancelledError:
            record_stopped()
            raise
        except MiniAppError:
            record_stopped()
            raise
        except (BadRequest, Forbidden):
            # Telegram returned an explicit rejection for the single send.
            # This differs from a timeout where delivery may have succeeded.
            # Terminal state remains one-way; no automatic retry is possible.
            try:
                if dispatch_started:
                    store.finish_delivery(lease,outcome='failed')
                else:
                    store.cancel_send(lease)
            except Exception:
                pass  # The committed sending claim still blocks a replay.
            raise MiniAppError('draft_failed',409) from None
        except Exception:
            record_stopped()
            raise MiniAppError('draft_uncertain' if dispatch_started else 'draft_connection_unavailable',503) from None
        warning = False
        try:
            warning = store.finish_delivery(lease, outcome='sent') is not True
        except Exception:
            warning = True
        try:
            stamp = getattr(sent, 'date', None) or datetime.now(timezone.utc)
            record_assistant_reply(key.owner_id, key.connection_id, key.chat_id, sent.message_id, body,
                stamp.isoformat(), origin='assistant_owner_approved', connect=lambda: sqlite3.connect(storage.DB_PATH),
                owner_guard=lambda: self.guard(identity))
            if store.policy_current(policy) and PrivacyVault().is_current(privacy):
                self.dialogs.remember(key, sent.message_id, 'assistant', body)
        except Exception:
            warning = True
        result = {'message': 'Ответ отправлен', 'delivery_state': 'sent'}
        if warning:
            result.update(message=SENT_BOOKKEEPING_WARNING, warning='sent_bookkeeping_incomplete')
        return result
