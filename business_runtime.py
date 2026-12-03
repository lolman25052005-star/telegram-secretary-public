"""Fast Business ingress and bounded, cancellable-before-send reply preparation.

The Telegram handler never waits for network or AI. A durable claim records an
attempt before it starts; crashes/uncertain sends are intentionally not retried.
Only a single process may poll this bot/use this SQLite database.
"""
import asyncio
from source_context import source_digest
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
import json
import math
import os
import sqlite3
import time
import unicodedata
import secretary_control
import owner_journal as safety_journal

from storage import (
    attach_message_media, claim_business_event, claim_owner_activity, get_message, get_setting,
    owner_activity_until, save_message, update_message_analysis,
    reserve_voice_attempt, save_voice_transcript, get_voice_transcript,
    configure_owner_pause, owner_pause_scopes, owner_pause_suppresses, seed_owner_pause,
    revoke_paused_source, update_message_text,
)
from audio_validation import VoiceRejected
from media_archive import selected_media
from voice_pipeline import VoicePolicy, VoiceService, validate_descriptor
from voice_runtime import archived_voice_bytes, descriptor
from image_runtime import ImageRuntimeMixin
from document_runtime import DocumentRuntimeMixin, register_attachment
from public_file_runtime import PublicFileRuntimeMixin
from dialog_request import ContextBudgetUnavailable, RECENT_MESSAGE_LIMIT
from dialog_memory import observed_username, DialogStore as SafetyDialogStore, DialogKey as SafetyDialogKey
from personalization_runtime import PersonalizedRuntimeMixin
from personalization import PersonalizationStore as SafetyPersonalizationStore, SemanticDecision
from reply_safety import (SIGNATURE, OWNER_DECISION_REPLY, IDENTITY_REPLY, HELP_UNCONFIRMED_REPLY, decision_reply, recent_event_context, substantive_reply,
    DUPLICATE_REPLY, direct_identity_question, contains_identity_denial,
    requires_owner_commitment, meeting_acceptance, help_requested, help_requires_decision, format_reply,
    remote_help_reply, physical_help_requested, physical_help_reply, class_help_intake, class_help_reply)


HARSH_OWNER_DECISION_REPLY = OWNER_DECISION_REPLY
MIN_OWNER_PAUSE_SECONDS = 900.0
MAX_ASYNC_ANALYSIS_SECONDS = 30.0
SPEECH_FAILURE_HINT_INTERVAL = 900
SPEECH_FAILURE_HINT = 'Запись удалось расшифровать, но сейчас не получается ответить. Попробуй чуть позже'
ACTIVE_GROK_STYLES = frozenset({'mock', 'aggressive', 'aggressive_mock'})


class AnalysisNotStarted(Exception):
    """The event changed while the analysis task was being scheduled."""


class AnalysisFailure(RuntimeError):
    def __init__(self, reason='model_unavailable'):
        self.reason = reason if isinstance(reason,str) and reason in {
            'model_timeout','model_incomplete','model_invalid','model_unavailable',
            'abuse_limit','abuse_unavailable','video_budget','cost_unavailable','media_duplicate','text_duplicate',
            'claude_budget','claude_accounting','quoted_document_unavailable'} else 'model_unavailable'
        super().__init__('Business analysis failed.')


class AnalysisStale(RuntimeError):
    """Revoked or superseded input is deliberately discarded, not a model error."""


@dataclass(frozen=True, repr=False)
class AnalysisOutcome:
    status: str
    value: object = None


@dataclass(frozen=True, repr=False)
class PreparedDialogAnalysis:
    value: object
    snapshot: object
    privacy_lease: object = None
    personal_policy: object = None
    personal_decision: object = None
    academic_current: object = None
    person_current: object = None
    schedule_reference: object = None
    event_context_known: bool = False


@dataclass(frozen=True)
class ReplyPolicy:
    # Collection is configurable; the owner's explicit 15-minute pause is a floor.
    delay_seconds: float = 15.0
    owner_pause_seconds: float = MIN_OWNER_PAUSE_SECONDS
    max_ai_in_flight: int = 2
    max_media_in_flight: int = 2
    max_archive_jobs: int = 34  # Active plus waiting; independent of ASR slots.
    max_ai_attempts_per_burst: int = 2
    max_input_chars: int = 12000
    max_pending_messages: int = 20

    @classmethod
    def from_environment(cls):
        def seconds(name, default, maximum):
            value = float(os.getenv(name, str(default)))
            if not math.isfinite(value) or not 0 <= value <= maximum:
                raise ValueError("Invalid reply timing configuration.")
            return value
        return cls(
            delay_seconds=seconds("SECRETARY_REPLY_DELAY_SECONDS", 15, 300),
            owner_pause_seconds=max(MIN_OWNER_PAUSE_SECONDS,
                seconds("SECRETARY_OWNER_PAUSE_SECONDS", MIN_OWNER_PAUSE_SECONDS, 86400)),
        )


@dataclass
class Conversation:
    key: tuple
    owner_id: int | None = None
    version: int = 0
    cancellation: int = 0
    memory_epoch: int = 0
    archive_epoch: int = 0
    discard_through_order: int = 0
    academic_cutoff_order: int = -1
    academic_controls: tuple | None = None
    last_input: float = 0.0
    unanswered_since: float | None = None
    next_speech_failure_hint: float = 0.0
    reply_timing: object = field(default=None, repr=False)
    pending: dict = field(default_factory=dict)
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    ingest_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    worker: asyncio.Task | None = None
    ingesting: int = 0
    tasks: set = field(default_factory=set, repr=False)
    owner_inputs: dict = field(default_factory=dict, repr=False)
    queued_history: dict = field(default_factory=dict, repr=False)
    history_epoch: int = 0


@dataclass(frozen=True)
class GrokLease:
    style: str
    expires_at: float


@dataclass(frozen=True)
class PendingReply:
    message: object
    text: str
    order: int
    grok_lease: GrokLease | None = None
    video_ids: tuple[str, ...] = ()
    speech_hint: str = ''


def configured_owner():
    value = get_setting("owner_user_id")
    if not value or not value.isascii() or not value.isdigit() or int(value) <= 0:
        return None
    return int(value)


def reply_eligible_text(text, policy, *, include_ack=False):
    if not text or len(text) > policy.max_input_chars:
        return False
    normalized = text.strip().casefold().rstrip(".! ")
    if not normalized or normalized.startswith("/"):
        return False
    return include_ack or normalized not in {"ок", "окей", "спасибо", "понятно", "хорошо", "👍", "👌"}


def safe_reply(analysis, *, harsh=False, stealth=False, owner_style=False, schedule_reference=None, incoming='', event_context_known=False):
    if type(stealth) is not bool:
        return None
    if contains_identity_denial(analysis.suggested_reply):
        body = IDENTITY_REPLY
    elif schedule_reference is not None and schedule_reference.asks_participation:
        body = schedule_reference.answer + '\n\nЛичное участие пока не подтверждено'
    elif (schedule_reference is not None and not analysis.requires_owner_decision
          and analysis.suggested_reply == schedule_reference.answer):
        body = schedule_reference.answer
    elif analysis.requires_owner_decision or requires_owner_commitment(analysis.suggested_reply):
        semantic = getattr(analysis, 'semantic_decision', None)
        action = semantic.get('action') if isinstance(semantic, dict) else getattr(semantic, 'action', None)
        body = decision_reply(incoming, action, event_context_known=event_context_known)
    else:
        body = substantive_reply(incoming, analysis.suggested_reply)
        if not isinstance(body, str):
            return None
    return format_reply(body, signature_enabled=not stealth)


class BusinessRuntime(PersonalizedRuntimeMixin, ImageRuntimeMixin, DocumentRuntimeMixin, PublicFileRuntimeMixin):
    def __init__(self, *, analyze=None, archive, notify, edited, deleted, policy=None,
                 clock=time.time, monotonic=time.monotonic, voice_policy=None,
                 transcribe=None, close_transcribe=None, analyze_async=None, close_analyze=None,
                 memory=None, analyze_dialog=None, voice_retention=None, calendar_reply=None,
                 privacy=None, archive_retrieval=None, archive_speech=False, personalization=None,
                 image_service=None, video_understanding=None, academic_retrieval=None,
                 academic_history=False, person_retrieval=None, business_speech=None, teacher_route=None,
                 academic_prepare=None):
        if callable(analyze) == callable(analyze_async):
            raise ValueError("Configure exactly one Business analysis callback.")
        self.analyze = analyze
        self.analyze_async = analyze_async
        self.close_analyze = close_analyze
        if memory is not None and not callable(analyze_dialog):
            raise ValueError('Dialogue memory requires a dialogue analysis callback.')
        self.memory = memory
        if image_service is not None and memory is None:
            raise ValueError('Image understanding requires scoped dialogue memory.')
        self.image_service = image_service
        self.video_understanding = video_understanding
        self.image_jobs = 0
        self.document_slots = asyncio.Semaphore(1)
        self.document_jobs = 0
        self._catalog_connection_epoch = 0
        self._catalog_connection_epochs = {}
        self._verified_ingress = {}
        self._ingress_queues = {}
        self.personalization = personalization
        self.business_speech = business_speech
        self.teacher_route = teacher_route
        if personalization is not None and memory is None:
            raise ValueError('Personalization requires scoped dialogue memory.')
        if privacy is not None and memory is None:
            raise ValueError('Private reply policy requires scoped dialogue memory.')
        if archive_retrieval is not None and (memory is None or not callable(archive_retrieval)):
            raise ValueError('Archive retrieval requires scoped dialogue memory.')
        self.privacy = privacy
        self.archive_retrieval = archive_retrieval
        if person_retrieval is not None and (memory is None or not callable(person_retrieval)):
            raise ValueError('Person memory requires scoped dialogue memory.')
        self.person_retrieval = person_retrieval
        if academic_retrieval is not None and (memory is None or not callable(academic_retrieval)):
            raise ValueError('Academic retrieval requires scoped dialogue memory.')
        self.academic_retrieval = academic_retrieval
        if academic_prepare is not None and (academic_retrieval is None or not callable(academic_prepare)):
            raise ValueError('Academic memory preparation requires a configured academic adapter.')
        self.academic_prepare = academic_prepare
        if type(academic_history) is not bool or (academic_history and academic_retrieval is None):
            raise ValueError('Academic history requires a configured source adapter.')
        self.academic_history = academic_history
        if type(archive_speech) is not bool or (archive_speech and memory is None):
            raise ValueError('Archive speech requires scoped dialogue memory.')
        self.archive_speech = archive_speech
        self.analyze_dialog = analyze_dialog
        self.voice_retention = voice_retention
        self.calendar_reply = calendar_reply
        self.analysis_used = False
        self.archive = archive
        self.notify = notify
        self.edited = edited
        self.deleted = deleted
        self.policy = policy or ReplyPolicy.from_environment()
        if (type(self.policy.max_archive_jobs) is not int
                or not 1 <= self.policy.max_archive_jobs <= 128
                or self.policy.max_media_in_flight > self.policy.max_archive_jobs):
            raise ValueError("Invalid archive admission configuration.")
        self.clock = clock
        self.monotonic = monotonic
        self.conversations = {}
        self.tasks = set()
        self.media_tasks = {}
        self.archive_jobs = 0
        self.ai_slots = asyncio.Semaphore(self.policy.max_ai_in_flight)
        self.media_slots = asyncio.Semaphore(self.policy.max_media_in_flight)
        self.connection_slots = asyncio.Semaphore(4)
        self.closing = False
        self.voice_policy = voice_policy or VoicePolicy.from_environment()
        self.transcribe = transcribe
        self.close_transcribe = close_transcribe
        self.voice_client_used = False
        self.voice_jobs = 0
        self.voice_service = VoiceService(
            download=archived_voice_bytes, transcribe=self._transcribe_voice,
            reserve_usage=self._reserve_voice, policy=self.voice_policy,
        )

    def _voice_descriptor(self, event):
        if (not (getattr(event, "voice", None) or getattr(event, "video_note", None) or getattr(event,"video",None))
                or self.transcribe is None):
            return None
        try:
            voice = descriptor(event)
            validate_descriptor(voice, self.voice_policy)
            if len(event.caption or "") > self.policy.max_input_chars:
                return None
            return voice
        except (VoiceRejected, AttributeError, TypeError):
            return None

    def _voice_rejection_code(self, event):
        """Admission diagnostics use fixed codes, never exception text."""
        if self.transcribe is None:
            return 'voice_disabled'
        try:
            validate_descriptor(descriptor(event), self.voice_policy)
            return 'voice_format'  # e.g. oversized caption; no partial answer.
        except VoiceRejected as error:
            return error.args[0] if error.args else 'voice_format'
        except (AttributeError, TypeError):
            return 'voice_format'

    async def _speech_status_notice(self, context, state, code):
        if code in {'voice_stale_or_forbidden','voice_archive_no_longer_authorized','voice_usage_denied'}:
            return  # Deliberate revocation or an already claimed/budgeted attempt.
        reason = ('speech_disabled' if code == 'voice_disabled' else
                  'speech_limits' if code in {'voice_size_limit','voice_duration_limit'} else
                  'speech_busy' if code == 'voice_busy' else 'speech_unavailable')
        await self._private_reply_status_notice(context,state,self._dialog_snapshot(state),reason)

    def _reserve_voice(self, voice, encoded_seconds):
        return reserve_voice_attempt(voice.business_connection_id, voice.chat_id, voice.message_id,
                                     encoded_seconds, limit_seconds=self.voice_policy.daily_seconds,
                                     now=self.clock())

    async def _transcribe_voice(self, data, audio):
        self.voice_client_used = True
        return await self.transcribe(data, audio)

    def _spawn(self, coroutine, *, state=None, intake=False, voice=False, image=False, document=False):
        # Reservations are released by the completion callback even when a task
        # is cancelled before its coroutine executes its first instruction.
        if intake:
            state.ingesting += 1
        if voice:
            self.voice_jobs += 1
        if image:
            self.image_jobs += 1
        if document:
            self.document_jobs += 1

        def release():
            if intake:
                state.ingesting -= 1
                state.wake.set()
            if voice:
                self.voice_jobs -= 1
            if image:
                self.image_jobs -= 1
            if document:
                self.document_jobs -= 1

        try:
            task = asyncio.create_task(coroutine, name="secretary-business-worker")
        except BaseException:
            coroutine.close()
            release()
            if state is not None:
                self._retire(state)
            raise
        self.tasks.add(task)
        if state is not None:
            state.tasks.add(task)
        def finished(done):
            self.tasks.discard(done)
            if state is not None:
                state.tasks.discard(done)
                if state.worker is done:
                    state.worker = None
                    if done.cancelled():
                        state.pending.clear()
            release()
            try:
                done.result()
            except asyncio.CancelledError:
                pass
            except Exception:
                # Library errors may contain credentials, text or Telegram URLs.
                print("Business background operation failed; no automatic retry.")
            finally:
                if state is not None:
                    self._retire(state)
        task.add_done_callback(finished)
        return task

    def _state(self, key):
        return self.conversations.setdefault(key, Conversation(key, owner_id=configured_owner()))

    def _retire(self, state):
        # An old callback must never retire a replacement for the same key.
        # The reply worker owns its shielded analysis child until it settles.
        if (self.conversations.get(state.key) is not state or state.pending
                or state.ingesting or state.ingest_lock.locked() or state.tasks
                or (state.worker is not None and not state.worker.done())
                or any(key[:2] == state.key for key in self.media_tasks)):
            return False
        del self.conversations[state.key]
        return True

    def _start_archive(self, event, context, key, *, state=None, owner_current=None):
        # Reserve synchronously before creating a task/entering any callback.
        # Text-only updates never enter here. Accepted archives are not evicted.
        if (self.closing or self.archive_jobs >= self.policy.max_archive_jobs
                or key in self.media_tasks):
            return None
        self.archive_jobs += 1
        epoch = state.memory_epoch if state is not None else None
        coroutine = self._archive(event, context, key, state=state, memory_epoch=epoch, owner_current=owner_current)
        try:
            task = self._spawn(coroutine, state=state)
        except BaseException:
            coroutine.close()
            self.archive_jobs -= 1
            raise
        self.media_tasks[key] = task

        def finished(done):
            # This also runs when a task was cancelled before its first step.
            if self.media_tasks.get(key) is done:
                self.media_tasks.pop(key)
            self.archive_jobs -= 1
            if state is not None:
                self._retire(state)
        task.add_done_callback(finished)
        return task

    def _invalidate(self, state, *, clear=True):
        state.version += 1
        if clear:
            state.cancellation += 1
            state.pending.clear()
            state.unanswered_since = None
        state.wake.set()

    def _dialog_key(self, state):
        from dialog_memory import DialogKey
        return DialogKey(state.owner_id, state.key[0], state.key[1])

    def _dialog_snapshot(self, state):
        if self.memory is None:
            return None
        return self.memory.snapshot(self._dialog_key(state))

    @staticmethod
    def _admitted_controls(state, snapshot):
        return state.academic_controls is None or (snapshot is not None and
            state.academic_controls == (snapshot.control_revision, snapshot.global_revision))

    def _privacy_snapshot(self, snapshot):
        if self.privacy is None:
            return None
        from privacy_vault import PrivacyError, PrivacyLease
        lease = self.privacy.snapshot(snapshot.key)
        if not isinstance(lease, PrivacyLease) or lease.key != snapshot.key:
            raise PrivacyError('privacy_wrong_dialogue')
        if not self.privacy.is_current(lease):
            raise PrivacyError('privacy_stale_lease')
        return lease

    def _privacy_current(self, lease, snapshot=None):
        if self.privacy is None:
            return lease is None
        try:
            return (lease is not None and (snapshot is None or lease.key == snapshot.key)
                    and self.privacy.is_current(lease))
        except Exception:
            return False

    def _timing(self, owner):
        if self.memory is None:
            return self.policy.delay_seconds, max(MIN_OWNER_PAUSE_SECONDS, self.policy.owner_pause_seconds)
        options = self.memory.get_options(owner)
        return options.delay_seconds, max(MIN_OWNER_PAUSE_SECONDS, options.owner_pause_seconds)

    def _event_sent_at(self, event, received_at, *, edited=False):
        # Use Telegram's aware sent timestamp; invalid/naive dates conservatively
        # use receipt time, and future dates cannot advance admission or a pause.
        sent_at = received_at
        try:
            sent = getattr(event, 'edit_date', None) if edited else None
            if sent is None:
                sent = getattr(event, 'date', None)
            if isinstance(sent, datetime) and sent.tzinfo is not None and sent.utcoffset() is not None:
                timestamp = sent.timestamp()
                if math.isfinite(timestamp) and timestamp >= 0:
                    sent_at = min(sent_at, timestamp)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            pass  # Missing/invalid dates retain the conservative receipt-time floor.
        return sent_at

    def _owner_pause_until(self, event, owner):
        # A delayed old owner update cannot create a fresh pause at receipt.
        delay = self._owner_pause_seconds(owner, (event.business_connection_id, event.chat.id))
        return self._event_sent_at(event, self.clock()) + delay

    def _owner_pause_seconds(self, owner, key):
        settings = self._wait_settings(owner, key)
        if settings is None:
            return self._timing(owner)[1]
        from dialog_memory import DialogKey
        snapshot = self.memory.snapshot(DialogKey(owner, *key)) if self.memory is not None else None
        usable = snapshot is not None and not snapshot.excluded
        policy = (self._personal_policy(snapshot) if usable else
                  self.personalization.global_settings(owner))
        privacy = self._privacy_snapshot(snapshot) if usable else None
        return settings.stealth_owner_pause_seconds if self._actual_stealth(privacy, policy) else settings.normal_owner_pause_seconds

    def _refresh_owner_pauses(self, owner, connection_id=None, chat_id=None):
        # The settings update has already been authenticated/committed. Keep the
        # historical part of each interval when zero or a shorter pause is set.
        for connection, chat in owner_pause_scopes(owner):
            if ((connection_id is None or connection == connection_id)
                    and (chat_id is None or chat == chat_id)):
                configure_owner_pause(owner, connection, chat,
                    self._owner_pause_seconds(owner, (connection, chat)), self.clock())

    def _hard_paused(self, owner, key, *, sent_at=None, received_at=None):
        now = self.clock() if received_at is None else received_at
        duration = self._owner_pause_seconds(owner, key)
        if not configure_owner_pause(owner, *key, duration, now):
            # Additive migration leaves the ledger empty. Honor a manual reply
            # already recorded by the previous release instead of admitting the
            # first post-upgrade message into its still-active pause.
            cutoff = self._owner_cutoff(owner, key)
            previous_start = cutoff[0] if cutoff is not None else max(0, owner_activity_until(*key) - duration)
            if previous_start > 0:
                seed_owner_pause(owner, *key, previous_start, duration)
        return owner_pause_suppresses(owner, *key, now, sent_at)

    def _grok_mode(self, state):
        try:
            snapshot = self._dialog_snapshot(state)
            if (snapshot is not None and not snapshot.excluded
                    and snapshot.style in ACTIVE_GROK_STYLES
                    and self.memory.is_current(snapshot)):
                return snapshot.style
        except Exception:
            pass  # A failed settings read cannot enable a timed Grok request.
        return 'normal'

    def _grok_lease(self, state):
        snapshot = self._dialog_snapshot(state)
        if snapshot is not None and snapshot.style in ACTIVE_GROK_STYLES:
            return GrokLease(snapshot.style, snapshot.grok_expires_at)
        return None

    def _grok_lease_current(self, state, lease):
        if lease is None:
            return True
        try:
            snapshot = self._dialog_snapshot(state)
            return (snapshot is not None and not snapshot.excluded
                    and snapshot.style == lease.style
                    and snapshot.grok_expires_at == lease.expires_at
                    and self.memory.is_current(snapshot))
        except Exception:
            return False

    def _discard_stale_grok(self, state):
        removed = False
        for key, pending in tuple(state.pending.items()):
            if not self._grok_lease_current(state, pending.grok_lease):
                state.pending.pop(key, None)
                removed = True
        if removed:
            # Keep new post-expiry ordinary input, but invalidate any analysis
            # that still contains an expired Grok input from the earlier burst.
            state.version += 1
            state.wake.set()

    def _reply_delay(self, state):
        # Explicit owner timing wins over legacy Grok's zero burst delay.
        # Collection is applied separately in _reply_deadline.
        settings = self._wait_settings(state.owner_id, state.key)
        if settings is not None:
            snapshot = self._dialog_snapshot(state)
            policy = self._personal_policy(snapshot) if snapshot is not None else None
            privacy = self._privacy_snapshot(snapshot) if snapshot is not None else None
            stealth = self._actual_stealth(privacy, policy)
            return settings.stealth_wait_seconds if stealth else settings.normal_wait_seconds
        return 0.0 if self._grok_mode(state) != 'normal' else self._timing(state.owner_id)[0]

    def _reply_deadline(self, state):
        settings = self._wait_settings(state.owner_id, state.key)
        if settings is None:
            return state.last_input + self._reply_delay(state)
        first = state.unanswered_since if state.unanswered_since is not None else state.last_input
        return max(first + self._reply_delay(state), state.last_input + settings.burst_seconds)

    def _eligible_text(self, text, state):
        return reply_eligible_text(text, self.policy, include_ack=self._grok_mode(state) != 'normal')

    async def _remember_owner_turn(self, event, context, state, snapshot, token, *,
                                   edited=False, replace_pending=False, audio_only=False):
        """Retain an admitted manual turn in arrival order. Never queue an answer to it."""
        mid = event.message_id
        def current():
            return (not self.closing and state.owner_inputs.get(mid) is token
                    and configured_owner() == state.owner_id
                    and self._same_delivery_controls(snapshot, self._dialog_snapshot(state)))
        try:
            async with state.ingest_lock:
                if not current() or not await self._trusted_connection(context, state.key[0]) or not current():
                    return
                row = get_message(event.chat.id, mid)
                if row and (row['business_connection_id'] != state.key[0] or row['sender_id'] != state.owner_id
                            or row['deleted']):
                    return
                text = event.text or event.caption
                authored = (not getattr(event, 'via_bot', None) and not getattr(event, 'forward_origin', None)
                            and not getattr(event, 'is_automatic_forward', False))
                if edited:
                    if text and authored and not (row and row['media_type']):
                        retained = self.memory.edit_owner_turn(snapshot.key, mid, text)
                        if row:
                            update_message_text(event.chat.id, mid, text)
                            if not retained:
                                self.memory.invalidate_message(snapshot.key, mid)
                        if retained or row or not replace_pending:
                            return
                    elif row:
                        revoke_paused_source(state.owner_id, *state.key, mid, deleted=False)
                        return
                    elif not replace_pending:
                        self.memory.invalidate_message(snapshot.key, mid)
                        return
                if not authored:
                    return
                media_type = selected_media(event)[0]
                speech = media_type in {'voice', 'video_note', 'video'}
                if not text and not (self.archive_speech and speech):
                    return
                if self.archive_speech and row is None and not save_message(*state.key, mid, state.owner_id,
                        event.from_user.full_name, observed_username(getattr(event.from_user, 'username', None)),
                        text, media_type, None):
                    return
                if speech and self.archive_speech:
                    if row:
                        return  # Redelivery never spends a second ASR reservation.
                    voice = self._voice_descriptor(event)
                    if voice is None or self.voice_jobs >= self.voice_policy.max_pending:
                        return
                    media = self._start_archive(event, context, (*state.key, mid), state=state, owner_current=current)
                    if media is not None:
                        await self._spawn(self._process_voice(event, voice, media, context, state,
                            state.cancellation, state.version, reply_admitted=False, owner_current=current,
                            audio_only=audio_only),
                            state=state, voice=True)
                elif text:
                    self.memory.remember(snapshot.key, mid, 'owner', text)
        finally:
            if state.owner_inputs.get(mid) is token:
                state.owner_inputs.pop(mid)

    async def _archive_owner_attachment(self, event, context, state, snapshot, archive_epoch, memory_epoch):
        """Already known human dialogue only; outgoing owner input never replies."""
        if snapshot is None or snapshot.excluded or not self.memory.is_current(snapshot):
            return
        if not await self._trusted_connection(context, state.key[0]):
            return
        if (self.closing or configured_owner() != state.owner_id
                or state.archive_epoch != archive_epoch or state.memory_epoch != memory_epoch
                or not self.memory.is_current(snapshot)):
            return
        if get_message(event.chat.id, event.message_id) is not None:
            return
        text = event.text or event.caption or None
        kind = selected_media(event)[0]
        if not save_message(state.key[0], event.chat.id, event.message_id, state.owner_id,
                            event.from_user.full_name, observed_username(getattr(event.from_user, 'username', None)),
                            text, kind, None):
            return
        image = self._image_descriptor(event, state.owner_id)
        document = self._document_admitted(event)
        if text and image is None and not document:
            self.memory.remember(snapshot.key, event.message_id, 'owner', text)
        if document:
            media = self._start_archive(event, context, (*state.key, event.message_id), state=state)
            if media is not None and self.document_jobs < 4:
                self._spawn(self._process_document(event, media, context, state, state.cancellation,
                    state.version, reply_admitted=False, archive_epoch=archive_epoch, memory_epoch=memory_epoch),
                    state=state, intake=True, document=True)
            return
        if image is not None:
            media = self._start_archive(event, context, (*state.key, event.message_id), state=state)
            if media is not None and self.image_jobs < 4:
                self._spawn(self._process_image(event, image, media, context, state, state.cancellation,
                    state.version, reply_admitted=False, archive_epoch=archive_epoch, memory_epoch=memory_epoch),
                    state=state, intake=True, image=True)

    def connection_changed(self, connection):
        owner=configured_owner()
        if connection is None or getattr(getattr(connection,'user',None),'id',None)!=owner:
            return
        # A requested archive file may originate in a different connection from
        # its recipient. Invalidate in-flight cross-source reads on any rights
        # event, including while the final recipient lookup is awaiting Telegram.
        self._catalog_connection_epoch += 1
        self._catalog_connection_epochs[connection.id]=self.connection_epoch(connection.id)+1
        if getattr(connection,'is_enabled',False):self._verified_ingress[connection.id]=owner
        else:self._verified_ingress.pop(connection.id,None)
        # Always invalidate prepared replies when Telegram reports changed rights.
        for key, state in tuple(self.conversations.items()):
            if key[0] == connection.id:
                state.history_epoch += 1
                state.owner_inputs.clear()
                state.queued_history.clear()
                state.archive_epoch += 1
                self._invalidate(state)
                self._retire(state)

    def connection_epoch(self, connection_id):
        return self._catalog_connection_epochs.get(connection_id,0)

    def _discard_queued_ingress(self, connection_id=None, chat_id=None):
        # Owner controls also cancel work waiting for its first verification;
        # otherwise a cleared dialogue could be recreated after that await.
        for queued_connection,queue in self._ingress_queues.items():
            if connection_id is not None and queued_connection!=connection_id:continue
            queue[:]=[(kind,update,context,received_at) for kind,update,context,received_at in queue
                if chat_id is not None and getattr(update,{'message':'business_message',
                    'edit':'edited_business_message','delete':'deleted_business_messages'}[kind]).chat.id!=chat_id]

    def _queue_verified_ingress(self, kind, update, context, connection_id):
        """Unknown connections cannot write claims, pauses, style or memory.

        A bounded FIFO preserves Telegram update order during the first lookup.
        Known owner connections retain immediate manual takeover; all ordinary
        archive/send paths additionally perform their existing fresh lookup.
        """
        queue=self._ingress_queues.get(connection_id)
        if queue is not None:
            if len(queue)<64:queue.append((kind,update,context,self.clock()))
            return
        if len(self._ingress_queues)>=32:return
        queue=[(kind,update,context,self.clock())]
        self._ingress_queues[connection_id]=queue
        owner=configured_owner();epoch=self.connection_epoch(connection_id)
        async def admit():
            try:
                if (not await self._trusted_connection(context,connection_id)
                        or configured_owner()!=owner or self.connection_epoch(connection_id)!=epoch):return
                self._verified_ingress[connection_id]=owner
                for pending_kind,pending_update,pending_context,received_at in tuple(queue):
                    self.submit(pending_kind,pending_update,pending_context,received_at=received_at)
            except Exception:
                print('Business connection admission unavailable; event ignored.')
            finally:
                self._ingress_queues.pop(connection_id,None)
        self._spawn(admit())

    def reply_control_changed(self, owner_id):
        """Close old replies without discarding an accepted archive operation."""
        if configured_owner() != owner_id:
            return
        self._discard_queued_ingress()
        self._refresh_owner_pauses(owner_id)
        if self.personalization is not None:
            self.personalization.invalidate_scope(owner_id, event_key='control:' + str(time.time_ns()))
        for state in tuple(self.conversations.values()):
            if state.owner_id == owner_id:
                self._invalidate(state)
                self._retire(state)

    def reply_timing_changed(self, owner_id, connection_id=None, chat_id=None):
        """Cancel automatic pending work; owner-approved drafts retain authority."""
        if configured_owner() != owner_id:
            return
        self._discard_queued_ingress(connection_id,chat_id)
        self._refresh_owner_pauses(owner_id, connection_id, chat_id)
        for key, state in tuple(self.conversations.items()):
            if (state.owner_id == owner_id and (connection_id is None or key[0] == connection_id)
                    and (chat_id is None or key[1] == chat_id)):
                self._invalidate(state)
                self._retire(state)

    def dialog_changed(self, owner_id, connection_id=None, chat_id=None):
        """An authenticated, committed settings change closes already-started input."""
        if configured_owner() != owner_id:
            return
        self._discard_queued_ingress(connection_id,chat_id)
        self._refresh_owner_pauses(owner_id, connection_id, chat_id)
        if self.personalization is not None:
            self.personalization.invalidate_scope(owner_id, connection_id=connection_id,
                chat_id=chat_id, event_key='dialog-control:' + str(time.time_ns()))
        for key, state in tuple(self.conversations.items()):
            if (state.owner_id == owner_id and (connection_id is None or key[0] == connection_id)
                    and (chat_id is None or key[1] == chat_id)):
                state.memory_epoch += 1
                state.archive_epoch += 1
                state.history_epoch += 1
                state.owner_inputs.clear()
                state.queued_history.clear()
                self._invalidate(state)
                self._retire(state)

    def submit(self, kind, update, context, *, received_at=None):
        """No await: sequential PTB dispatch can immediately consume the owner update."""
        if self.closing or configured_owner() is None:
            return
        event = getattr(update, {"message": "business_message", "edit": "edited_business_message",
                                 "delete": "deleted_business_messages"}[kind], None)
        if event is None or not event.business_connection_id:
            return
        if self.memory is not None and getattr(event.chat, 'type', None) != 'private':
            return
        key = (event.business_connection_id, event.chat.id)
        if kind != "delete":
            sender = event.from_user
            # Business bot output can carry the owner's from_user: check this FIRST.
            if (event.sender_business_bot or not sender or sender.is_bot
                    or sender.id == context.bot.id):
                return
            if sender.id==configured_owner() and getattr(event,'is_from_offline',False):
                return  # Telegram away/greeting/scheduled output is not manual activity.
            notification_chat = get_setting("notification_chat_id")
            if notification_chat and str(event.chat.id) == notification_chat:
                return
            identity = [kind, *key, event.message_id]
            if kind == "edit":
                identity.extend([str(getattr(event, "edit_date", None)), event.text, event.caption])
        else:
            identity = [kind, *key, sorted(set(event.message_ids))]
        event_key = hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode("ascii")).hexdigest()
        if self._verified_ingress.get(event.business_connection_id)!=configured_owner():
            self._queue_verified_ingress(kind,update,context,event.business_connection_id)
            return
        if kind != "delete" and event.from_user.id == configured_owner():
            # This authenticated Telegram identity is the configured owner. Pausing
            # is conservative even before the connection can be resolved online.
            owner = configured_owner()
            received_at = self.clock() if received_at is None else received_at
            sent_at = self._event_sent_at(event, received_at)
            pause_seconds = self._owner_pause_seconds(owner, key)
            deadline = sent_at + pause_seconds
            if claim_owner_activity(event_key, *key, deadline, owner_id=owner,
                    started_at=sent_at, pause_seconds=pause_seconds, received_at=received_at,
                    source_time=self._event_sent_at(event,received_at,edited=kind=='edit')):
                state = self.conversations.get(key)
                if state is not None:
                    # A delayed owner update may reveal that a newer Telegram
                    # message already waiting for rights actually fell in its
                    # pause. A second owner message must never revive it.
                    for mid, (_, peer_sent, peer_received) in tuple(state.queued_history.items()):
                        if mid > event.message_id and (sent_at <= peer_sent < deadline
                                or sent_at <= peer_received < deadline):
                            state.queued_history.pop(mid)
                    state.archive_epoch += 1
                    state.memory_epoch += 1
                    self._invalidate(state)
                    self._retire(state)
                # Archive downloads are cancellable and clean their exact .part
                # file/reservation in finally. Paid model/ASR children still
                # drain through their existing guards; do not release AI slots
                # early or treat cancellation as a refunded provider attempt.
                for media_key, media_task in tuple(self.media_tasks.items()):
                    if media_key[:2] == key and (state is None or media_key[2] not in state.owner_inputs
                                                  or kind == 'edit' and media_key[2] == event.message_id):
                        media_task.cancel()
                if self.memory is not None:
                    from dialog_memory import DialogKey
                    owner = configured_owner()
                    try:
                        dialog_key = DialogKey(owner, *key)
                        snapshot = self.memory.snapshot(dialog_key)
                        if self.personalization is not None:
                            # An owner reply can be the first observed update.
                            # Save its conservative boundary before a known-human
                            # profile exists; this does not register/grant a chat.
                            self.personalization.note_owner_message(dialog_key, event_key,
                                sent_at=self._event_sent_at(event, self.clock()), message_id=event.message_id)
                            # Learn only from a real typed owner event, locally,
                            # without media retrieval or a model request.
                            # Forwarded/bot text and captions are never examples.
                            if (getattr(event, 'forward_origin', None) is None
                                    and getattr(event, 'via_bot', None) is None
                                    and not getattr(event, 'is_automatic_forward', False)
                                    and not any(getattr(entity,'type',None) in {'blockquote','expandable_blockquote'}
                                        for entity in (getattr(event,'entities',None) or ()))):
                                self.personalization.observe_owner_style(dialog_key,
                                    event.message_id, event.text)
                            elif kind == 'edit':
                                # A replacement which is no longer authored by
                                # the owner must retire the former style sample.
                                self.personalization.forget_owner_style(dialog_key,
                                    (event.message_id,))
                    except Exception:
                        return  # The conservative owner pause has already been saved.
                    if snapshot is None or snapshot.excluded:
                        return
                    paused = self._hard_paused(owner, key)
                    media_type = selected_media(event)[0]
                    if not self.archive_speech or kind == 'edit' or paused or media_type in (None, 'voice', 'video_note', 'video'):
                        state = self._state(key)
                        # An edit can arrive before the original has run its first
                        # instruction. Its verified replacement takes its place.
                        replace_pending = event.message_id in state.owner_inputs
                        token = object()
                        state.owner_inputs[event.message_id] = token
                        self._spawn(self._remember_owner_turn(event, context, state, snapshot, token,
                            edited=kind == 'edit', replace_pending=replace_pending, audio_only=paused),
                            state=state, intake=True)
                    elif not (getattr(event, 'via_bot', None) or getattr(event, 'forward_origin', None)
                              or getattr(event, 'is_automatic_forward', False)):
                        state = self._state(key)
                        self._spawn(self._archive_owner_attachment(event, context, state, snapshot,
                                        state.archive_epoch, state.memory_epoch), state=state, intake=True)
            return
        if kind == 'delete' and self.personalization is not None:
            try:
                from dialog_memory import DialogKey
                self.personalization.forget_owner_style(DialogKey(configured_owner(), *key), event.message_ids)
            except Exception:
                pass  # Deletion handling/ordering below still proceeds.
        if self.memory is not None and kind != 'delete' and event.from_user.id != event.chat.id:
            return
        if not claim_business_event(event_key, now=self.clock(),
                source_time=None if kind=='delete' else self._event_sent_at(event,self.clock(),edited=kind=='edit')):
            return
        if kind == 'delete' and key in self.conversations:
            for mid in event.message_ids:
                self.conversations[key].owner_inputs.pop(mid, None)
        if kind in {'edit', 'delete'} and key in self.conversations:
            self.conversations[key].history_epoch += 1
            for mid in event.message_ids if kind == 'delete' else (event.message_id,):
                self.conversations[key].queued_history.pop(mid, None)
        # Admission-time suppression survives slow ingestion past the deadline.
        # A later owner's message also changes cancellation, even if its pause
        # expires while an accepted archive, ASR or AI request is still waiting.
        received_at = self.clock() if received_at is None else received_at
        # Keep only an at-most-once event hash for suppressed input. In particular
        # do not register a dialogue, acquire a network slot or enqueue media.
        if self._hard_paused(configured_owner(), key,
                sent_at=self._event_sent_at(event, received_at, edited=kind == 'edit'), received_at=received_at):
            if kind in {'edit', 'delete'}:
                # Do not read the replacement body, fetch rights, or send an
                # edit/delete notice. Only invalidate already archived sources
                # so the next permitted answer cannot reuse revoked content.
                ids = event.message_ids if kind == 'delete' else (event.message_id,)
                for message_id in ids:
                    revoked = revoke_paused_source(configured_owner(), *key, message_id, deleted=kind == 'delete')
                    if not revoked and self.memory is not None and kind == 'delete':
                        from dialog_memory import DialogKey
                        scope = DialogKey(configured_owner(), *key)
                        memory = self.memory.export_snapshot(scope)
                        if memory and any(e.role == 'owner' and e.message_id == message_id for e in memory.retained):
                            self.memory.invalidate_message(scope, message_id, deleted=True)
            return
        owner_deadline = owner_activity_until(*key)
        timing_policy = self._reply_timing_policy(configured_owner(), key)
        wait_settings = timing_policy if timing_policy is not None and timing_policy.configured else None
        personal_suppressed = False
        if wait_settings is not None:
            try:
                cutoff = self._owner_cutoff(configured_owner(), key)
                sent_at = self._event_sent_at(event, received_at)
                personal_suppressed = (not wait_settings.auto_enabled or (sent_at, getattr(event, 'message_id', 0)) <= cutoff
                    or (wait_settings.activated_at is not None and sent_at < wait_settings.activated_at))
                owner_deadline = 0
            except Exception:
                personal_suppressed = True
        reply_suppressed = (secretary_control.suppress_event(self._event_sent_at(event, received_at))
                            or personal_suppressed or owner_deadline > received_at or
                            (owner_deadline > 0 and self._event_sent_at(event, received_at) < owner_deadline))
        state = self._state(key)
        if state.reply_timing != timing_policy:
            self._invalidate(state)
        state.reply_timing = timing_policy
        snapshot = None
        try:
            grok_lease = self._grok_lease(state)
            snapshot = self._dialog_snapshot(state) if self.memory is not None else None
            if (snapshot is not None and received_at < snapshot.grok_expires_at <= self.clock()):
                # Initial owner verification may span expiry. Keep the original
                # receipt time so that the queued event cannot become ordinary.
                reply_suppressed = True
        except Exception:
            # Still archive the admitted event, but an unknown provider choice
            # cannot be silently treated as permission for the ordinary path.
            grok_lease = None
            reply_suppressed = True
        if kind in {"edit", "delete"}:
            state.archive_epoch += 1
            self._invalidate(state)
        else:
            # An ACK/command is not a reason to rerun the previous paid request.
            # It closes that pending reply as well as being ineligible itself.
            preserve_pending_ack = (not reply_suppressed and bool(state.pending)
                and self.monotonic() < self._reply_deadline(state)
                and reply_eligible_text(event.text, self.policy, include_ack=True)
                and not reply_eligible_text(event.text, self.policy))
            eligible = (not reply_suppressed and (preserve_pending_ack or self._voice_descriptor(event) is not None
                        or self._image_descriptor(event, state.owner_id) is not None
                        or self._document_admitted(event)
                        or self._eligible_text(event.text or event.caption, state)))
            self._invalidate(state, clear=not eligible)
            state.last_input = self.monotonic()
            if eligible and state.unanswered_since is None:
                state.unanswered_since = state.last_input
        # Only an already-known dialogue can retain this admitted text if the
        # owner overtakes the asynchronous rights lookup. Keep no other media
        # work alive. A paused event returned before reaching this point.
        keep_history = (kind == 'message' and snapshot is not None and not snapshot.excluded
                        and bool(event.text or event.caption))
        if keep_history:
            try:
                state.queued_history[event.message_id] = (
                    self._history_scope(snapshot), self._event_sent_at(event, received_at), received_at)
            except Exception:
                pass  # Unknown privacy scope cannot outlive manual takeover.
        task = self._spawn(self._ingest(kind, event, update, context, state,
                                 state.cancellation, state.version, state.memory_epoch,
                                 reply_suppressed=reply_suppressed, grok_lease=grok_lease,
                                 archive_epoch=state.archive_epoch,
                                 preserve_pending_ack=preserve_pending_ack if kind == 'message' else False),
                    state=state, intake=True)
        if keep_history:
            task.add_done_callback(lambda _: state.queued_history.pop(event.message_id, None))

    async def _trusted_connection(self, context, connection_id, *, require_reply=False):
        owner = configured_owner()
        epoch = self.connection_epoch(connection_id)
        if owner is None:
            return False
        async with self.connection_slots:
            connection = await asyncio.wait_for(
                context.bot.get_business_connection(connection_id), timeout=15,
            )
        if (configured_owner() != owner or self.connection_epoch(connection_id)!=epoch
                or connection.id != connection_id
                or not connection.is_enabled or connection.user.id != owner):
            self._verified_ingress.pop(connection_id,None)
            return False
        self._verified_ingress[connection_id]=owner
        if require_reply:
            rights = getattr(connection, "rights", None)
            can_reply = (getattr(rights, "can_reply", False) if rights is not None
                         else getattr(connection, "can_reply", False))
            return can_reply is True
        return True

    def _allowed(self, state, version=None):
        ordinary = (not self.closing and configured_owner() == state.owner_id
                and state.owner_id is not None
                and (version is None or state.version == version)
                and self._reply_timing_current(state)
                and (state.reply_timing is None or state.reply_timing.auto_enabled)
                and not self._hard_paused(state.owner_id, state.key)
                and (self._wait_settings(state.owner_id, state.key) is not None
                     or owner_activity_until(*state.key) <= self.clock())
                and get_setting("auto_reply_enabled") not in {"0", "false", "off"})
        if not ordinary or self.memory is None:
            return ordinary
        try:
            snapshot = self._dialog_snapshot(state)
            if snapshot is None or snapshot.excluded:
                return False
            if self._wait_settings(state.owner_id, state.key) is not None:
                policy = self._personal_policy(snapshot)
                if policy.enabled_override is False:
                    return False
            return True
        except Exception:
            return False

    def _notification_owner_current(self, state):
        # Takeover also mutes pending diagnostics/notifications for this dialogue.
        return (not self.closing and state.owner_id is not None
                and configured_owner() == state.owner_id
                and not self._hard_paused(state.owner_id, state.key))

    def _delivery_current(self, state, snapshot, epoch):
        if not self._notification_owner_current(state):
            return False
        if self.memory is None:
            return True
        if state.memory_epoch != epoch or snapshot is None:
            return False
        try:
            current = self._dialog_snapshot(state)
            return self._same_delivery_controls(snapshot, current)
        except Exception:
            return False

    def _same_delivery_controls(self, expected, current):
        # Refreshing memory after a write must not legitimize an old Grok result
        # by replacing its lease/style with an already-expired normal snapshot.
        try:
            return (expected is not None and current is not None and not expected.excluded
                    and not current.excluded and current.key == expected.key
                    and current.global_revision == expected.global_revision
                    and current.control_revision == expected.control_revision
                    and current.dialog_context == expected.dialog_context
                    and current.general_context == expected.general_context
                    and current.mode == expected.mode and current.style == expected.style
                    and current.grok_expires_at == expected.grok_expires_at)
        except Exception:
            return False

    def _remember_delivered(self, state, snapshot, privacy, policy, history_epoch,
                            sent, text, reply_to, *source_guards):
        """Acknowledge an actual send even when the owner cancelled further replies."""
        mid = getattr(sent, 'message_id', None)
        if (type(mid) is not int or mid <= 0 or self.memory is None or snapshot is None
                or state.history_epoch != history_epoch or configured_owner() != state.owner_id
                or not self._same_delivery_controls(snapshot, self._dialog_snapshot(state))
                or not self._privacy_current(privacy, snapshot)
                or not all(self._academic_current(guard) for guard in source_guards)):
            return False
        if policy is not None:
            # A manual message can advance both the context epoch and the
            # learned-style revision. Compare the actual access controls.
            current = self._personal_policy(snapshot)
            if (current is None or current.global_revision != policy.global_revision
                    or current.enabled != policy.enabled or current.authority != policy.authority
                    or current.history_sources != policy.history_sources
                    or current.contact_categories != policy.contact_categories):
                return False
        self.memory.remember(snapshot.key, mid, 'assistant', text)
        self._record_assistant(snapshot.key, sent, text, reply_to=reply_to)
        return True

    def _history_scope(self, snapshot):
        privacy = self._privacy_snapshot(snapshot)
        return (snapshot.control_revision, snapshot.global_revision,
                (privacy.global_revision, privacy.recipient_revision) if privacy is not None else None)

    def _remember_overtaken_text(self, state, event):
        """Save only previously admitted peer text. Never resume its reply or media jobs."""
        expected = state.queued_history.get(event.message_id)
        if expected is None:
            return
        snapshot = self._dialog_snapshot(state)
        if snapshot is None or snapshot.excluded or self._history_scope(snapshot) != expected[0]:
            return
        if self.academic_prepare is not None:
            from academic_integration import MemoryPreparation
            if self.academic_prepare(snapshot.key) is not MemoryPreparation.CURRENT:
                return
        text = event.text or event.caption
        sender = event.from_user
        if save_message(*state.key, event.message_id, sender.id, sender.full_name,
                        observed_username(getattr(sender, 'username', None)), text, selected_media(event)[0], None):
            self.memory.remember(snapshot.key, event.message_id, 'human', text)

    async def _ingest(self, kind, event, update, context, state, cancellation, order,
                      memory_epoch=0, *, reply_suppressed=False, grok_lease=None, archive_epoch=0,
                      preserve_pending_ack=False):
        async with state.ingest_lock:
            if (state.memory_epoch != memory_epoch
                    or self._hard_paused(state.owner_id, state.key)):
                if (kind != 'message' or state.memory_epoch == memory_epoch
                        or event.message_id not in state.queued_history):
                    return
            if not await self._trusted_connection(context, state.key[0]):
                self._invalidate(state)
                return
            if (state.memory_epoch != memory_epoch
                    or self._hard_paused(state.owner_id, state.key)):
                if kind == 'message' and state.memory_epoch != memory_epoch:
                    self._remember_overtaken_text(state, event)
                return
            if kind == 'message' and get_message(event.chat.id, event.message_id) is not None:
                return  # Includes archives made before per-event claims existed.
            if self.memory is not None:
                if not self._notification_owner_current(state) or state.memory_epoch != memory_epoch:
                    return
                key = self._dialog_key(state)
                if kind == 'message':
                    self.memory.ensure_dialog(key, event.from_user.full_name[:100],
                                              username=getattr(event.from_user, 'username', None))
                snapshot = self.memory.snapshot(key)
                if kind == 'message' and (snapshot is None or snapshot.excluded):
                    return
                if kind == 'message' and self.academic_prepare is not None:
                    if order <= state.academic_cutoff_order:
                        return
                    from academic_integration import MemoryPreparation
                    try:
                        preparation = self.academic_prepare(key)
                    except Exception:
                        preparation = MemoryPreparation.BLOCKED
                    if preparation is not MemoryPreparation.CURRENT or not self._admitted_controls(state, snapshot):
                        # All workers and uncommitted media from before this boundary lose their reply.
                        # Later events already queued on ingest_lock keep their independent order.
                        state.academic_cutoff_order = max(state.academic_cutoff_order, order - 1)
                        state.discard_through_order = max(state.discard_through_order, state.academic_cutoff_order)
                        state.pending.clear()
                        state.unanswered_since = state.last_input
                        self._invalidate(state, clear=False)
                        if preparation not in (MemoryPreparation.CURRENT, MemoryPreparation.CLEARED):
                            return
                        snapshot = self.memory.snapshot(key)
                        if (snapshot is None or snapshot.excluded or not self.memory.is_current(snapshot)
                                or not self._notification_owner_current(state) or self._hard_paused(state.owner_id, state.key)):
                            return
                    state.academic_controls = (snapshot.control_revision, snapshot.global_revision)
                if self.personalization is not None and snapshot is not None:
                    marker = (str(event.message_id) if kind != 'delete' else ','.join(map(str, event.message_ids)))
                    if kind == 'edit':
                        marker += ':' + str(getattr(event, 'edit_date', None))
                    self.personalization.invalidate_context(key, kind + ':' + marker)
            if kind == "edit":
                if self.memory is not None and snapshot is not None:
                    self.memory.invalidate_message(key, event.message_id)
                    transcript = get_voice_transcript(*state.key, event.message_id)
                    current = '\n\n'.join(part for part in (event.text or event.caption, transcript) if part)
                    if current:
                        self.memory.remember(key, event.message_id, 'human', current, voice=bool(transcript))
                if self._notification_owner_current(state):
                    await self.edited(update, context, expected_owner=state.owner_id,
                                      owner_guard=lambda: (state.memory_epoch == memory_epoch
                                          and self._notification_owner_current(state)))
                return
            if kind == "delete":
                if self.memory is not None and snapshot is not None:
                    for message_id in event.message_ids:
                        self.memory.invalidate_message(key, message_id, deleted=True)
                # A deletion may arrive while the original media is downloading.
                # Only this conversation's background intake waits; PTB and owner
                # takeover remain free, and the reply was invalidated at ingress.
                for message_id in event.message_ids:
                    media = self.media_tasks.get((*state.key, message_id))
                    if media is not None:
                        await asyncio.shield(media)
                    if state.memory_epoch != memory_epoch or not self._notification_owner_current(state):
                        return
                if self._notification_owner_current(state):
                    await self.deleted(update, context, expected_owner=state.owner_id,
                                       owner_guard=lambda: (state.memory_epoch == memory_epoch
                                           and self._notification_owner_current(state)))
                return
            text = event.text or event.caption or None
            sender = event.from_user
            media_type = selected_media(event)[0]
            if not save_message(state.key[0], event.chat.id, event.message_id,
                                sender.id, sender.full_name, observed_username(getattr(sender, 'username', None)),
                                text, media_type, None):
                return
            image = self._image_descriptor(event, state.owner_id)
            document = self._document_admitted(event)
            if self.memory is not None and media_type=='document' and not document:
                reason = ('пустой файл' if getattr(event.document,'file_size',None)==0
                          else 'размер неизвестен или превышает лимит чтения')
                text = '\n\n'.join(filter(None,(text,'[Содержимое документа не прочитано: '+reason+'.]')))
            if self.memory is not None and text and image is None and not document and not (getattr(event, 'voice', None)
                                                         or getattr(event, 'video_note', None) or getattr(event,'video',None)):
                self.memory.remember(key, event.message_id, 'human', text,
                                     voice=False)
            media_key = (*state.key, event.message_id)
            media_task = self._start_archive(event, context, media_key, state=state) if media_type else None
            if document:
                can_reply = (not reply_suppressed and self._allowed(state)
                    and self._grok_lease_current(state, grok_lease) and state.cancellation == cancellation)
                if media_task is None or self.document_jobs >= 4:
                    self._reject_voice(state, cancellation, order)
                    return
                self._spawn(self._process_document(event, media_task, context, state, cancellation,
                    order, grok_lease, reply_admitted=can_reply, archive_epoch=archive_epoch,
                    memory_epoch=memory_epoch), state=state, intake=True, document=True)
                return
            if image is not None:
                can_reply = (not reply_suppressed and self._allowed(state)
                    and self._grok_lease_current(state, grok_lease) and state.cancellation == cancellation)
                if media_task is None or self.image_jobs >= 4:
                    self._reject_voice(state, cancellation, order)
                    return
                self._spawn(self._process_image(event, image, media_task, context, state, cancellation,
                    order, grok_lease, reply_admitted=can_reply, archive_epoch=archive_epoch,
                    memory_epoch=memory_epoch), state=state, intake=True, image=True)
                return
            voice = self._voice_descriptor(event)
            if voice is not None:
                can_reply = (not reply_suppressed and self._allowed(state)
                             and self._grok_lease_current(state, grok_lease)
                             and state.cancellation == cancellation)
                if (media_task is None or self.voice_jobs >= self.voice_policy.max_pending
                        or (not can_reply and not self.archive_speech)):
                    self._reject_voice(state, cancellation, order)
                    if can_reply and state.cancellation == cancellation:
                        await self._speech_status_notice(context,state,'voice_busy')
                    return
                # ASR runs outside the intake lock; edits/deletions/other messages
                # can be archived while the shared reply worker waits for its text.
                self._spawn(self._process_voice(event, voice, media_task, context,
                                                state, cancellation, order, grok_lease,
                                                reply_admitted=can_reply, archive_epoch=archive_epoch,
                                                memory_epoch=memory_epoch),
                            state=state, intake=True, voice=True)
                return
            if (getattr(event,'voice',None) or getattr(event,'video_note',None) or getattr(event,'video',None)):
                if not reply_suppressed and state.cancellation == cancellation:
                    await self._speech_status_notice(context,state,self._voice_rejection_code(event))
                return
            if (reply_suppressed or not (preserve_pending_ack or self._eligible_text(text, state)) or not self._allowed(state)
                    or not self._grok_lease_current(state, grok_lease)
                    or state.cancellation != cancellation):
                return
            self._add_pending(event, text, order, context, state, grok_lease)

    def _add_pending(self, event, text, order, context, state, grok_lease=None, *, video_ids=(), speech_hint=''):
        if order <= state.discard_through_order or not self._grok_lease_current(state, grok_lease):
            return
        state.pending[event.message_id] = PendingReply(event, text, order, grok_lease, tuple(video_ids), speech_hint)
        if len(state.pending) > self.policy.max_pending_messages:
            self._invalidate(state)
            return
        state.wake.set()
        if state.worker is None or state.worker.done():
            previous_worker = state.worker
            try:
                state.worker = self._spawn(self._reply_worker(context, state), state=state)
            except BaseException:
                # Creation failure consumed this attempt too. Do not leave its
                # text for a later input to start an unrequested replay.
                if (self.conversations.get(state.key) is state
                        and state.worker is previous_worker):
                    state.pending.clear()
                self._retire(state)
                raise

    def _reject_voice(self, state, cancellation, order):
        if state.cancellation != cancellation:
            return
        # Recognition may finish after a later text. Close only this input and
        # all earlier input, including voice jobs still waiting for media/ASR.
        # A later text remains eligible. The floor prevents an old task from
        # resurrecting its reply after the pending dictionary was cleared.
        state.discard_through_order = max(state.discard_through_order, order)
        for key, pending in tuple(state.pending.items()):
            if pending.order <= order:
                state.pending.pop(key, None)
        state.version += 1
        state.wake.set()

    async def _process_voice(self, event, voice, media_task, context, state, cancellation, order,
                             grok_lease=None, *, reply_admitted=True, archive_epoch=None, memory_epoch=None,
                             owner_current=None, audio_only=False):
        def archive_allowed():
            if (self.closing or configured_owner() != state.owner_id or state.owner_id is None
                    or state.archive_epoch != archive_epoch or state.memory_epoch != memory_epoch
                    or order <= state.academic_cutoff_order):
                return False
            snapshot = self._dialog_snapshot(state)
            if snapshot is None or snapshot.excluded or not self._admitted_controls(state, snapshot):
                return False
            row = get_message(event.chat.id, event.message_id)
            return (row is not None and row['business_connection_id'] == state.key[0]
                    and not row['deleted'] and row['sender_id'] in (state.owner_id, event.chat.id)
                    and row['media_type'] == voice.source)
        def guard(_stage):
            if owner_current is not None:
                return owner_current()
            if self.archive_speech:
                return archive_allowed()
            return (self._allowed(state) and state.cancellation == cancellation
                    and order > state.discard_through_order
                    and self._grok_lease_current(state, grok_lease))
        async def authorize():
            return await self._trusted_connection(context, state.key[0], require_reply=not self.archive_speech)
        try:
            await asyncio.shield(media_task)
            if not guard("archive_complete") or not await authorize() or not guard('admission'):
                if self.archive_speech:
                    raise VoiceRejected('voice_archive_no_longer_authorized')
                self._reject_voice(state, cancellation, order)
                return
            transcript, video_ids, sampled = await self._understand_speech(
                voice, state, guard=guard, authorize=authorize, grok_lease=grok_lease, audio_only=audio_only)
            # A connection may be revoked during the paid call even before its
            # Telegram connection_changed event is observed. Recheck read access.
            if not guard("before_archive"):
                raise VoiceRejected('voice_archive_no_longer_authorized')
            if (self.archive_speech or sampled) and (not await authorize() or not guard('after_archive_authorization')):
                raise VoiceRejected('voice_archive_no_longer_authorized')
            if not save_voice_transcript(*state.key, event.message_id, transcript.text,
                                         transcript.duration_seconds):
                if owner_current is None:
                    self._reject_voice(state, cancellation, order)
                return
            text = "\n\n".join(part for part in (event.caption, transcript.text) if part)
            if self.memory is not None:
                role = 'owner' if event.from_user.id == state.owner_id else 'human'
                self.memory.remember(self._dialog_key(state), event.message_id, role, text, voice=True)
            if self.voice_retention is not None:
                self.voice_retention.discard(*state.key, event.message_id)
            if (not reply_admitted or not self._allowed(state) or state.cancellation != cancellation
                    or order <= state.discard_through_order or not self._grok_lease_current(state, grok_lease)
                    or event.from_user.id == state.owner_id):
                return
            if not self._eligible_text(text, state):
                self._reject_voice(state, cancellation, order)
                return
            self._add_pending(event, text, order, context, state, grok_lease, video_ids=video_ids)
        except Exception as error:
            from abuse_limits import AbuseRejected
            abuse = isinstance(error, AbuseRejected)
            code = error.args[0] if isinstance(error,VoiceRejected) and error.args else 'speech_unavailable'
            if not isinstance(code,str):
                code = 'speech_unavailable'
            try:
                notice_current = state.cancellation == cancellation and guard('failure_notice')
            except Exception:
                notice_current = False
            hint = {
                'speech_unintelligible': 'Не удалось разобрать слова. Можешь повторить голосом или написать текстом?',
                'transcription_failed': 'Сейчас не удалось обработать запись. Попробуй чуть позже или напиши текстом',
            }.get(code) if voice.source in {'voice', 'video_note'} else None
            if not hint and owner_current is None:
                self._reject_voice(state, cancellation, order)
            # The request/decoder has settled. Remove only its exact registered
            # speech file; an uncertain provider attempt stays charged/reserved.
            # Shutdown cancellation does not enter this block while work runs.
            cleanup = getattr(self.voice_retention, 'discard_failed', None)
            if callable(cleanup):
                try:
                    cleanup(*state.key, event.message_id)
                except Exception:
                    print('Failed speech archive cleanup unavailable.')
            print("Voice processing unavailable; text archive retained and no automatic retry.")
            if hint:
                if (notice_current and reply_admitted and event.from_user.id == event.chat.id
                        and event.chat.id != state.owner_id and self._allowed(state)
                        and await authorize() and state.cancellation == cancellation and self._allowed(state)):
                    self._add_pending(event, '', order, context, state, grok_lease, speech_hint=hint)
                    if code == 'transcription_failed':
                        await self._speech_status_notice(context,state,code)
                return
            if abuse and notice_current:
                await self._abuse_status_notice(context, state, error)
            elif (notice_current and state.cancellation == cancellation
                    and code not in {'voice_stale_or_forbidden','voice_archive_no_longer_authorized','voice_usage_denied'}
                    and await authorize() and state.cancellation == cancellation):
                await self._speech_status_notice(context,state,code)

    async def _understand_speech(self, voice, state, *, guard, authorize, grok_lease=None, audio_only=False):
        """One immutable video budget follows visual, audio and the later reply."""
        from abuse_limits import (AbuseRejected, RequestScope, admit_work, begin_video,
                                  bind_scope, require_video_model)
        video_ids = ()
        if voice.source in {'video', 'video_note'}:
            admit_work('video', state.owner_id, voice.business_connection_id, voice.chat_id,
                       str(voice.message_id), fingerprint=voice.file_unique_id, size=voice.declared_bytes)
            video_ids = (begin_video(state.owner_id, voice.business_connection_id, voice.chat_id,
                                     voice.message_id, file_unique_id=voice.file_unique_id),)
        else:
            admit_work('voice', state.owner_id, voice.business_connection_id, voice.chat_id,
                       str(voice.message_id), fingerprint=voice.file_unique_id, size=voice.declared_bytes)
        scope = RequestScope(state.owner_id, voice.business_connection_id, voice.chat_id,
                             'media:' + str(voice.message_id), video_ids)
        with bind_scope(scope):
            # An enabled unpriced provider must fail before visual or audio work.
            if video_ids:
                require_video_model('grok' if grok_lease is not None or self._grok_mode(state) != 'normal'
                                    else 'gpt-5.6-luna')
            visual, sample = '', None
            # A round Telegram message is a spoken turn. A frame description would
            # pollute the transcript used for calendar and timetable lookups.
            # Both kinds still share the per-video cost cap above.
            if voice.source == 'video' and not audio_only and self.video_understanding is not None:
                try:
                    sample, visual = await self.video_understanding.process(voice, state.owner_id,
                        guard=guard, authorize=authorize)
                    self.analysis_used = True
                except AbuseRejected:
                    raise
                except Exception as error:
                    if isinstance(error, ValueError) and error.args and error.args[0] == 'video_forbidden':
                        raise VoiceRejected('voice_stale_or_forbidden') from None
                    if isinstance(error, ValueError) and error.args and error.args[0] in {'video_duplicate', 'video_daily_limit'}:
                        raise AbuseRejected('abuse_duplicate' if error.args[0] == 'video_duplicate'
                                            else 'abuse_media_limit') from None
                    visual = '[Изображение видео не разобрано; нельзя делать выводы о кадрах.]'
            if sample is not None and not sample.has_audio:
                from voice_pipeline import VoiceTranscript
                transcript = VoiceTranscript('[У видео нет звуковой дорожки.]', sample.duration_seconds,
                    voice.business_connection_id, voice.chat_id, voice.message_id)
            else:
                try:
                    transcript = await self.voice_service.process(voice, guard=guard, authorize=authorize)
                except AbuseRejected:
                    raise
                except Exception as error:
                    if isinstance(error, VoiceRejected) and error.args and error.args[0] == 'voice_usage_denied':
                        raise AbuseRejected('abuse_media_limit') from None
                    if sample is None:
                        raise
                    from voice_pipeline import VoiceTranscript
                    transcript = VoiceTranscript('[Речь из видео не расшифрована.]', sample.duration_seconds,
                        voice.business_connection_id, voice.chat_id, voice.message_id)
            if visual:
                combined = '[Аудиодорожка видео]\n' + transcript.text
                if len(combined) + len(visual) + 2 > 12000:
                    raise VoiceRejected('invalid_or_oversized_transcript')
                transcript = replace(transcript, text=combined + '\n\n' + visual)
            return transcript, video_ids, sample is not None

    def _claim_speech_failure_hint(self, state):
        """One attempt even when Telegram accepts a notice but its receipt is lost."""
        tick = self.monotonic()
        if tick < state.next_speech_failure_hint:
            return False
        now = self.clock()
        identity = (state.owner_id, state.key, int(now // SPEECH_FAILURE_HINT_INTERVAL))
        event_key = 'speech-failure-hint:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        try:
            if not claim_business_event(event_key, now=now):
                return False
        except (OSError, sqlite3.Error):
            return False
        state.next_speech_failure_hint = tick + SPEECH_FAILURE_HINT_INTERVAL
        return True

    async def _abuse_status_notice(self, context, state, error):
        await self._private_reply_status_notice(context, state, self._dialog_snapshot(state),
                                                self._abuse_reason(error))

    @staticmethod
    def _abuse_reason(error):
        return {'video_budget_exceeded': 'video_budget', 'video_cost_unavailable': 'cost_unavailable',
                'abuse_limits_unavailable': 'abuse_unavailable', 'abuse_scope_invalid': 'abuse_unavailable',
                'abuse_duplicate': 'media_duplicate'}.get(getattr(error, 'reason', ''), 'abuse_limit')

    async def _archive(self, message, context, key, *, state=None, memory_epoch=None, owner_current=None):
        def current():
            if owner_current is not None:
                return owner_current()
            return (state is None or (not self.closing and configured_owner() == state.owner_id
                and state.memory_epoch == memory_epoch
                and not self._hard_paused(state.owner_id, state.key)))
        if not current():
            return
        if self.voice_retention is not None and (getattr(message, 'voice', None)
                                                 or getattr(message, 'video_note', None) or getattr(message,'video',None)):
            self.voice_retention.prune()
        async with self.media_slots:
            if not current():
                return
            media_type, media_path = await self.archive(message, context)
        if media_type is not None:
            attach_message_media(message.chat.id, message.message_id, media_type, media_path)
            if current() and self.memory is not None and media_path and media_type in {'document', 'photo', 'video', 'audio'}:
                try:
                    register_attachment(message, configured_owner())
                except Exception:
                    print('File catalog metadata unavailable; original archive retained.')
            if media_type in {'voice', 'video_note', 'video'} and media_path and self.voice_retention is not None:
                self.voice_retention.register(*key)

    async def _reply_worker(self, context, state):
        try:
            await self._reply_loop(context, state)
        finally:
            # Unexpected/malformed provider results are never silently retried
            # when a future update creates the next worker.
            state.pending.clear()

    def _store_public_document_analysis(self, state, snapshot, privacy, message, analysis):
        if privacy is None or not privacy.managed:
            if not self.memory.commit_summary(snapshot, source_digest(snapshot)):
                raise AnalysisStale
        fresh = self._dialog_snapshot(state)
        if not self._same_delivery_controls(snapshot, fresh):
            raise AnalysisStale
        update_message_analysis(message.chat.id, message.message_id, analysis)
        return fresh

    async def _notify_public_document_analysis(self, context, state, version, snapshot,
                                               privacy, personal, message, analysis):
        epoch = state.memory_epoch
        def allowed():
            return (self._allowed(state, version) and self._delivery_current(state, snapshot, epoch)
                    and self._personal_current(personal) and self._privacy_current(privacy, snapshot))
        if analysis is not None and analysis.importance > 6 and allowed():
            try:
                await self.notify(message, analysis, context, expected_owner=state.owner_id, owner_guard=allowed)
            except Exception:
                print('Public document important notice unconfirmed; no automatic retry.')

    @staticmethod
    def _academic_current(guard):
        try:
            return guard is None or guard() is True
        except Exception:
            return False

    async def _run_analysis(self, text, state, version, preparation_snapshot=None, *, official_document='', document_sent=False):
        # Short memory and the final model share one wall-clock allowance. A
        # cancelled provider keeps its durable budget reservation; the shielded
        # task retains its worker slot until cancellation has actually finished.
        arguments = (text, state, version, preparation_snapshot)
        if self.memory is None and self.analyze_async is None:
            return await self._run_analysis_inner(*arguments, official_document=official_document, document_sent=document_sent)
        try:
            from provider_clients import reply_timeout
            async with asyncio.timeout(reply_timeout(MAX_ASYNC_ANALYSIS_SECONDS)) as deadline:
                outcome = await self._run_analysis_inner(*arguments, official_document=official_document, document_sent=document_sent)
            # The inner routine turns cancellation into a private outcome, so
            # also inspect the context when it consumed the timeout cancellation.
            return AnalysisOutcome('failed','model_timeout') if deadline.expired() else outcome
        except TimeoutError:
            return AnalysisOutcome('failed','model_timeout')

    async def _run_analysis_inner(self, text, state, version, preparation_snapshot=None, *, official_document='', document_sent=False):
        # Creating a child task yields once; owner/new-input updates may run in
        # that interval. Check again before entering the asynchronous provider.
        try:
            if not self._allowed(state, version) or state.ingesting:
                return AnalysisOutcome("not_started")
            self.analysis_used = True
            if self.memory is not None:
                from dialog_request import DialogRequest
                snapshot = preparation_snapshot or self._dialog_snapshot(state)
                if snapshot is None or snapshot.excluded or not self.memory.is_current(snapshot):
                    return AnalysisOutcome('not_started')
                # Expiry may fall between the loop's last lease check and its
                # fresh preparation snapshot. A normal snapshot must never
                # authorize an input originally admitted for a Grok lease.
                if any(pending.grok_lease is not None and (
                        pending.grok_lease.style != snapshot.style
                        or pending.grok_lease.expires_at != snapshot.grok_expires_at)
                       for pending in state.pending.values()):
                    return AnalysisOutcome('not_started')
                batch_ids = set(state.pending)
                privacy_lease = self._privacy_snapshot(snapshot)
                personal_policy = self._personal_policy(snapshot)
                after_sequence = (privacy_lease.history_after_sequence
                    if privacy_lease is not None and privacy_lease.managed else None)
                # Sequence fences track revocations. Telegram IDs track when
                # each message was sent, even if its ASR finished out of order.
                before_id = max(batch_ids) if batch_ids else None
                if hasattr(self.memory, 'short_memory_entries'):
                    entries = self.memory.short_memory_entries(snapshot, exclude_ids=batch_ids,
                        after_sequence=after_sequence, before_message_id=before_id)
                else:
                    prior = (e for e in snapshot.initial + snapshot.retained
                        if e.message_id not in batch_ids and (before_id is None or e.message_id < before_id)
                        and (after_sequence is None or e.sequence > after_sequence))
                    entries = tuple(sorted(prior, key=lambda e: e.message_id)[-RECENT_MESSAGE_LIMIT:])
                history = tuple((entry.role, entry.text, entry.voice) for entry in entries)
                excerpt = ''
                if (self.archive_retrieval is not None
                        and (privacy_lease is None or not privacy_lease.managed)):
                    # The source adapter must scope its lookup to snapshot.key.
                    # Imports never cross a privacy fence as newly created rows.
                    # The older search must not reintroduce the live window, the
                    # incoming burst or later messages under an archive label.
                    archive_before = min(batch_ids, default=None)
                    if entries:
                        first_recent = entries[0].message_id
                        archive_before = first_recent if archive_before is None else min(first_recent, archive_before)
                    excerpt = self.archive_retrieval(snapshot, text, before_message_id=archive_before)
                    if not isinstance(excerpt, str) or len(excerpt) > 1500 or '\x00' in excerpt:
                        raise ValueError('Invalid bounded archive retrieval.')
                mode = snapshot.mode if snapshot.mode != 'auto' else snapshot.global_mode
                grok_mode = snapshot.style if snapshot.style in ACTIVE_GROK_STYLES else 'normal'
                request = DialogRequest(text=text, history=history, earlier_archive=excerpt, scoped_recent_history=True,
                                        official_document=official_document, document_sent=document_sent,
                                        mode=mode, harsh=grok_mode != 'normal', grok_mode=grok_mode,
                                        initial=bool(snapshot.initial), general_context=snapshot.general_context,
                                        person_context=snapshot.dialog_context,
                                        has_attachments=any(getattr(p.message, 'document', None)
                                            or getattr(p.message, 'photo', None) or getattr(p.message, 'video', None)
                                            for p in state.pending.values()))
                request=replace(request,recipient_name=getattr(snapshot,'confirmed_name',''))
                if privacy_lease is not None:
                    from private_reply_policy import prepare_private_request
                    request = prepare_private_request(request, entries, privacy_lease)
                from short_memory import short_summary, ShortMemoryStale
                def short_context_current():
                    return (self._allowed(state,version) and not state.ingesting
                        and self.memory.is_current(snapshot)
                        and self._privacy_current(privacy_lease,snapshot)
                        and self._personal_current(personal_policy))
                doc_quote, doc_current = await self._quoted_document(state,snapshot,privacy_lease,short_context_current,text)
                if doc_quote and not short_context_current():
                    return AnalysisOutcome('stale')
                if doc_quote:
                    from dialog_request import MAX_CONTENT_CHARS
                    augmented = request.text+'\n\n'+doc_quote
                    if doc_current is None or len(augmented)>MAX_CONTENT_CHARS:
                        return AnalysisOutcome('failed','quoted_document_unavailable')
                    request = replace(request,text=augmented,has_attachments=True)
                # Speech already consumed a provider slot. Keep the same authorized
                # history window, using local excerpts so ASR and both answer models
                # fit in the peer's six-call burst for two consecutive voice notes.
                speech_batch = any(getattr(p.message, 'voice', None) or getattr(p.message, 'video_note', None)
                                   for p in state.pending.values())
                try:
                    digest = await short_summary(snapshot,entries,lease=privacy_lease,
                        current=short_context_current,allow_synthesis=(not speech_batch and grok_mode=='normal'
                            and not (personal_policy is not None and personal_policy.enabled
                                and personal_policy.style=='troll' and personal_policy.special_state=='manual')))
                except ShortMemoryStale:
                    return AnalysisOutcome('stale')
                request = replace(request,summary=digest)
                academic_context = ''
                academic_current = None
                academic_status = ''
                schedule_reference = None
                publication_dates = ()
                if self.academic_retrieval is not None:
                    # Only the same-dialogue history that survived the privacy
                    # fence may restore the topic of a short follow-up.
                    kwargs = {'history': request.history} if self.academic_history else {}
                    from academic_conversation import material_query, schedule_parts, schedule_reference as from_source
                    material = material_query(text, request.history)
                    lookup = text if material is None else material
                    schedule = schedule_parts(text)
                    if schedule:
                        lookup = schedule[0]
                    evidence = self.academic_retrieval(snapshot, '' if official_document else lookup, **kwargs)
                    academic_context = evidence if isinstance(evidence,str) else evidence.rendered
                    academic_current = None if isinstance(evidence,str) else evidence.current
                    if not isinstance(evidence,str) and getattr(evidence, 'access', False) is True:
                        status = getattr(evidence, 'status', '')
                        if status in {'evidence', 'no_match', 'access_only', 'unsupported'}:
                            academic_status = status
                    if not self._academic_current(academic_current):
                        return AnalysisOutcome('stale')
                    if academic_current is not None and not (official_document or doc_quote):
                        if academic_status=='evidence':
                            publication_dates=getattr(evidence,'publication_dates',())
                        scope_answer=getattr(evidence,'source_scope_answer','')
                        if scope_answer:
                            from academic_conversation import ScheduleReference
                            schedule_reference=ScheduleReference(scope_answer,False)
                    # The separate source never becomes this person's raw history.
                    if official_document:
                        academic_context = ''
                        academic_status = ''
                    elif schedule and academic_current is not None:
                        schedule_reference = from_source(schedule, academic_context)
                    table = getattr(evidence, 'timetable', None)
                    if table and table.standalone and not official_document and not doc_quote:
                        from academic_conversation import ScheduleReference
                        schedule_reference = ScheduleReference(table.text, bool(schedule and schedule[1]))
                request = replace(request, academic_context=academic_context, academic_status=academic_status)
                request = self._personal_request(request, snapshot, personal_policy, privacy_lease)
                person_current = None
                if self.person_retrieval is not None and (privacy_lease is None or not privacy_lease.managed):
                    # A privacy-managed dialogue cannot regain archived private
                    # facts through this optional historical quotation channel.
                    try:
                        evidence = self.person_retrieval(snapshot, text)
                    except Exception:
                        evidence = None
                    if evidence is not None and getattr(evidence, 'rendered', ''):
                        person_current = evidence.current
                        if not callable(person_current) or not self._academic_current(person_current):
                            return AnalysisOutcome('stale')
                        request = replace(request, person_profile=evidence.rendered)
                if doc_current is not None:
                    # Ephemeral quotations need identical revalidation before
                    # the provider, drafting, TTS and every possible send.
                    archived_person_current = person_current
                    person_current = lambda: doc_current() and self._academic_current(archived_person_current)
                # Resolve the effective owner-selected mode first: stealth can
                # override the ordinary dialogue mode. Automatic document work
                # uses Sol without overriding explicit Luna/Sol or Grok fields.
                if request.mode == 'auto' and (official_document or doc_quote or any(getattr(p.message, 'document', None)
                                                   for p in state.pending.values())):
                    request = replace(request, mode='sol')
                if (not self._privacy_current(privacy_lease, snapshot)
                        or not self._academic_current(person_current)):
                    return AnalysisOutcome('stale')
                result = await self.analyze_dialog(request)
                if (not self._academic_current(academic_current)
                        or not self._academic_current(person_current)
                        or not self._privacy_current(privacy_lease, snapshot)
                        or not self._personal_current(personal_policy)
                        or not self._allowed(state, version) or not self.memory.is_current(snapshot)):
                    return AnalysisOutcome('stale')
                if not doc_quote:
                    if publication_dates:
                        from academic_conversation import attribute_report_dates
                        attributed=attribute_report_dates(result.suggested_reply,publication_dates)
                        if attributed!=result.suggested_reply:
                            result=copy(result)
                            result.suggested_reply=attributed
                    result = self._ordinary_conversation_result(result, text, official_document=bool(official_document),
                        request=request, schedule_reference=schedule_reference)
                else:
                    schedule_reference = None
                if not (official_document or doc_quote or schedule_reference) and request.grok_style == 'normal':
                    from public_web_search import answer_public_query, informational_result, peer_query
                    topic = peer_query(text, state.pending, *state.key)
                    if topic is not None and informational_result(result):
                        # Only the typed public topic goes to search. Existing decision and
                        # delivery gates still own access, actions and manual takeover.
                        result.suggested_reply = await answer_public_query(topic, request.model)
                        if (not self._allowed(state, version) or not self.memory.is_current(snapshot)
                                or not self._privacy_current(privacy_lease, snapshot)
                                or not self._personal_current(personal_policy)
                                or not self._academic_current(academic_current)
                                or not self._academic_current(person_current)):
                            return AnalysisOutcome('stale')
                decision = self._personal_semantics(result, personal_policy)
                snapshot, decision = self._stop_legacy_after_semantics(snapshot, decision)
                if decision is not None:
                    personal_policy = decision.policy
                value = PreparedDialogAnalysis(result, snapshot, privacy_lease, personal_policy, decision,
                                               academic_current, person_current, schedule_reference,
                                               recent_event_context(text, request.history))
            elif self.analyze_async is not None:
                value = await self.analyze_async(text)
            else:
                # Compatibility only; no false total-deadline promise for threads.
                value = await asyncio.to_thread(self.analyze, text)
            return AnalysisOutcome("completed", value)
        except asyncio.CancelledError:
            return AnalysisOutcome("cancelled")
        except ContextBudgetUnavailable as error:
            return AnalysisOutcome("context_budget_unavailable", error.reason)
        except Exception as error:
            # Python 3.14 shield logs child exceptions after outer cancellation.
            # Keep raw errors out of the child task's exception/result/repr.
            from abuse_limits import AbuseRejected
            from claude_budget import ClaudeBudgetError
            if isinstance(error,ClaudeBudgetError):
                return AnalysisOutcome('failed','claude_budget' if error.reason=='claude_monthly_limit'
                                       else 'claude_accounting')
            if isinstance(error, AbuseRejected):
                reason=('text_duplicate' if error.reason=='abuse_duplicate'
                        and not any(p.video_ids for p in state.pending.values()) else self._abuse_reason(error))
                return AnalysisOutcome('failed', reason)
            return AnalysisOutcome("failed", AnalysisFailure(getattr(error,'reason',None)).reason)

    async def _await_analysis(self, text, state, version, preparation_snapshot=None, *, official_document='', document_sent=False):
        # The reply worker owns the semaphore while this child runs. Neither
        # owner activity nor cancellation of that worker releases its paid slot
        # early. On shutdown the async implementation reaches its own deadline.
        if official_document:
            coroutine = self._run_analysis(text, state, version, preparation_snapshot,
                                           official_document=official_document, document_sent=document_sent)
        else:
            coroutine = (self._run_analysis(text, state, version) if self.memory is None else
                         self._run_analysis(text, state, version, preparation_snapshot))
        task = asyncio.create_task(coroutine,
                                   name="secretary-business-analysis")
        try:
            outcome = await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            # Consume a failed task without exposing its exception or returning
            # its possibly stale result. Multiple cancellation requests are safe.
            if not task.cancelled():
                task.exception()
            raise
        if outcome.status == "not_started":
            raise AnalysisNotStarted
        if outcome.status == "context_budget_unavailable":
            raise ContextBudgetUnavailable(outcome.value)
        if outcome.status in {'stale', 'cancelled'}:
            raise AnalysisStale
        if outcome.status != "completed":
            raise AnalysisFailure(outcome.value)
        return outcome.value

    async def _private_reply_status_notice(self, context, state, snapshot, reason):
        """Fixed owner-only status, once per dialogue/reason/15-minute window."""
        messages = {
            'model_timeout':'ИИ не успел подготовить ответ за отведённое время.',
            'model_incomplete':'ИИ вернул неполный ответ; отправка остановлена.',
            'model_invalid':'Не удалось проверить формат ответа ИИ; отправка остановлена.',
            'model_unavailable':'Сейчас не удалось подготовить ответ ИИ.',
            'claude_budget':'Остатка месячного бюджета Claude недостаточно для безопасного запуска следующего ответа с учётом удержанных сумм. Платный ответ остановлен; проверь раздел «Расходы».',
            'claude_accounting':'Платный ответ Claude остановлен: не удалось надёжно проверить или сохранить учёт расходов. Проверь раздел «Расходы»; неопределённые списания остаются зарезервированными.',
            'draft_owner':'Ответ требует твоего решения и сохранён в разделе «Черновики».',
            'draft_document':'Ответ сохранён в «Черновиках»: сначала нужно проверить документ.',
            'speech_disabled':'Распознавание голосовых и аудио из видео сейчас выключено.',
            'speech_limits':'Запись не обработана: допустимы голосовые и MP4 с аудио до 8 МиБ и 3 минут.',
            'speech_busy':'Не удалось принять запись в обработку: очередь занята или файл недоступен.',
            'speech_unavailable':'Не удалось расшифровать запись. Возможны ошибка распознавания, неподдерживаемый формат или отсутствие аудио.',
            'abuse_limit':'Обработка остановлена: достигнут лимит запросов или объёма обработки для собеседника либо владельца.',
            'abuse_unavailable':'Платная обработка остановлена: не удалось надёжно проверить и сохранить ограничения расходов.',
            'video_budget':'Обработка видео остановлена: следующий шаг превысит общий лимит 0,20 $ на это видео, включая ответ.',
            'cost_unavailable':'Обработка видео остановлена: стоимость выбранной модели нельзя надёжно ограничить суммой 0,20 $.',
            'media_duplicate':'Этот запрос или медиафайл уже принимался в обработку; повторный платный вызов остановлен.',
            'file_unavailable':'Файл не отправлен: не удалось надёжно проверить источник, доступность или версию файла.',
            'file_drive_confirmation':'Запрошен файл с Google Диска. Его отправку нужно подтвердить в разделе «Файлы» после открытия доступной ссылки; автоматически файл не отправлен.',
        }
        if reason not in messages:
            return
        try:
            if not self._notification_owner_current(state):
                return
            if snapshot is not None and (self.memory is None or not self.memory.is_current(snapshot)):
                return
            identity=(state.owner_id,state.key,reason,int(self.clock()//900))
            event_key='reply-status:'+hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            if not claim_business_event(event_key,now=self.clock()):
                return
            label = getattr(snapshot,'label','')
            label=' '.join(''.join(ch if unicodedata.category(ch) not in {'Cc','Cf'} else ' '
                                  for ch in label[:100]).split()) or 'собеседником'
            ending = (' Собеседнику этот черновик не отправлен.' if reason.startswith('draft_') else
                      ' Исходное сообщение сохранено. Автоматического повтора нет; новое сообщение будет проверено заново.')
            if not self._notification_owner_current(state):
                return
            async with asyncio.timeout(5):
                await context.bot.send_message(chat_id=state.owner_id,disable_notification=True,
                    parse_mode=None,disable_web_page_preview=True,
                    text='Диалог с '+label+'. '+messages[reason]+ending)
        except Exception:
            print('Private reply status notice unconfirmed; no automatic retry.')

    async def _context_budget_notice(self, context, state, snapshot, reason='count_unavailable'):
        """One private owner notice per control snapshot; never replay a send."""
        try:
            if (snapshot is None or self.memory is None
                    or not self._notification_owner_current(state)
                    or not self.memory.is_current(snapshot)):
                return
            identity = (state.owner_id, state.key, snapshot.control_revision, snapshot.global_revision)
            event_key = 'context-budget:' + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            if not claim_business_event(event_key,now=self.clock()):
                return
            if not self._notification_owner_current(state) or not self.memory.is_current(snapshot):
                return
            # Only a bounded user label goes to the authorized owner's private chat.
            label = ' '.join(''.join(char if unicodedata.category(char) not in {'Cc', 'Cf'}
                                    else ' ' for char in snapshot.label[:100]).split())
            label = label or 'выбранным собеседником'
            details = {
                'budget_exceeded': ('Справка и недавняя переписка вместе превышают '
                    'лимит входного контекста 5× от простого запроса той же модели. '
                    'Проверь объём общей справки и справки собеседника в меню.'),
                'content_limit': ('Сообщение вместе со справкой и недавней перепиской '
                    'не помещается в технический предел запроса. Очень длинное '
                    'сообщение можно разделить на несколько частей.'),
                'count_unavailable': ('Сейчас не удалось проверить объём запроса к ИИ. '
                    'Это не означает, что твоя справка слишком длинная; '
                    'сокращать её из-за этой ошибки не нужно.'),
            }.get(reason)
            if details is None:
                details = 'Сейчас не удалось проверить объём запроса к ИИ.'
            async with asyncio.timeout(5):
                await context.bot.send_message(chat_id=state.owner_id, disable_notification=True,
                    parse_mode=None, disable_web_page_preview=True,
                    text=('Не удалось подготовить ответ для диалога с ' + label + '. '
                          + details + ' Ответ без справки не отправлен. '
                          'Исходное сообщение сохранено. Следующее новое сообщение проверим заново.'))
        except Exception:
            print('Context budget notice unconfirmed; no automatic retry.')

    async def _calendar_reply(self, context, state, version, snapshot):
        batch = sorted(state.pending.values(), key=lambda pending: pending.order)
        if not batch:
            return False
        last = batch[-1].message
        text = '\n\n'.join(pending.text for pending in batch)
        if len(text) > self.policy.max_input_chars:
            return False
        from calendar_intent import split_calendar_question
        calendar_turns = [split_calendar_question(pending.text) for pending in batch]
        turns = tuple((personal, pending.message)
                      for pending, (personal, _) in zip(batch, calendar_turns))
        academic_remainders = {pending.message.message_id: academic
                               for pending, (_, academic) in zip(batch, calendar_turns) if academic}
        if not self.calendar_reply.wants(text, message=last, owner_id=state.owner_id, key=state.key, turns=turns):
            return False

        try:
            # The calendar result must retain its original account until the
            # final Telegram rights lookup completes. A reconnect must not turn
            # an old account's busy/free answer into a reply from the new one.
            calendar_route = self.calendar_reply
            guard_factory = getattr(type(calendar_route), 'delivery_guard', None)
            source_current = (guard_factory(calendar_route, state.owner_id)
                              if guard_factory is not None else lambda: True)
            privacy_lease = self._privacy_snapshot(snapshot)
            personal_policy = self._personal_policy(snapshot) if snapshot is not None else None
        except Exception:
            self._invalidate(state)
            return True

        def current():
            if (self.calendar_reply is not calendar_route or source_current() is not True
                    or not self._privacy_current(privacy_lease, snapshot)
                    or not self._personal_current(personal_policy)):
                # A revoke must discard this calendar burst, not cause a new
                # attempt with a freshly read lease on the next worker loop.
                self._invalidate(state)
                return False
            return (self._allowed(state, version) and not state.ingesting
                    and (self.memory is None or self.memory.is_current(snapshot)))

        if not current():
            return True
        if personal_policy is not None and personal_policy.authority.get('ordinary_reply') is not True:
            state.pending.clear()
            state.unanswered_since = None
            return True
        if not await self._trusted_connection(context, state.key[0], require_reply=True):
            state.pending.clear()
            return True
        if not current():
            return True

        if (personal_policy is not None and personal_policy.enabled
                and personal_policy.style == 'flirt' and personal_policy.special_state == 'manual'):
            try:
                # This route has already parsed an actual scheduling intent;
                # do not let its model-free answer bypass the durable stop.
                decision = self.personalization.evaluate(personal_policy.key,
                    dict(task='scheduling',action='ordinary_reply',suggested_style='business',
                         business_topic=True,serious_topic=False,stop_requested=False,
                         verification_required=False,verification='not_needed',requires_owner_decision=False),
                    expected_revision=personal_policy.revision,
                    expected_global_revision=personal_policy.global_revision)
                personal_policy = decision.policy
            except Exception:
                self._invalidate(state)
                return True

        async def authorize():
            return (current() and await self._trusted_connection(context, state.key[0], require_reply=True)
                    and current())

        try:
            async with asyncio.timeout(40):
                reply = await self.calendar_reply(text, message=last, owner_id=state.owner_id,
                    key=state.key, generation=(state.cancellation, state.memory_epoch,
                        getattr(snapshot, 'control_revision', None), getattr(snapshot, 'global_revision', None)),
                    guard=current, turns=turns, authorize=authorize)
        except Exception:
            reply = ''  # Recognized scheduling errors never fall through to a guessed AI verdict.
        if not current():
            return True
        if reply is None:
            return False
        from calendar_business import CalendarReply
        handled_ids = set(reply.message_ids) if isinstance(reply, CalendarReply) else {item.message.message_id for item in batch}
        checked_at = reply.checked_at if isinstance(reply, CalendarReply) else None
        reply = reply.text if isinstance(reply, CalendarReply) else reply
        if not current():
            return True
        for pending in batch:
            if pending.message.message_id in handled_ids:
                remaining = academic_remainders.get(pending.message.message_id)
                if remaining:
                    state.pending[pending.message.message_id] = replace(pending, text=remaining)
                else:
                    state.pending.pop(pending.message.message_id, None)
        if not state.pending:
            state.unanswered_since = None
        if not reply:
            return True
        if not await authorize():
            return True
        if checked_at is not None and self.calendar_reply.clock() - checked_at > 30:
            return True
        reply=format_reply(reply,signature_enabled=not self._signature_hidden(privacy_lease, personal_policy))
        if not reply:
            return True
        try:
            # No raw calendar title/location/description can reach this typed route.
            history_epoch = state.history_epoch
            async with asyncio.timeout(10):
                sent = await context.bot.send_message(chat_id=last.chat.id,
                    business_connection_id=state.key[0], text=reply, parse_mode=None,
                    disable_web_page_preview=True)
            self._remember_delivered(state, snapshot, privacy_lease, personal_policy, history_epoch,
                                     sent, reply, last.message_id, source_current)
        except Exception:
            print('Calendar reply outcome unconfirmed; no automatic retry.')
        return True

    async def _fixed_peer_reply(self, context, state, version, snapshot, batch, body, *, source_current=None,
                                memory_note=None):
        """Bounded deterministic replies retain all current-owner/rights fences."""
        if not batch:return False
        try:
            privacy=self._privacy_snapshot(snapshot)
            policy=self._personal_policy(snapshot) if snapshot is not None else None
            def current():
                return (self._allowed(state,version) and not state.ingesting
                    and (snapshot is None or self.memory.is_current(snapshot))
                    and self._personal_current(policy) and self._privacy_current(privacy,snapshot)
                    and self._academic_current(source_current)
                    and all(self._grok_lease_current(state,p.grok_lease) for p in batch)
                    and (policy is None or policy.authority.get('ordinary_reply') is True))
            if not current():return False
            if not await self._trusted_connection(context,state.key[0],require_reply=True) or not current():return False
            if any(state.pending.get(p.message.message_id) is not p for p in batch):return False
            reply=format_reply(body,signature_enabled=not self._signature_hidden(privacy,policy))
            if not reply:return False
            for pending in batch:state.pending.pop(pending.message.message_id,None)
            if not state.pending:state.unanswered_since=None
            history_epoch = state.history_epoch
            sent=await context.bot.send_message(chat_id=state.key[1],business_connection_id=state.key[0],
                                                text=reply,parse_mode=None,disable_web_page_preview=True)
            remembered = reply if memory_note is None else memory_note
            self._remember_delivered(state, snapshot, privacy, policy, history_epoch, sent,
                                     remembered, batch[-1].message.message_id, source_current)
            return True
        except Exception:
            print('Fixed reply outcome unconfirmed; no automatic retry.')
            return False

    async def _group_timetable_reply(self, context, state, version, snapshot, pending):
        if snapshot is None or not os.getenv('STUDY_GROUP_TIMETABLE'):
            return False
        from contact_directory import ContactDirectory
        from group_timetable import direct_timetable
        from official_document_runtime import _origin
        message=pending.message
        if (not _origin(message,state,transcribed_voice=True)
                or any(getattr(message,field,None) for field in ('quote','reply_to_message','external_reply'))):
            return False
        try:
            table=direct_timetable(snapshot.key,pending.text,ContactDirectory())
        except (OSError,ValueError,sqlite3.Error):
            return False
        if table is None:
            return False
        await self._fixed_peer_reply(context,state,version,snapshot,[pending],table.text,
            source_current=table.current,memory_note='Ответ по запросу о расписании ЛКО')
        # Consume just this item, including a failed or uncertain delivery. A
        # replacement edit or separate incoming request keeps its own lifecycle.
        if state.pending.get(message.message_id) is pending:
            state.pending.pop(message.message_id)
        if not state.pending:
            state.unanswered_since=None
        return True

    async def _study_and_payment_reply(self, context, state, version, snapshot, batch):
        if snapshot is None or self.academic_retrieval is None:
            return False
        from academic_conversation import study_question_with_payment, study_reference_for_payment
        from official_document_runtime import _origin
        question=study_question_with_payment('\n'.join(p.text for p in batch))
        if question is None or any(not _origin(p.message,state,transcribed_voice=True)
                or any(getattr(p.message,field,None) for field in ('quote','reply_to_message','external_reply'))
                for p in batch):
            return False
        try:
            privacy=self._privacy_snapshot(snapshot)
            policy=self._personal_policy(snapshot)
            if not await self._trusted_connection(context,state.key[0],require_reply=True):
                return True
            source=self.academic_retrieval(snapshot,question)
            guard=getattr(source,'current',None)
            if (not callable(guard) or not self._academic_current(guard) or not self._allowed(state,version)
                    or state.ingesting or not self.memory.is_current(snapshot)
                    or not self._personal_current(policy) or not self._privacy_current(privacy,snapshot)):
                return True
            admitted=getattr(source,'access',False) is True and getattr(source,'status','')=='evidence'
            reference=study_reference_for_payment(question,source.rendered if admitted else '',
                                             getattr(source,'publication_dates',()))
            lease = await self._force_owner_draft(context,state,snapshot,policy,privacy,batch,reference,action='financial')
            if lease is None:
                return True
            if policy is not None:
                informational = self.personalization.evaluate(policy.key,
                    SemanticDecision(task='information'),expected_revision=policy.revision,
                    expected_global_revision=policy.global_revision)
                if informational.draft_only:
                    return True
            def current():
                return (self._academic_current(guard) and self._personal_current(policy)
                        and self._privacy_current(privacy,snapshot))
            await self._fixed_peer_reply(context,state,version,snapshot,batch,
                reference.answer+'\n\nОплату нужно отдельно согласовать с Виктором',source_current=current,
                memory_note='Ответ на учебный вопрос. Оплата не подтверждена')
        except (OSError, ValueError, sqlite3.Error):
            print('Mixed academic request unavailable; no automatic retry.')
        finally:
            for pending in batch:
                if state.pending.get(pending.message.message_id) is pending:
                    state.pending.pop(pending.message.message_id)
            if not state.pending:
                state.unanswered_since=None
        return True

    async def _force_owner_draft(self, context, state, snapshot, policy, privacy, batch, analysis,
                                 *, kind='owner_commitment', notify=True, person_current=None, action='accept_request'):
        """Server-tagged safety drafts are independent from the style switch."""
        import sqlite3
        store=self.personalization
        legacy=store is None or snapshot is None
        if legacy:
            # Compatibility callers without model memory still need a durable
            # safety draft. Register only this already verified owner/peer pair.
            connect=lambda:sqlite3.connect(save_message.__globals__['DB_PATH'],timeout=2)
            memory=SafetyDialogStore(clock=self.clock)
            key=SafetyDialogKey(state.owner_id,*state.key)
            if snapshot is None:memory.ensure_dialog(key,'Собеседник')
            store=store or SafetyPersonalizationStore(connect=connect,clock=self.clock)
            policy=store.snapshot(key)
        else:
            policy=policy or self._personal_policy(snapshot)
            if not self._personal_current(policy):return None
        semantic=dict(task='proposal',action=action,suggested_style='business',
            business_topic=False,serious_topic=False,stop_requested=False,
            verification_required=False,verification='not_needed',requires_owner_decision=True)
        event='safety:'+kind+':'+','.join(str(p.message.message_id) for p in batch)
        lease=store.begin_draft(policy.key,event,expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision,
            body=OWNER_DECISION_REPLY if person_current is not None else analysis.suggested_reply,
            metadata=semantic,safety_kind=kind)
        if lease is not None and notify:
            if legacy:
                app=getattr(context,'application',None)
                if app is not None and app.bot_data.get('owner_draft_service') is not None:
                    from owner_drafts import notify_new_draft
                    await notify_new_draft(app,lease,guard=lambda:self._allowed(state) and store.policy_current(policy),
                        source_message_ids=tuple(p.message.message_id for p in batch))
                else:
                    await self._private_reply_status_notice(context,state,snapshot,'draft_owner')
            else:
                decision=store.evaluate(policy.key,semantic,
                    expected_revision=policy.revision,expected_global_revision=policy.global_revision)
                await self._show_personal_draft(context,state,snapshot,lease,batch,decision,privacy)
        return lease

    def _record_help_notice_failure(self, state, last):
        """Keep only a fixed private failure status, never a duplicate send."""
        try:
            guard=lambda:configured_owner()==state.owner_id
            identity=f'important:{state.key[0]}:{state.key[1]}:{last.message_id}'
            entry=safety_journal.begin_notice(state.owner_id,identity,guard=guard)
            if entry:
                safety_journal.ready(state.owner_id,entry,('Не удалось подтвердить доставку просьбы о помощи. Согласие собеседнику не дано.',),guard=guard)
                safety_journal.finish(state.owner_id,entry,'error',guard=guard)
        except Exception:
            print('Help failure journal unavailable; no acceptance or retry.')

    async def _reply_loop(self, context, state):
        attempts = 0
        while state.pending and not self.closing:
            self._discard_stale_grok(state)
            if not state.pending:
                return
            if not self._allowed(state):
                state.pending.clear()
                return
            if state.ingesting:
                state.wake.clear()
                await state.wake.wait()
                continue
            delay = self._reply_deadline(state) - self.monotonic()
            if delay > 0:
                state.wake.clear()
                try:
                    await asyncio.wait_for(state.wake.wait(), delay)
                except TimeoutError:
                    pass
                continue
            version = state.version
            preparation_snapshot = self._dialog_snapshot(state)
            if (self.memory is not None and (preparation_snapshot is None
                    or not self.memory.is_current(preparation_snapshot)
                    or not self._admitted_controls(state, preparation_snapshot))):
                self._invalidate(state)
                return
            failed_notes = sorted((p for p in state.pending.values() if p.speech_hint),key=lambda p:p.order)
            if failed_notes:
                # Prioritize a usable question if it arrived in the same burst.
                # Multiple failed recordings result in at most one fixed hint.
                if len(failed_notes) == len(state.pending) and self._claim_speech_failure_hint(state):
                    await self._fixed_peer_reply(context, state, version, preparation_snapshot, failed_notes,
                                                 failed_notes[-1].speech_hint)
                for pending in failed_notes:
                    if state.pending.get(pending.message.message_id) is pending:
                        state.pending.pop(pending.message.message_id)
                if not state.pending:
                    state.unanswered_since = None
                continue
            if preparation_snapshot is not None and self.academic_retrieval is not None:
                try:
                    evidence = self.academic_retrieval(preparation_snapshot, '')
                    if not isinstance(evidence,str) and not self._academic_current(evidence.current):
                        self._invalidate(state)
                        return
                except Exception:
                    self._invalidate(state)
                    return
            identity_batch=sorted(state.pending.values(),key=lambda pending:pending.order)
            from academic_knowledge import private_academic_request
            private_items = [p for p in identity_batch if private_academic_request(p.text)]
            if private_items:
                await self._fixed_peer_reply(context, state, version, preparation_snapshot, private_items,
                    'Чужие оценки, ведомости и личные контакты не передаю. '
                    'Могу подсказать критерии оценки или официальный контакт кафедры')
                for item in private_items:
                    if state.pending.get(item.message.message_id) is item:
                        state.pending.pop(item.message.message_id)
                if not state.pending:
                    state.unanswered_since = None
                continue
            if direct_identity_question('\n'.join(p.text for p in identity_batch)):
                await self._fixed_peer_reply(context,state,version,preparation_snapshot,identity_batch,IDENTITY_REPLY)
                for pending in identity_batch:state.pending.pop(pending.message.message_id,None)
                if not state.pending:state.unanswered_since=None
                continue
            if attempts >= self.policy.max_ai_attempts_per_burst:
                state.pending.clear()
                print("Conversation changed repeatedly; archive retained without another AI attempt.")
                return
            quoted_document = any(getattr(getattr(p.message,'reply_to_message',None),'document',None)
                                  and getattr(p.message,'text',None) for p in identity_batch)
            if not quoted_document and await self._study_and_payment_reply(
                    context,state,version,preparation_snapshot,identity_batch):
                continue
            if not quoted_document and await self._group_timetable_reply(
                    context,state,version,preparation_snapshot,identity_batch[-1]):
                continue
            if self.teacher_route is not None and not quoted_document:
                from teacher_runtime import handle_teacher_input
                if await handle_teacher_input(self,context,state,version,preparation_snapshot,identity_batch):
                    continue
            if not quoted_document and self.calendar_reply is not None:
                handled = await self._calendar_reply(context, state, version, preparation_snapshot)
                if handled:
                    attempts = 0
                    continue
            if not quoted_document and await self._public_file_reply(context, state, version, preparation_snapshot):
                continue
            async with self.ai_slots:
                # The semaphore or connection request can wait while more input
                # arrives. Recheck both the version and manual activity afterward.
                if not self._allowed(state, version) or state.ingesting:
                    continue
                if (self.memory is not None and not self.memory.is_current(preparation_snapshot)):
                    self._invalidate(state)
                    return
                if not await self._trusted_connection(context, state.key[0], require_reply=True):
                    state.pending.clear()
                    return
                if not self._allowed(state, version) or state.ingesting:
                    continue
                if (self.memory is not None and not self.memory.is_current(preparation_snapshot)):
                    self._invalidate(state)
                    return
                batch = sorted(state.pending.values(), key=lambda pending: pending.order)
                text = "\n\n".join(pending.text for pending in batch)
                if not batch or len(text) > self.policy.max_input_chars:
                    state.pending.clear()
                    return
                try:
                    # Hold the slot until the original bounded async request
                    # settles, even if this worker is cancelled during shutdown.
                    attempts += 1
                    from abuse_limits import RequestScope, bind_scope
                    # Capture only this admitted batch before child-task scheduling;
                    # later input cannot detach a video from its paid reply.
                    scope = RequestScope(state.owner_id, state.key[0], state.key[1],
                        'reply:' + ','.join(str(p.message.message_id) for p in batch),
                        tuple(dict.fromkeys(video_id for p in batch for video_id in p.video_ids)))
                    with bind_scope(scope):
                        analysis = await self._await_analysis(text, state, version, preparation_snapshot)
                except AnalysisNotStarted:
                    attempts -= 1
                    if (self.memory is not None and not self.memory.is_current(preparation_snapshot)):
                        self._invalidate(state)
                        return
                    continue
                except ContextBudgetUnavailable as error:
                    for pending in batch:
                        state.pending.pop(pending.message.message_id, None)
                    if not state.pending:
                        state.unanswered_since = None
                    await self._context_budget_notice(context, state, preparation_snapshot, error.reason)
                    print('Explicit dialogue context not admitted; no reply without context.')
                    continue
                except AnalysisStale:
                    # Cancellation/revocation is expected. Keep any later input
                    # that arrived during generation, but never retry this batch.
                    for pending in batch:
                        state.pending.pop(pending.message.message_id, None)
                    if not state.pending:
                        state.unanswered_since = None
                    continue
                except Exception as error:
                    print("Business analysis failed; archive retained and no automatic retry.")
                    reason=AnalysisFailure(getattr(error,'reason',None)).reason
                    hint = {
                        'text_duplicate': DUPLICATE_REPLY,
                        'quoted_document_unavailable': 'Не получается прочитать этот файл. Его можно прислать ещё раз?',
                    }.get(reason)
                    if hint:
                        # The fixed sender verifies that these exact entries still belong
                        # to this attempt, then consumes them before contacting Telegram.
                        await self._fixed_peer_reply(context,state,version,preparation_snapshot,batch,hint)
                    else:
                        print('Business analysis failure code: '+reason)
                        if self._allowed(state,version):
                            await self._private_reply_status_notice(context,state,preparation_snapshot,reason)
                        speech_failed = reason in {'abuse_limit', 'model_timeout', 'model_unavailable'} and any(
                            getattr(p.message, 'voice', None) or getattr(p.message, 'video_note', None)
                            for p in batch)
                        if speech_failed and self._allowed(state, version) and self._claim_speech_failure_hint(state):
                            await self._fixed_peer_reply(context,state,version,preparation_snapshot,batch,SPEECH_FAILURE_HINT)
                    for pending in batch:
                        if state.pending.get(pending.message.message_id) is pending:
                            state.pending.pop(pending.message.message_id)
                    if not state.pending:
                        state.unanswered_since = None
                    continue
            if not self._allowed(state, version):
                continue
            delivery_snapshot = None
            delivery_privacy = None
            delivery_personal = None
            delivery_academic = None
            delivery_person_memory = None
            event_context_known = False
            schedule_reference = None
            personal_decision = None
            delivery_epoch = state.memory_epoch
            if isinstance(analysis, PreparedDialogAnalysis):
                delivery_privacy = analysis.privacy_lease
                delivery_academic = analysis.academic_current
                delivery_person_memory = analysis.person_current
                schedule_reference = analysis.schedule_reference
                event_context_known = analysis.event_context_known
                delivery_personal = analysis.personal_policy
                personal_decision = analysis.personal_decision
                snapshot, analysis = analysis.snapshot, analysis.value
                if (not self._academic_current(delivery_academic)
                        or not self._academic_current(delivery_person_memory)
                        or not self.memory.is_current(snapshot)
                        or not self._privacy_current(delivery_privacy, snapshot)
                        or not self._personal_current(delivery_personal)):
                    self._invalidate(state)
                    return
                # A private fact must not be reintroduced after revocation from
                # an old unlabelled summary. Source history is kept separately.
                commit_summary = delivery_privacy is None or not delivery_privacy.managed
                if commit_summary and not self.memory.commit_summary(snapshot, source_digest(snapshot)):
                    self._invalidate(state)
                    return
                delivery_snapshot = self._dialog_snapshot(state)
                if not self._same_delivery_controls(snapshot, delivery_snapshot):
                    self._invalidate(state)
                    return
            last = batch[-1].message
            # One analysis covers a burst. Put its aggregate summary on the last
            # archive record; earlier records retain their original short text.
            update_message_analysis(last.chat.id, last.message_id, analysis)
            for pending in batch:
                state.pending.pop(pending.message.message_id, None)
            if not state.pending:
                state.unanswered_since = None
            attempts = 0
            semantic=getattr(analysis,'semantic_decision',None)
            action=(semantic.get('action') if isinstance(semantic,dict) else getattr(semantic,'action',None))
            task=(semantic.get('task') if isinstance(semantic,dict) else getattr(semantic,'task',None))
            physical_help = physical_help_requested(text) and (
                help_requested(text,action,task=task) or action == 'accept_request')
            help_request = ((help_requested(text,action,task=task) or physical_help or event_context_known)
                and (delivery_personal is None or delivery_personal.authority.get('ordinary_reply') is True))
            # The generic policy marks unapproved task execution as an owner
            # decision. Accepting receipt is allowed, but an explicit semantic
            # commitment/legacy owner flag must still win over that exception.
            help_acceptance = help_request and not (help_requires_decision(text) or event_context_known)
            handoff = (personal_decision is not None and personal_decision.requires_owner_decision
                and personal_decision.policy.authority.get('ordinary_reply') is True)
            notified_help = False
            if help_request:
                # Accept receipt of the task, not a deadline/result or attendance.
                # Ignore a model's leaked solution/commitment. Mandatory owner
                # notification is independent of the model's importance score.
                notice = copy(analysis)
                notice.importance = max(8, analysis.importance)
                notice.action_required = True
                notice.action = ('Просьба помочь; срок и результат не обещаны' if help_acceptance else
                                 'Нужно решение владельца по условиям просьбы; обязательства не приняты')
                if not help_acceptance:
                    await self._force_owner_draft(context,state,delivery_snapshot,delivery_personal,
                        delivery_privacy,batch,analysis,kind='help_conditions',notify=False,
                        person_current=delivery_person_memory)
                delivered=False
                try:
                    if (self._delivery_current(state, delivery_snapshot, delivery_epoch)
                            and self._academic_current(delivery_person_memory)
                            and self._personal_current(delivery_personal)
                            and self._privacy_current(delivery_privacy, delivery_snapshot)):
                        delivered=await self.notify(last, notice, context, expected_owner=state.owner_id,
                            owner_guard=lambda: self._delivery_current(state, delivery_snapshot, delivery_epoch)
                                and self._academic_current(delivery_person_memory)
                                and self._personal_current(delivery_personal)
                                and self._privacy_current(delivery_privacy, delivery_snapshot)) == 'delivered'
                except Exception:
                    print('Help notification outcome unconfirmed; no automatic retry.')
                notified_help = True
                if not delivered:self._record_help_notice_failure(state,last)
                if help_acceptance:
                    analysis = copy(analysis)
                    analysis.requires_owner_decision = False
                    help_reply = class_help_reply if class_help_intake(text) else remote_help_reply
                    analysis.suggested_reply = help_reply(analysis.suggested_reply) if delivered else HELP_UNCONFIRMED_REPLY
                else:
                    analysis=copy(analysis)
                    analysis.requires_owner_decision=True
                    if physical_help:
                        # The owner draft above retains the unresolved decision.
                        # This bounded peer reply only gathers circumstances and
                        # discloses the assistant, even with stealth enabled.
                        analysis.suggested_reply=physical_help_reply(analysis.suggested_reply)
                        analysis.requires_owner_decision=False
            verified_answer = (schedule_reference is not None and not schedule_reference.asks_participation
                               and analysis.suggested_reply == schedule_reference.answer)
            forced_commitment = (not help_request and not verified_answer and (
                                 (schedule_reference is not None and schedule_reference.asks_participation)
                                 or requires_owner_commitment(analysis.suggested_reply)
                                 or meeting_acceptance(text,analysis.suggested_reply))
                                 and not contains_identity_denial(analysis.suggested_reply))
            if forced_commitment:
                await self._force_owner_draft(context,state,delivery_snapshot,delivery_personal,
                    delivery_privacy,batch,analysis,person_current=delivery_person_memory)
                analysis=copy(analysis);analysis.requires_owner_decision=True
                notified_help=True
            if not help_request and not forced_commitment and personal_decision is not None and personal_decision.draft_only:
                if not help_acceptance and isinstance(analysis.suggested_reply, str) and analysis.suggested_reply.strip():
                    # A future owner approval cannot reconstruct this ephemeral
                    # archive lease. Persist a neutral acknowledgement only,
                    # until draft storage supports source-proof revalidation.
                    draft_body = OWNER_DECISION_REPLY if delivery_person_memory is not None else analysis.suggested_reply
                    lease = self._personal_draft(state, batch, personal_decision, draft_body)
                    await self._show_personal_draft(context,state,delivery_snapshot,lease,batch,
                        personal_decision,delivery_privacy)
                if not help_acceptance and not handoff:
                    continue
                if handoff and not help_acceptance:
                    analysis = copy(analysis)
                    analysis.requires_owner_decision = True
            reply = safe_reply(analysis, harsh=(delivery_snapshot is not None
                                               and delivery_snapshot.style in ACTIVE_GROK_STYLES),
                               stealth=self._signature_hidden(delivery_privacy, delivery_personal),
                               owner_style=delivery_personal is not None and delivery_personal.enabled,
                               schedule_reference=schedule_reference, incoming=text, event_context_known=event_context_known)
            if (reply and (delivery_personal is None or delivery_personal.authority.get('ordinary_reply') is True)
                    and self._academic_current(delivery_academic)
                    and self._academic_current(delivery_person_memory) and self._allowed(state, version)
                    and (delivery_snapshot is None or self.memory.is_current(delivery_snapshot))
                    and self._personal_current(delivery_personal)
                    and self._privacy_current(delivery_privacy, delivery_snapshot)):
                # Once send_message has begun, Telegram delivery cannot be recalled.
                # A failed/uncertain send is not retried from this durable claim.
                try:
                    voice_result=None
                    voice_eligible=(self.business_speech is not None and delivery_snapshot is not None
                        and delivery_personal is not None and delivery_personal.enabled
                        and action=='ordinary_reply' and not help_request and not forced_commitment and not handoff
                        and not analysis.requires_owner_decision and delivery_snapshot.style not in ACTIVE_GROK_STYLES
                        and (personal_decision is None or not personal_decision.draft_only))
                    connection_epoch=self.connection_epoch(state.key[0])
                    history_epoch=state.history_epoch
                    def speech_current():
                        return (self._allowed(state,version) and not state.ingesting
                            and self.connection_epoch(state.key[0])==connection_epoch
                            and self._delivery_current(state,delivery_snapshot,delivery_epoch)
                            and self.memory.is_current(delivery_snapshot)
                            and self._personal_current(delivery_personal)
                            and self._privacy_current(delivery_privacy,delivery_snapshot)
                            and self._academic_current(delivery_academic)
                            and self._academic_current(delivery_person_memory))
                    if voice_eligible:
                        import hashlib
                        token=hashlib.sha256(repr((delivery_snapshot,delivery_personal,delivery_privacy,
                            delivery_epoch,version,connection_epoch)).encode()).hexdigest()
                        voice_result=await self.business_speech.deliver(key=self._dialog_key(state),
                            message_ids=tuple(item.message.message_id for item in batch),text=reply,
                            policy_token=token,current=speech_current,
                            authorize=lambda:self._trusted_connection(context,state.key[0],require_reply=True),bot=context.bot)
                    if voice_result is not None and voice_result.handled:
                        sent=voice_result.sent
                    else:
                        sent = await context.bot.send_message(chat_id=last.chat.id,
                                                             business_connection_id=state.key[0], text=reply)
                    if self._remember_delivered(state, delivery_snapshot, delivery_privacy,
                            delivery_personal, history_epoch, sent, reply, last.message_id,
                            delivery_academic, delivery_person_memory):
                        refreshed = self._dialog_snapshot(state)
                        if not self._same_delivery_controls(delivery_snapshot, refreshed):
                            self._invalidate(state)
                            return
                        delivery_snapshot = refreshed
                except Exception:
                    print("Business reply outcome unconfirmed; no automatic retry.")
            # Important notifications survive an absent/invalid suggested reply.
            # Suppressed stale analyses above are never used for a notification.
            if (not notified_help and analysis.importance > 6 and self._delivery_current(state, delivery_snapshot, delivery_epoch)
                    and self._academic_current(delivery_person_memory)
                    and self._privacy_current(delivery_privacy, delivery_snapshot)):
                try:
                    await self.notify(last, analysis, context, expected_owner=state.owner_id,
                                      owner_guard=lambda: self._delivery_current(state, delivery_snapshot, delivery_epoch)
                                      and self._academic_current(delivery_person_memory)
                                      and self._privacy_current(delivery_privacy, delivery_snapshot))
                except Exception:
                    # A failed owner notification must not discard newer input
                    # accepted while this independent Telegram request awaited.
                    print("Important notification outcome unconfirmed; no automatic retry.")

    async def _show_personal_draft(self, context, state, snapshot, lease, batch, decision, privacy):
        from owner_drafts import notify_new_draft
        epoch = state.memory_epoch
        def guard():
            return (self._delivery_current(state,snapshot,epoch)
                and self._personal_current(decision.policy)
                and self._privacy_current(privacy,snapshot))
        if not guard():
            return
        app = getattr(context,'application',None)
        if app is not None and app.bot_data.get('owner_draft_service') is not None:
            try:
                await notify_new_draft(app,lease,guard=guard,
                    source_message_ids=tuple(item.message.message_id for item in batch))
            except Exception:
                print('Draft card delivery unconfirmed; stored draft remains available.')
            return  # An uncertain partial card must not create another notification.
        await self._private_reply_status_notice(context,state,snapshot,
            'draft_document' if decision.verification_required else 'draft_owner')

    async def close(self):
        self.closing = True
        for state in self.conversations.values():
            self._invalidate(state)
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.media_tasks.clear()
        self.tasks.clear()
        if self.analysis_used and self.close_analyze is not None:
            try:
                await self.close_analyze()
            except Exception:
                print("Business AI client cleanup failed.")
        if self.voice_client_used and self.close_transcribe is not None:
            try:
                await self.close_transcribe()
            except Exception:
                print("Voice client cleanup failed.")
        # All tracked intake/media/voice/reply work, including shielded analysis,
        # has drained. Durable pause/claims and archives remain in SQLite/disk.
        self.conversations.clear()
