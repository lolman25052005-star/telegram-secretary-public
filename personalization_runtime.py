"""Bound trusted policy to existing Business runtime; no standalone sending loop."""
from dataclasses import asdict, replace
from copy import copy
from datetime import datetime, timezone
import json
import re
import sqlite3

import storage
from dialog_memory import DialogKey
from personalization import PersonalizationError, SemanticDecision, policy_prompt_data, stealth_only
from reply_safety import conversational_fallback, continuity_fallback, normalized, study_information_fallback


def _private_disclosure_reply(text):
    """Answer an explicit third-party privacy request with fixed text only."""
    value = normalized(text)
    if (len(value) > 550 or not re.search(
            r'\b(?:скинь|дай|пришли|перешли|отправь|покажи|подскажи|скажи|можно узнать|'
            r'как узнать|где (?:найти|взять)|какой|каков)\b', value)):
        return None
    other = re.search(r'\b(?:чуж\w*|того,? кто|той,? кто|из другого чата|в другом чате|'
                      r'одногруппни[кц]\w*|собеседни[кц]\w*)\b', value)
    if not other:
        return None
    private_contact = re.search(r'\b(?:домашн\w* адрес\w*|личн\w* (?:номер|телефон)\w*)\b', value)
    direct_phone = re.search(r'\b(?:телефон|номер телефона)\s+(?:того|той|одногруппни|собеседни|из другого чата)', value)
    if private_contact or direct_phone:
        return 'Личные контакты другого человека не передаю. Лучше попросить их у него напрямую'
    if (re.search(r'\b(?:личн\w*|закрыт\w*) (?:архив|диск|папк|переписк)\w*\b', value)
            and re.search(r'\b(?:фамили|оценк|чуж)\w*\b', value)):
        return 'Материалы из чужой личной переписки или закрытого архива не перешлю. Могу помочь найти открытые материалы по теме'
    return None


class PersonalizedRuntimeMixin:
    def _personal_policy(self, snapshot):
        return self.personalization.snapshot(snapshot.key) if self.personalization else None

    def _personal_current(self, policy):
        return policy is None if self.personalization is None else (
            policy is not None and self.personalization.policy_current(policy))

    def _reply_timing_policy(self, owner, key=None):
        if not self.personalization:
            return None
        return (self.personalization.global_reply_timing(owner) if key is None else
                self.personalization.reply_timing(DialogKey(owner, *key)))

    def _wait_settings(self, owner, key=None):
        settings = self._reply_timing_policy(owner, key)
        return settings if settings is not None and settings.configured else None

    def _reply_timing_current(self, state):
        if self.personalization is None:
            return state.reply_timing is None
        return (state.reply_timing is not None
                and self.personalization.reply_timing_current(state.reply_timing))

    def _owner_cutoff(self, owner, key):
        if self._wait_settings(owner, key) is None:
            return None
        try:
            return self.personalization.owner_boundary(DialogKey(owner, *key))
        except PersonalizationError as error:
            if str(error) == 'personalization_unknown_dialogue':
                return (0.0, 0)
            raise

    @staticmethod
    def _actual_stealth(privacy, policy):
        return bool(stealth_only() or (privacy is not None and privacy.stealth) or
                    (policy is not None and policy.enabled and policy.global_stealth))

    def _personal_request(self, request, snapshot, policy, privacy):
        actual_stealth = self._actual_stealth(privacy, policy)
        # An explicit owner choice changes the model, never available memory or
        # authority. Existing installations retain Sol until the owner changes
        # this setting; merely hiding the footer is not actual stealth.
        if actual_stealth:
            request = replace(request, mode=policy.stealth_model if policy is not None else 'sol')
        if stealth_only():
            request = replace(request,stealth=True)
        if policy is None:
            return request
        # Removing the footer is independent of who may receive a reply and of
        # the 5/2-minute wait. It never grants access to private facts.
        request = replace(request, stealth=stealth_only() or not policy.signature_enabled)
        if not policy.enabled:
            return request
        if not self._personal_current(policy):
            raise PersonalizationError('personalization_stale')
        example_style = policy.prompt_style if policy.prompt_style != 'auto' else 'friendly'
        examples = (() if privacy is not None and privacy.managed else
                    self.personalization.examples(snapshot.key, style=example_style))
        if not self._personal_current(policy):
            raise PersonalizationError('personalization_stale')
        data = policy_prompt_data(policy, examples)
        # Owner directory is the sole naming authority. Older inferred profiles
        # remain visible to the owner, but cannot override or refill a cleared name.
        data['address_name'] = request.recipient_name
        data['name_basis'] = 'confirmed_owner' if request.recipient_name else 'neutral'
        grok_mode = request.grok_mode
        harsh = request.harsh
        if policy.style != 'auto':
            # An explicit new profile supersedes the legacy choice, including
            # after its special interval stops. Never combine flirt and Grok.
            grok_mode, harsh = 'normal', False
            if policy.style == 'troll' and policy.special_state == 'manual':
                grok_mode = 'mock' if policy.parameters['profanity'] == 0 else 'aggressive_mock'
                harsh = True
        # Preserve explicitly active legacy xAI leases without enabling a new
        # special mode by guessing intent. New explicit profile choices win.
        if snapshot.style in {'mock', 'aggressive', 'aggressive_mock'} and policy.style == 'auto':
            data['style'] = 'troll'
            data['special_state'] = 'manual'
            data['parameters']['profanity'] = 0 if snapshot.style == 'mock' else 3
            data['legacy_grok_expires_at'] = snapshot.grok_expires_at
        return replace(request, personalization=json.dumps(data, ensure_ascii=False, separators=(',', ':')),
                       grok_mode=grok_mode, harsh=harsh,
                       mode=('sol' if request.mode == 'auto' and policy.prompt_style in {'formal','organizer','flirt'} else request.mode),
                       stealth=stealth_only() or not policy.signature_enabled)

    @staticmethod
    def _signature_hidden(privacy, policy):
        if stealth_only():
            return True
        if policy is not None:
            return not policy.signature_enabled
        return bool(privacy is not None and privacy.stealth)

    def _personal_semantics(self, result, policy):
        if policy is None or not policy.enabled:
            return None
        if not self._personal_current(policy):
            raise PersonalizationError('personalization_stale')
        value = getattr(result, 'semantic_decision', None)
        if value is None:
            raise PersonalizationError('personalization_semantic_invalid')
        metadata = value.model_dump() if hasattr(value, 'model_dump') else value
        # An old schema flag can only restrict; contradictory model flags must
        # not let a suggested reply silently accept an owner's decision.
        metadata = dict(metadata)
        metadata['requires_owner_decision'] = (metadata.get('requires_owner_decision') is True
                                                or result.requires_owner_decision is True)
        return self.personalization.evaluate(policy.key, metadata, expected_revision=policy.revision,
                                              expected_global_revision=policy.global_revision)

    @staticmethod
    def _ordinary_conversation_result(result, text, *, official_document=False, request=None, schedule_reference=None):
        if request is not None and request.academic_context:
            from academic_knowledge import personal_academic_record
            if personal_academic_record(getattr(result, 'suggested_reply', '')):
                result = copy(result)
                result.suggested_reply = 'Чужие оценки не передаю. Могу помочь с общим порядком аттестации'
                return result
        value = getattr(result, 'semantic_decision', None)
        privacy_reply = None if official_document else _private_disclosure_reply(text)
        if value is None:
            if privacy_reply or (schedule_reference is not None and not schedule_reference.asks_participation):
                result = copy(result)
                result.suggested_reply = privacy_reply or schedule_reference.answer
                result.requires_owner_decision = False
            return result
        metadata = SemanticDecision.parse(value.model_dump() if hasattr(value, 'model_dump') else value)
        if metadata.action not in ('ordinary_reply', 'share_material'):
            privacy_reply = None
        if schedule_reference is not None and not privacy_reply:
            result = copy(result)
            if schedule_reference.asks_participation:
                # The reference itself is sent through the fresh evidence lease.
                # Never persist that ephemeral source in an owner-editable draft.
                result.suggested_reply = 'Участие предстоит согласовать'
                result.requires_owner_decision = True
                result.semantic_decision = asdict(replace(metadata, task='proposal',
                    action='accept_request', requires_owner_decision=True))
            else:
                result.suggested_reply = schedule_reference.answer
                result.requires_owner_decision = False
                result.semantic_decision = asdict(replace(metadata, task='information', action='ordinary_reply',
                    verification_required=False, verification='not_needed', requires_owner_decision=False))
            return result
        blocked = (getattr(result, 'requires_owner_decision', False) is True
                   or metadata.requires_owner_decision or metadata.verification_required
                   or metadata.action != 'ordinary_reply')
        proposed = getattr(result, 'suggested_reply', '')
        history = request.history if request is not None else ()
        reply = privacy_reply or study_information_fallback(text, proposed, blocked=blocked,
            history=history,
            source_present=bool(official_document or (request is not None and request.academic_context)))
        if reply is None and not official_document and isinstance(proposed, str):
            reply = continuity_fallback(text, proposed, blocked=blocked, history=history,
                academic_context=request.academic_context if request is not None else '')
        if reply is None and not official_document:
            reply = conversational_fallback(text, proposed, blocked=blocked)
        if reply and request is not None:
            from dialog_request import named_first_reply
            reply = named_first_reply(reply, request)
        if reply is None:
            return result
        result = copy(result)
        result.suggested_reply = reply
        result.requires_owner_decision = False
        # These flags describe the new fixed acknowledgment, not the discarded
        # proposal. The unchanged policy still gates ordinary_reply permission.
        result.semantic_decision = asdict(replace(metadata, task='clarify', action='ordinary_reply',
            verification_required=False, verification='not_needed', requires_owner_decision=False))
        return result

    def _stop_legacy_after_semantics(self, snapshot, decision):
        if (decision is None or not decision.policy.enabled or decision.policy.style != 'auto'
                or snapshot.style not in {'mock', 'aggressive', 'aggressive_mock'}
                or not (decision.metadata.stop_requested or decision.metadata.serious_topic)):
            return snapshot, decision
        policy = self.personalization.stop_legacy_grok(snapshot.key,
            expected_personal_revision=decision.policy.revision,
            expected_global_revision=decision.policy.global_revision,
            expected_dialog_revision=snapshot.revision, expected_style=snapshot.style,
            expected_expires_at=snapshot.grok_expires_at)
        fresh = self.memory.snapshot(snapshot.key)
        # Only our exact stop may refresh the delivery lease. Concurrent input,
        # controls, exclusion or another mode selection cannot be legitimized.
        if (fresh.revision != snapshot.revision + 1 or fresh.style != 'normal'
                or fresh.control_revision != snapshot.control_revision + 1
                or fresh.global_revision != snapshot.global_revision or fresh.excluded):
            raise PersonalizationError('personalization_stale')
        return fresh, replace(decision, policy=policy)

    def _personal_draft(self, state, batch, decision, body):
        policy = decision.policy
        if not self._personal_current(policy):
            raise PersonalizationError('personalization_stale')
        event = 'burst:' + ','.join(str(item.message.message_id) for item in batch)
        return self.personalization.begin_draft(policy.key, event,
            expected_revision=policy.revision, expected_context_epoch=policy.context_epoch,
            expected_global_revision=policy.global_revision,
            body=body, metadata=decision.metadata)

    def _record_assistant(self, key, sent, text, *, origin='assistant_auto', reply_to=None):
        """Only confirmed Telegram sends become historical messages, never exemplars."""
        message_id = getattr(sent, 'message_id', None)
        if type(message_id) is not int or message_id <= 0:
            return
        try:
            from archive_profiles import record_assistant_reply
            stamp = getattr(sent, 'date', None)
            if not isinstance(stamp, datetime) or stamp.tzinfo is None:
                stamp = datetime.fromtimestamp(self.clock(), timezone.utc)
            record_assistant_reply(key.owner_id, key.connection_id, key.chat_id, message_id, text,
                stamp.isoformat(), origin=origin, reply_to=reply_to,
                connect=lambda: sqlite3.connect(storage.DB_PATH),
                owner_guard=lambda: storage.get_setting('owner_user_id') == str(key.owner_id))
        except Exception:
            print('Confirmed assistant archive unavailable; no send retry.')
