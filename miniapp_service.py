"""Owner Mini App services over the same stores as the Telegram chat UI."""
from usage_meter import measured_async, measured_sync
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import heapq
import os
from pathlib import Path
import secrets
import sqlite3
import time
from zoneinfo import ZoneInfo

import storage
from dialog_memory import DialogStore, MODES, GROK_STYLES
from google_client import GoogleError
from google_service import GoogleServiceError
from google_state import GoogleStateError
from miniapp_auth import MiniAppCommand, MiniAppError, VerifiedMiniAppIdentity, claim_command
from miniapp_state import WebState
from owner_workspace import OwnerWorkspaceMixin
from personalization_service import PersonalizationServiceMixin
from file_service import FileServiceMixin
from file_catalog import FileCatalogError
from cloud_file_service import CloudFileServiceMixin, google_file_error
from google_files import GoogleFileError
from public_file_service import PublicFileServiceMixin
from public_file_source import PublicFileError
from academic_service import AcademicServiceMixin
from owner_export_service import OwnerExportServiceMixin


CALENDAR_SCREEN_SECONDS = 35
# One owner's 5000-person book needs contact + dialogue + privacy tokens, plus
# category/fact controls. Tokens expire with sessions; the bounded pool is shared
# by all sessions so many open clients cannot grow server memory without limit.
MAX_OPAQUE_IDS = 20000


def calendar_window(view, now=None):
    if view not in {'today', 'week'}:
        raise MiniAppError('invalid_request')
    current = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo('Europe/Moscow'))
    start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=1 if view == 'today' else 7)


def event_day_projection(item, start, end):
    """Clip the visible part of an overnight event without changing its source.

    Google timeMin matches event *end*, so events starting yesterday are valid
    overlaps. Keep them, but display only today's interval and explicitly mark
    continuation. Date-only events use Moscow local midnight, not browser UTC.
    """
    try:
        def instant(value):
            parsed = datetime.fromisoformat(value)
            return parsed.replace(tzinfo=ZoneInfo('Europe/Moscow')) if parsed.tzinfo is None else parsed
        first, last = instant(item['start']), instant(item['end'])
        if last <= first or last <= start or first >= end:
            return None
        return {**item, 'display_start': max(first, start).isoformat(),
            'display_end': min(last, end).isoformat(),
            'continued_from_previous_day': first < start, 'continues_next_day': last > end}
    except (KeyError, TypeError, ValueError):
        # Do not silently present a malformed or undated event as today's.
        return None


def revision(value):
    # Stable, JSON-safe content revision; used for resources without a DB counter.
    from miniapp_state import fingerprint
    return int(fingerprint(value)[:12], 16)


class MiniAppService(OwnerExportServiceMixin, AcademicServiceMixin, OwnerWorkspaceMixin, PersonalizationServiceMixin, FileServiceMixin, CloudFileServiceMixin, PublicFileServiceMixin):
    def __init__(self, application, *, current_owner, google_service, context_store,
                 owner_policy, summary_callback=None, voice_transcribe=None, speech_output=None):
        self.application, self.owner = application, current_owner
        self.google_service, self.context_store = google_service, context_store
        self.owner_policy, self.summary_callback = owner_policy, summary_callback
        self.dialogs = DialogStore()
        self.state = WebState(storage.DB_PATH, current_owner)
        from owner_assistant_chat import AssistantChatStore
        self.assistant_chat = AssistantChatStore(storage.DB_PATH, current_owner)
        self.assistant_chat.initialize()
        self.ids, self.views, self.drafts = {}, {}, {}
        self._id_reverse, self._id_expiry, self._indexed_ids = {}, [], self.ids
        self.lock = asyncio.Lock()
        from miniapp_voice import MiniAppVoice
        self.voice = MiniAppVoice(owner=self.owner, guard=self.guard, transcribe=voice_transcribe)
        self.speech = speech_output

    async def speak_answer(self, identity, answer_id):
        self.guard(identity)
        if self.speech is None or not self.speech.available or not self.owner_policy().enabled:
            raise MiniAppError('speech_disabled', 503)
        text = self.assistant_chat.speech_answer(identity, answer_id)

        def current():
            self.guard(identity)
            return (self.owner_policy().enabled
                    and self.assistant_chat.speech_answer(identity, answer_id) == text)

        from speech_output import SpeechError
        try:
            audio = await self.speech.speak(owner_id=identity.user_id, answer_id=answer_id,
                                           text=text, current=current)
        except SpeechError as error:
            raise MiniAppError(error.code, error.status) from None
        if not current():
            raise MiniAppError('stale', 409)
        return audio

    def guard(self, identity):
        if (not isinstance(identity, VerifiedMiniAppIdentity)
                or self.application.bot_data.get('owner_stopping') or not identity.valid(self.owner())):
            raise MiniAppError('unauthorized', 401)
        return True

    def google(self, identity):
        self.guard(identity)
        service = self.google_service()
        if service is None:
            raise MiniAppError('not_ready', 503)
        service._owner_guard(identity)
        return service

    def academic_store(self, identity):
        self.guard(identity)
        from academic_integration import configured_store
        return configured_store(identity.user_id, lambda: bool(self.guard(identity)))

    def academic_categories(self, identity):
        self.guard(identity)
        from contact_directory import ContactDirectory
        return ContactDirectory().list_contacts(identity.user_id,limit=1)['categories']

    def academic_invalidate(self, keys):
        from academic_integration import invalidate_pending, configured_store
        for key in keys:
            store = configured_store(key.owner_id, lambda: self.owner() == key.owner_id)
            if store is not None:
                invalidate_pending(store, self.dialogs, key)

    def opaque(self, identity, kind, value):
        now = time.time()
        def index_value(item):
            try:hash(item);return item
            except TypeError:
                if isinstance(item,dict):return tuple(sorted((k,index_value(v)) for k,v in item.items()))
                if isinstance(item,(list,tuple)):return tuple(index_value(v) for v in item)
                raise MiniAppError('invalid_request') from None
        def rebuild():
            self._id_reverse.clear();self._id_expiry.clear()
            for token,(expiry,session,stored_kind,stored) in tuple(self.ids.items()):
                if expiry<=now:del self.ids[token];continue
                self._id_reverse[(session,stored_kind,index_value(stored))]=token
                heapq.heappush(self._id_expiry,(expiry,token))
            self._indexed_ids=self.ids
        if self._indexed_ids is not self.ids:rebuild()
        while self._id_expiry and self._id_expiry[0][0]<=now:
            _,token=heapq.heappop(self._id_expiry)
            item=self.ids.pop(token,None)
            if item is not None:self._id_reverse.pop((item[1],item[2],index_value(item[3])),None)
        binding=(identity.session_id,kind,index_value(value))
        key=self._id_reverse.get(binding)
        if key in self.ids and self.ids[key][0]>now:return key
        if len(self.ids)>=MAX_OPAQUE_IDS:rebuild()
        if len(self.ids) >= MAX_OPAQUE_IDS:
            raise MiniAppError('rate_limited', 429)
        key = secrets.token_urlsafe(18)
        self.ids[key] = (identity.expires_at, identity.session_id, kind, value)
        self._id_reverse[binding]=key
        heapq.heappush(self._id_expiry,(identity.expires_at,key))
        return key

    def resolve(self, identity, kind, key):
        self.guard(identity)
        item = self.ids.get(key) if isinstance(key, str) else None
        if not item or item[0] <= time.time() or item[1:3] != (identity.session_id, kind):
            raise MiniAppError('stale', 409)
        return item[3]

    def dialog(self, identity, snapshot, *, detail=False):
        data = {'id': self.opaque(identity, 'dialog', snapshot.key),
                'privacy_id': self.opaque(identity,'privacy_recipient',snapshot.key),
            'name': snapshot.confirmed_name or snapshot.label or 'Диалог', 'username': snapshot.username,
            'model': snapshot.mode, 'excluded': snapshot.excluded,
            'global_model': snapshot.global_mode,
            'effective_model': snapshot.global_mode if snapshot.mode == 'auto' else snapshot.mode,
            'paused_until': storage.owner_activity_until(snapshot.key.connection_id, snapshot.key.chat_id),
            'grok_style': snapshot.style, 'grok_expires_at': snapshot.grok_expires_at or None,
            'context': snapshot.dialog_context, 'memory': snapshot.summary,
            'message_count': len(snapshot.retained or snapshot.recent),
            'revision': snapshot.revision, 'control_revision':snapshot.control_revision}
        if detail:
            # The store already bounds complete recent messages to 12,000 chars.
            # MemoryEntry has no creation timestamp; do not invent chronology.
            data['memory_recent'] = [{'role': entry.role, 'text': entry.text, 'voice': entry.voice}
                                     for entry in snapshot.recent[-5:]]
            data['memory_status'] = 'ready' if snapshot.summary or snapshot.recent else 'empty'
        return data

    def event(self, identity, item, generation, *, detail=False):
        data = {'id': self.opaque(identity, 'event', (generation, item['id'])),
            'title': item.get('summary') or '(Без названия)',
            'start': item.get('start', {}).get('dateTime', item.get('start', {}).get('date', '')),
            'end': item.get('end', {}).get('dateTime', item.get('end', {}).get('date', '')),
            'all_day': 'date' in item.get('start', {}), 'location': item.get('location', '')}
        if detail:
            # GoogleClient projects bounded text fields, rendered inert by the
            # frontend. No provider objects, attendees or external URL fields.
            data['description'] = item.get('description', '')
        return data

    def journal(self, identity, query):
        import owner_journal
        scope = query.get('scope', 'notifications')
        if scope not in {'summaries', 'notifications'}:
            raise MiniAppError('invalid_request')
        entry_id = None
        if query.get('id'):
            stored_scope, entry_id = self.resolve(identity, 'journal', query['id'])
            if stored_scope != scope:
                raise MiniAppError('stale', 409)
        try:
            items = owner_journal.read(identity.user_id, guard=lambda: self.guard(identity),
                summaries=scope == 'summaries', entry_id=entry_id)
        except owner_journal.JournalDenied:
            raise MiniAppError('unauthorized', 401) from None
        except (sqlite3.Error, OSError):
            raise MiniAppError('unavailable', 503) from None
        self.guard(identity)
        result = []
        for item in items:
            key = self.opaque(identity, 'journal', (scope, item['entry_id']))
            result.append({'id': key, **{field: item[field] for field in (
                'kind', 'created_at', 'updated_at', 'status', 'truncated',
                'text' if entry_id else 'preview')}})
        if entry_id:
            if not result:
                raise MiniAppError('stale', 409)
            return {'item': result[0]}, 0
        return {'items': result, 'limit': owner_journal.MAX_ITEMS,
                'retention_days': owner_journal.RETENTION // 86400}, 0

    def local_status(self, identity):
        """Bounded local metadata only; no credential read or provider health call."""
        self.guard(identity)
        status = {'database': 'unavailable', 'pending_messages': None,
            'media_files': None, 'media_limited': False,
            'owner_ask': 'enabled' if self.owner_policy().enabled else 'disabled',
            'voice': {'0': 'disabled', '1': 'enabled'}.get(os.getenv('SECRETARY_VOICE_ENABLED', '0'), 'invalid'),
            'change_notifications': 'configured',
            'checked_at': datetime.now(timezone.utc).isoformat()}
        try:
            database = Path(storage.DB_PATH).resolve()
            if not database.is_file():
                status['database'] = 'missing'
            else:
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0.25)) as db:
                    deadline = time.monotonic() + 0.25
                    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                    db.execute('BEGIN')
                    owner = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
                    if owner is None or owner[0] != str(identity.user_id):
                        raise MiniAppError('unauthorized', 401)
                    pending = db.execute('SELECT COUNT(*) FROM messages WHERE summarized=0').fetchone()[0]
                status.update(database='ready', pending_messages=pending)
        except MiniAppError:
            raise
        except (OSError, ValueError, sqlite3.Error):
            pass
        # Flat metadata scan, no file contents or followed child links. Count is
        # a lower bound when the directory or time budget is exceeded.
        import media_archive
        try:
            count, deadline = 0, time.monotonic() + 0.25
            with os.scandir(media_archive.MEDIA_DIR) as entries:
                for index, entry in enumerate(entries):
                    if index >= 1000 or time.monotonic() >= deadline:
                        status['media_limited'] = True
                        break
                    if entry.is_file(follow_symlinks=False):
                        count += 1
            status['media_files'] = count
        except FileNotFoundError:
            status['media_files'] = 0
        except OSError:
            pass
        self.guard(identity)
        return status

    def mail(self, identity, header, generation):
        return {'id': self.opaque(identity, 'mail', (generation, header.message_id)),
            'source': header.source, 'sender': header.sender, 'subject': header.subject,
            'received_at': header.date, 'snippet': ''}

    def proposal(self, identity, proposal, account):
        return {'id': self.opaque(identity, 'proposal', (account.generation, proposal.proposal_id)),
            'title': proposal.title, 'start': proposal.start, 'end': proposal.end,
            'location': proposal.location or '', 'revision': proposal.revision,
            'status': proposal.status, 'availability': 'unknown', 'timezone': proposal.time_zone,
            'duration_proposed': proposal.duration_proposed}

    def sources(self, service):
        # Google access alone does not prove that an external forwarding rule works.
        return [{'id': name, 'name': label,
                 'status': ('ready' if name == 'gmail' else
                            'configured' if name in service._labels.values() else 'pending') if service else 'pending',
                 **({'address': service.account.email} if service and name == 'gmail' else {})}
                for name, label in [('gmail', 'Gmail'), ('yandex', 'Яндекс'), ('university', 'Университет')]]

    @staticmethod
    def list_revision(view):
        # Activity can change without incrementing the hide/undo revision. Bind
        # a confirmation to the exact shown watermark, not a newer screen's list.
        return revision((view.revision, view.through, view.hidden_through, view.can_undo))

    def settings_data(self, identity, options):
        from secretary_control import enabled
        from personalization import PersonalizationStore, stealth_only
        from provider_clients import available_reply_models, PREMIUM_DEFAULT_EFFORT, stored_reply_effort
        response_timing = PersonalizationStore().global_reply_timing(identity.user_id)
        models = available_reply_models()
        return {'model': options.mode, 'owner_model': storage.get_setting('miniapp_personal_model') or 'auto',
            'reply_models': models,
            'reply_effort': stored_reply_effort() if models and all(m in PREMIUM_DEFAULT_EFFORT for m in models.values()) else None,
            'enabled': enabled(), 'pause_revision':revision(('pause',enabled())), 'stealth_only': stealth_only(),
            'notifications_enabled': storage.get_setting('notification_chat_id') == str(identity.user_id),
            'summary_schedule': ['06:00', '15:00', '21:00'], 'reply_delay_seconds': response_timing.burst_seconds,
            'owner_pause_seconds': ((response_timing.stealth_owner_pause_seconds if stealth_only() or response_timing.global_stealth else
                                     response_timing.normal_owner_pause_seconds) if response_timing.configured else options.owner_pause_seconds),
            'normal_owner_pause_seconds': response_timing.normal_owner_pause_seconds,
            'stealth_owner_pause_seconds': response_timing.stealth_owner_pause_seconds,
            'connections': self.sources(self.google_service()),
            'wait_for_owner': response_timing.configured, 'global_stealth': response_timing.global_stealth,
            'auto_reply_enabled': response_timing.auto_enabled,
            'normal_wait_seconds': response_timing.normal_wait_seconds,
            'stealth_wait_seconds': response_timing.stealth_wait_seconds}

    def set_private_setting(self, identity, key, value, request_id, *, expected=None):
        if key not in {'miniapp_personal_model', 'notification_chat_id', 'reply_reasoning_effort'}:
            raise MiniAppError('invalid_request')
        self.guard(identity)
        with closing(sqlite3.connect(storage.DB_PATH, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()
            if row is None or row[0] != str(identity.user_id) or not identity.valid(identity.user_id):
                raise MiniAppError('unauthorized', 401)
            if not claim_command(db, MiniAppCommand(identity, request_id)):
                raise MiniAppError('stale', 409)
            if expected is not None:
                previous = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
                current = 'auto' if previous is None else previous[0]
                if current != expected:
                    raise MiniAppError('stale', 409)
            db.execute('INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)', (key, value))
            self.guard(identity)

    async def screen(self, identity, name, query=None):
        try:
            return await self._screen(identity, name, query)
        except FileCatalogError as exc:
            raise self.file_error(exc) from None
        except GoogleFileError as exc:
            raise google_file_error(exc) from None
        except PublicFileError:
            raise MiniAppError('public_file_unavailable', 422) from None
        except (GoogleServiceError, GoogleStateError) as exc:
            raise self.google_error(exc) from None

    @staticmethod
    def file_error(exc):
        code = str(exc)
        if code in {'file_catalog_stale', 'file_catalog_conflict'}:
            return MiniAppError('stale', 409)
        if code == 'file_catalog_owner_denied':
            return MiniAppError('unauthorized', 401)
        if code == 'file_catalog_invalid':
            return MiniAppError('invalid_request')
        return MiniAppError('unavailable', 503)

    @staticmethod
    def google_error(exc):
        codes = {'stale': ('stale', 409), 'google_account_stale': ('stale', 409),
            'owner_denied': ('unauthorized', 401), 'google_owner_denied': ('unauthorized', 401),
            'busy': ('busy', 409), 'source_not_configured': ('source_not_configured', 503),
            'mail_missing': ('mail_missing', 404), 'summary_sensitive': ('summary_sensitive', 422),
            'summary_limit': ('summary_limit', 429), 'summary_unknown': ('summary_unknown', 409),
            'summary_unavailable': ('summary_unavailable', 503),
            'claude_budget': ('claude_budget', 429), 'claude_accounting': ('claude_accounting', 503)}
        return MiniAppError(*codes.get(str(exc), ('unavailable', 503)))

    async def _screen(self, identity, name, query=None):
        self.guard(identity)
        query = query or {}
        if name == 'assistant_chat':
            data = self.assistant_chat.snapshot(identity, available=self.owner_policy().enabled)
            return data, data['revision']
        if name == 'exports':
            return self.export_data(identity)
        if name == 'academic':
            return self.academic_data(identity, query)
        if name == 'recipients':
            return self.recipient_data(identity,query)
        if name == 'files':
            return await self.files_screen(identity, query)
        if name in {'personalization', 'drafts', 'timing'}:
            return await self.personal_screen(identity, name, query)
        if name in {'storage', 'privacy', 'archive', 'contacts'}:
            return await self.workspace_screen(identity, name, query)
        if name == 'journal':
            return self.journal(identity, query)
        if name == 'status':
            status = self.local_status(identity)
            if status['database'] != 'ready':
                return {'status': status}, 0
            data = self.settings_data(identity, self.dialogs.get_options(identity.user_id))
            self.guard(identity)
            return {**data, 'status': status}, revision(data)
        options = self.dialogs.get_options(identity.user_id)
        from secretary_control import enabled
        if name == 'bootstrap':
            service = self.google_service()
            policy = self.owner_policy()
            from xai_runtime import grok_ready
            grok = grok_ready()
            data = {'owner': {'name': 'Виктор'}, 'bot_username': self.application.bot.username,
                'pause_revision':revision(('pause',enabled())),
                'status': {'enabled': enabled(), 'google_ready': service is not None,
                    'grok_ready': grok, 'model': options.mode,
                    'updated_at': datetime.now(timezone.utc).isoformat()},
                'capabilities': {'ask': policy.enabled, 'summaries': self.summary_callback is not None,
                    'speech_output': self.speech is not None and self.speech.available and policy.enabled,
                    'voice_input': self.voice.available, 'storage': True, 'privacy': True, 'archive': True, 'files': True,
                    'notifications': True, 'mail_summary': service is not None,
                    'calendar_create': service is not None, 'export': True, 'grok': grok},
                'connections': self.sources(service)}
            # The overview pause control uses the same revision as settings.
            return data, revision(self.settings_data(identity, options))
        if name == 'dialogs':
            if query.get('id'):
                key = self.resolve(identity, 'dialog', query['id'])
                snap = self.dialogs.export_snapshot(key)
                if snap is None:
                    raise MiniAppError('stale', 409)
                return {'dialog': self.dialog(identity, snap, detail=True)}, snap.revision
            try:
                offset = int(query.get('offset', '0'))
            except (ValueError, TypeError):
                raise MiniAppError('invalid_request') from None
            if query.get('view') not in (None, 'all', 'active'):
                raise MiniAppError('invalid_request')
            if 'search' in query:
                search = query['search']
                if not isinstance(search, str) or len(search) > 100 or not 0 <= offset <= 10000:
                    raise MiniAppError('invalid_request')
                view, items, total = self.dialogs.search_dialogs(identity.user_id, search,
                    limit=20, offset=offset, active=query.get('view') == 'active')
                self.views[identity.session_id] = view
                return {'items': [self.dialog(identity, item) for item in items],
                    'offset': offset, 'has_more': total > offset + len(items),
                    'total': total, 'search': search, 'can_restore': view.can_undo,
                    'can_clear': not bool(search.strip()), 'active_only': query.get('view') == 'active'}, self.list_revision(view)
            if query.get('view') == 'active':
                if query.get('query'):
                    raise MiniAppError('invalid_request')
                items = self.dialogs.active_grok_page(identity.user_id, limit=20, offset=offset)
                more = (len(items) == 20 and offset <= 9980 and
                        bool(self.dialogs.active_grok_page(identity.user_id, limit=1, offset=offset + 20)))
                return {'items': [self.dialog(identity, item) for item in items], 'offset': offset,
                    'has_more': more, 'can_restore': False, 'can_clear': False, 'active_only': True}, 0
            view, items = self.dialogs.dialog_list_page(identity.user_id, limit=20, offset=offset)
            if query.get('query'):
                items = self.dialogs.find_dialogs_by_username(identity.user_id, query['query'])
            self.views[identity.session_id] = view
            return {'items': [self.dialog(identity, item) for item in items], 'offset': offset,
                'has_more': not query.get('query') and view.visible_count > offset + len(items),
                'total': len(items) if query.get('query') else view.visible_count,
                'can_restore': view.can_undo}, self.list_revision(view)
        if name == 'settings':
            data = self.settings_data(identity, options)
            from usage_meter import usage_summary, call_summary
            usage = usage_summary()
            usage['breakdown'] = call_summary()
            self.guard(identity)
            # Billing counters are read-only: new calls must not invalidate a
            # pending settings edit by changing its control revision.
            return {**data, 'usage': usage}, revision(data)
        if name == 'context':
            scope = query.get('scope', 'personal')
            if scope not in {'personal', 'business'}:
                raise MiniAppError('invalid_request')
            text = self.context_store().get(identity) or '' if scope == 'personal' else options.general_context
            return {'scope': scope, 'text': text, 'max_length': 3000 if scope == 'personal' else 800}, revision(text)
        if name == 'mail':
            service = self.google(identity)
            if query.get('id'):
                generation, message_id = self.resolve(identity, 'mail', query['id'])
                if generation != service.account.generation:
                    raise MiniAppError('stale', 409)
                detail = await service.mail_detail(identity, message_id, guard=lambda: self.guard(identity))
                return {'mail': {**self.mail(identity, detail.header, generation),
                    'body': detail.text, 'snippet': detail.preview, 'truncated': detail.truncated}}, 0
            source = query.get('source', 'all')
            if source not in {'all', 'gmail', 'yandex', 'university'}:
                raise MiniAppError('invalid_request')
            selected_source = None if source == 'all' else source
            status = 'ready'
            note = 'Показываем последние письма, уже поступившие в Gmail. Сводка ИИ — только по кнопке.'
            try:
                headers = await service.refresh_recent_mail(identity, source=selected_source,
                    limit=20, guard=lambda: self.guard(identity))
            except GoogleServiceError as exc:
                if str(exc) in {'stale', 'owner_denied'}:
                    raise
                service._owner_guard(identity)
                headers = service.cached_recent_mail(identity, source=selected_source, limit=20)
                status = 'error'
                note = ('В Gmail пока нет нужной метки пересылки. Проверьте правило пересылки и папку источника.'
                    if str(exc) == 'source_not_configured' else
                    'Свежую проверку завершить не удалось. Показаны сохранённые заголовки; обновите раздел чуть позже.')
            return {'items': [self.mail(identity, item, service.account.generation) for item in headers],
                'sources': self.sources(service), 'status': status,
                'checked_at': datetime.now(timezone.utc).isoformat() if status == 'ready' else None,
                'note': note}, 0
        if name == 'calendar':
            service = self.google(identity)
            if query.get('id'):
                generation, event_id = self.resolve(identity, 'event', query['id'])
                if generation != service.account.generation:
                    raise MiniAppError('stale', 409)
                try:
                    item = await service._call(service.client.get_event, event_id)
                except (GoogleError, TimeoutError) as exc:
                    self.guard(identity)
                    service._owner_guard(identity)
                    if isinstance(exc, GoogleError) and exc.status in (404, 410):
                        raise MiniAppError('event_missing', 404) from None
                    raise MiniAppError('unavailable', 503) from None
                self.guard(identity)
                service._owner_guard(identity)
                if item.get('status') == 'cancelled':
                    raise MiniAppError('event_missing', 404)
                return {'event': self.event(identity, item, generation, detail=True)}, 0
            calendar_view = query.get('view', 'week')
            window_start, window_end = calendar_window(calendar_view)
            events, items = None, []
            # The whole view must fit the browser's 45-second read deadline.
            # Slow draft checks cannot discard successfully loaded events or
            # turn an unknown interval into permission to create an event.
            try:
                async with asyncio.timeout(CALENDAR_SCREEN_SECONDS):
                    events = await service.list_events(identity, window_start.isoformat(), window_end.isoformat(), limit=30)
                    proposals = service.state.list_calendar(identity, service.account, limit=8)
                    items = [self.proposal(identity, item, service.account) for item in proposals]
                    pending = [item for item in items if item['status'] == 'awaiting']
                    slots = asyncio.Semaphore(4)
                    for item in pending:
                        item['availability'] = 'unknown'

                    async def check_availability(item):
                        async with slots:
                            self.guard(identity)
                            service._owner_guard(identity)
                            verdict = await service.free_busy(item['start'], item['end'])
                            self.guard(identity)
                            service._owner_guard(identity)
                            item['availability'] = verdict

                    async with asyncio.TaskGroup() as checks:
                        for item in pending:
                            checks.create_task(check_availability(item))
            except TimeoutError:
                if events is None:
                    raise MiniAppError('unavailable', 503) from None
            except ExceptionGroup:
                # TaskGroup cancels sibling reads; preserve a fixed public
                # error while the final owner/account guards handle revocation.
                self.guard(identity)
                service._owner_guard(identity)
                raise MiniAppError('unavailable', 503) from None
            self.guard(identity)
            service._owner_guard(identity)
            visible_events = [self.event(identity, item, service.account.generation) for item in events]
            if calendar_view == 'today':
                visible_events = [projected for item in visible_events
                    if (projected := event_day_projection(item, window_start, window_end)) is not None]
                items = [projected for item in items
                    if (projected := event_day_projection(item, window_start, window_end)) is not None]
            return {'events': visible_events,
                'proposals': items, 'timezone': 'Europe/Moscow', 'view': calendar_view,
                'date': window_start.date().isoformat(), 'window_start': window_start.isoformat(),
                'window_end': window_end.isoformat(), 'limited': len(events) >= 30}, 0
        raise MiniAppError('not_found', 404)

    async def action(self, identity, action, payload, expected, request_id):
        try:
            result = await self._dispatch_action(identity, action, payload, expected, request_id)
            if (not result[0].get('confirmation') and (action.startswith(('privacy.', 'context.'))
                    or action in {'secretary.set_enabled','settings.set_model','dialog.set_model',
                        'dialog.set_excluded','dialog.context_save','dialog.context_clear',
                        'dialog.memory_clear','dialog.grok_start','dialog.grok_stop'})):
                from personalization import PersonalizationStore
                PersonalizationStore().invalidate_scope(identity.user_id, event_key='web:' + request_id)
            return result
        except FileCatalogError as exc:
            raise self.file_error(exc) from None
        except GoogleFileError as exc:
            raise google_file_error(exc) from None
        except PublicFileError:
            raise MiniAppError('public_file_unavailable', 422) from None
        except (GoogleServiceError, GoogleStateError) as exc:
            raise self.google_error(exc) from None

    async def _dispatch_action(self, identity, action, payload, expected, request_id):
        self.guard(identity)
        if type(payload) is not dict or not isinstance(action, str) or len(action) > 60:
            raise MiniAppError('invalid_request')
        if action == 'secretary.set_enabled':
            # Emergency control must not wait for a slow mail/AI/calendar action.
            self.state.claim(identity, request_id, action, payload, expected)
            result = await self._action(identity, action, payload, expected, request_id)
            self.guard(identity)
            self.state.finish(identity, request_id)
            return result, 0
        if self.lock.locked():
            raise MiniAppError('busy', 409)
        async with self.lock:
            self.state.claim(identity, request_id, action, payload, expected)
            result = await self._action(identity, action, payload, expected, request_id)
            self.guard(identity)
            try:
                self.state.finish(identity, request_id)
            except Exception:
                if action != 'draft.send' or result.get('delivery_state') != 'sent':
                    raise
                # The draft's one-way sending claim preceded the confirmed send.
                # Failure to finish the auxiliary web ledger cannot authorize a retry.
                from personalization_service import SENT_BOOKKEEPING_WARNING
                result = {**result, 'message': SENT_BOOKKEEPING_WARNING,
                          'warning': 'sent_bookkeeping_incomplete'}
            return result, 0

    async def _action(self, identity, action, payload, expected, request_id):
        command = MiniAppCommand(identity, request_id)
        options = self.dialogs.get_options(identity.user_id)
        if action.startswith('exports.'):
            return await self.export_action(identity, action, payload, expected, request_id)
        if action.startswith('academic.'):
            return await self.academic_action(identity, action, payload, expected, request_id)
        if action.startswith('file.'):
            return await self.file_action(identity, action, payload, expected, request_id)
        if action.startswith(('personalization.', 'draft.', 'timing.')):
            return await self.personal_action(identity, action, payload, expected, request_id)
        destructive = {'context.clear', 'dialogs.hide', 'dialog.context_clear', 'dialog.memory_clear',
                       'dialog.grok_start', 'calendar.confirm', 'calendar.reject',
                       'storage.delete', 'privacy.fact_delete', 'contact.category_delete',
                       'assistant_chat_clear'}
        if action in destructive:
            token = self.state.confirmation(identity, action, payload, expected)
            if token is not None:
                return {'confirmation': {'token': token, 'message': 'Подтвердить действие?'}}
        if action.startswith(('storage.', 'privacy.', 'contact.')):
            return await self.workspace_action(identity, action, payload, expected)
        if action == 'assistant_chat_clear':
            self.assistant_chat.clear(identity, expected)
            if self.speech is not None:
                self.speech.clear_cache()
            data, _ = await self.screen(identity, 'assistant_chat')
            return {'conversation': data, 'message': 'Начат новый разговор'}
        if action == 'secretary.set_enabled':
            from secretary_control import apply_web_control
            current, current_revision = await self.screen(identity, 'settings')
            # Old open clients may send the exact current settings hash. New
            # clients use the independent pause token; mail/model refreshes do
            # not invalidate the emergency switch.
            if expected!=current_revision:self.expect(expected,current['pause_revision'])
            if not apply_web_control(identity, payload.get('enabled'), request_id=request_id,
                                     expected_current=current['enabled']):
                raise MiniAppError('stale', 409)
            runtime = self.application.bot_data.get('business_runtime')
            if runtime is not None:
                runtime.reply_control_changed(identity.user_id)
        elif action == 'settings.set_model':
            model, scope = payload.get('model'), payload.get('scope')
            from provider_clients import EFFORT_LEVELS
            allowed = ('auto', *EFFORT_LEVELS) if scope == 'effort' else MODES
            if not isinstance(model, str) or model not in allowed or scope not in {'business', 'personal', 'effort'}:
                raise MiniAppError('invalid_request')
            current, current_revision = await self.screen(identity, 'settings')
            self.expect(expected, current_revision)
            if scope == 'effort':
                if current['reply_effort'] is None:
                    raise MiniAppError('not_ready', 503)
                self.set_private_setting(identity, 'reply_reasoning_effort', model, request_id,
                                         expected=current['reply_effort'])
            elif scope == 'business':
                if not self.dialogs.mutate_options(command, expected_revision=options.revision, mode=model):
                    raise MiniAppError('stale', 409)
            else:
                self.set_private_setting(identity, 'miniapp_personal_model', model, request_id,
                                         expected=current['owner_model'])
        elif action in {'context.save', 'context.clear'}:
            scope = payload.get('scope')
            current, current_revision = await self.screen(identity, 'context', {'scope': scope})
            self.expect(expected, current_revision)
            text = '' if action == 'context.clear' else payload.get('text')
            if not isinstance(text, str) or len(text) > current['max_length']:
                raise MiniAppError('invalid_request')
            if scope == 'personal':
                digest = hashlib.sha256(current['text'].encode()).hexdigest()
                ok = self.context_store().web_change(identity, text or None, expected_digest=digest, request_id=request_id)
            else:
                ok = self.dialogs.mutate_options(command, expected_revision=options.revision, context_text=text)
            if not ok:
                raise MiniAppError('stale', 409)
        elif action in {'dialogs.hide', 'dialogs.restore'}:
            view = self.views.get(identity.session_id)
            if view is None:
                raise MiniAppError('stale', 409)
            self.expect(expected, self.list_revision(view))
            ok = self.dialogs.change_list_view(command, expected_revision=view.revision,
                through=view.through if action == 'dialogs.hide' else None, undo=action == 'dialogs.restore')
            if not ok:
                raise MiniAppError('stale', 409)
        elif action.startswith('dialog.'):
            key = self.resolve(identity, 'dialog', payload.get('id'))
            snap = self.dialogs.export_snapshot(key)
            if snap is None:
                raise MiniAppError('stale', 409)
            data_operation=action in {'dialog.memory_clear','dialog.export'}
            self.expect(expected,snap.revision if data_operation else snap.control_revision)
            changes = {}
            if action == 'dialog.export':
                # All retained text, including voice transcript markers; no media files.
                rows = [snap.label, snap.summary, '']
                rows.extend(f"{entry.role}{' [голосовое]' if entry.voice else ''}: {entry.text}"
                            for entry in snap.retained)
                text = '\n'.join(rows)
                if len(text.encode()) > 512 * 1024:
                    raise MiniAppError('unavailable', 503)
                return {'text': text, 'filename': 'dialog.txt'}
            if action == 'dialog.set_model': changes['mode'] = payload.get('model')
            elif action == 'dialog.set_excluded': changes['excluded'] = payload.get('excluded')
            elif action == 'dialog.context_save': changes['context_text'] = payload.get('text')
            elif action == 'dialog.context_clear': changes['context_text'] = ''
            elif action == 'dialog.memory_clear': changes['clear_memory'] = True
            elif action in {'dialog.grok_start', 'dialog.grok_stop'}:
                from xai_runtime import grok_ready
                if action == 'dialog.grok_start' and not grok_ready():
                    raise MiniAppError('not_ready', 503)
                style = 'normal' if action == 'dialog.grok_stop' else payload.get('style')
                if not isinstance(style, str) or style not in GROK_STYLES | {'normal'}:
                    raise MiniAppError('invalid_request')
                changes['style'] = style
            else: raise MiniAppError('unsupported')
            if not self.dialogs.mutate_dialog(key, command,
                    expected_revision=snap.revision if data_operation else None,
                    expected_control_revision=None if data_operation else snap.control_revision,
                    expected_global_revision=snap.global_revision, **changes):
                raise MiniAppError('stale', 409)
        elif action == 'mail.refresh':
            data, _ = await self.screen(identity, 'mail', {'source': payload.get('source', 'all')})
            return {**data, 'message': 'Почта обновлена' if data['status'] == 'ready' else
                    'Свежую проверку завершить не удалось. Показаны сохранённые заголовки.'}
        elif action == 'mail.summarize':
            service = self.google(identity)
            generation, message_id = self.resolve(identity, 'mail', payload.get('id'))
            if generation != service.account.generation: raise MiniAppError('stale', 409)
            result = await service.summarize_mail(identity, message_id, explicit=True, guard=lambda: self.guard(identity))
            return {'summary': result.text}
        elif action.startswith('calendar.'):
            return await self.calendar_action(identity, action, payload, expected, request_id)
        elif action == 'ask':
            from owner_api import create_client
            from owner_tasks import (select_model, OwnerSelection, SOL, LUNA, format_answer,
                                    owner_input_messages, owner_response_text, INSTRUCTIONS)
            policy = self.owner_policy()
            if not policy.enabled: raise MiniAppError('not_ready', 503)
            text = payload.get('text')
            conversation = payload.get('conversation', False)
            if type(conversation) is not bool:
                raise MiniAppError('invalid_request')
            model = payload.get('model', storage.get_setting('miniapp_personal_model') or 'auto')
            if not isinstance(model, str) or model not in MODES: raise MiniAppError('invalid_request')
            reference = self.context_store().get(identity)
            selected = select_model(text, policy, context_text=reference)
            if model == 'sol':
                if policy.complex_model != SOL: raise MiniAppError('not_ready', 503)
                selected = OwnerSelection(SOL, policy.complex_output_tokens, 'low')
            elif model == 'luna': selected = OwnerSelection(LUNA, policy.standard_output_tokens, 'none')
            lease, client, completed = None, None, False
            try:
                self.guard(identity)
                inputs = owner_input_messages(text, reference, policy)
                instructions, used = INSTRUCTIONS, 0
                if conversation:
                    from owner_assistant_chat import context_messages, CHAT_INSTRUCTIONS
                    lease = self.assistant_chat.begin(identity, expected, request_id)
                    previous, used = context_messages(lease.pairs)
                    # Current reference and request retain their existing 3000/3500
                    # bounds; the explicit chat adds at most 12k complete history
                    # characters. All supplied input is admitted and billed together.
                    inputs[-1:-1] = previous
                    instructions = CHAT_INSTRUCTIONS
                from provider_clients import reply_timeout
                async with asyncio.timeout(reply_timeout(min(policy.request_timeout, 30) if conversation else policy.request_timeout)):
                    from public_web_search import answer_public_query, public_query
                    topic = public_query(text)
                    if topic is not None:
                        used = 0
                        answer = await answer_public_query(topic, selected.model, owner=True, effort=selected.reasoning_effort)
                    else:
                        from abuse_limits import admit_provider
                        from provider_clients import reply_options
                        client = create_client(policy)
                        admit_provider('miniapp_ask', selected.model, str(inputs))
                        result = await measured_async(lambda: client.responses.create(model=selected.model, instructions=instructions,
                            input=inputs,
                            **reply_options(selected.model, selected.max_output_tokens, effort=selected.reasoning_effort),
                            tools=[], store=False, service_tier='default'), model=selected.model, kind='owner_task')
                        answer = owner_response_text(result)
                self.guard(identity)
                if self.context_store().get(identity) != reference: raise MiniAppError('stale', 409)
                formatted = format_answer(answer, policy)
                if conversation:
                    self.assistant_chat.finish(identity, lease, text, formatted, used)
                    completed = True
                    data, _ = await self.screen(identity, 'assistant_chat')
                    return {'answer': formatted, 'conversation': data}
                return {'answer': formatted}
            finally:
                if lease is not None and not completed:
                    try:
                        self.assistant_chat.abort(identity, lease)
                    except (MiniAppError, sqlite3.Error):
                        pass  # The failed lease expires; never replay the provider.
                if client is not None:
                    await client.close()
        elif action == 'summary.create':
            if self.summary_callback is None: raise MiniAppError('not_ready', 503)
            self.guard(identity)
            outcome = self.summary_callback(identity.user_id)
            if outcome != 'accepted': raise MiniAppError('busy', 409)
            return {'message': 'Отчёт готовится. Файл с полным текстом сообщений появится в личном чате бота.'}
        elif action == 'notifications.connect':
            self.set_private_setting(identity, 'notification_chat_id', str(identity.user_id), request_id)
        elif action == 'notifications.test':
            self.guard(identity)
            async with asyncio.timeout(10):
                await self.application.bot.send_message(chat_id=identity.user_id,
                    text='🔔 Уведомления секретаря работают.', parse_mode=None)
        else:
            raise MiniAppError('unsupported')
        return {'message': 'Готово'}

    @staticmethod
    def expect(expected, actual):
        if type(expected) is not int or expected != actual:
            raise MiniAppError('stale', 409)

    async def calendar_action(self, identity, action, payload, expected, request_id):
        service = self.google(identity)
        if action == 'calendar.prepare':
            from calendar_intent import merge_turn
            draft_id = payload.get('draft_id')
            previous = None
            if draft_id is not None:
                previous = self.resolve(identity, 'draft', draft_id)
            result = merge_turn(payload.get('text'), sent_at=datetime.now(timezone.utc), draft=previous, owner_mode=True)
            self.guard(identity)
            if not result.complete:
                key = self.opaque(identity, 'draft', result.draft) if result.draft else None
                return {'draft': {'id': key, 'status': 'needs_details', 'question': result.question or
                    'Укажи название встречи, дату, время и длительность. Можно уточнить голосом в чате бота.', 'revision': 0}}
            verdict = await service.free_busy(result.start, result.end)
            self.guard(identity)
            proposal = service.state.prepare_calendar(service.account, title=result.draft.title,
                start=result.start, end=result.end, time_zone=result.draft.zone, location=result.draft.location)
            return {'draft': {**self.proposal(identity, proposal, service.account), 'availability': verdict}}
        generation, proposal_id = self.resolve(identity, 'proposal', payload.get('id'))
        if generation != service.account.generation: raise MiniAppError('stale', 409)
        self.guard(identity)
        if action == 'calendar.reject':
            ok = service.state.cancel_calendar_web(identity, service.account, proposal_id, expected, request_id=request_id)
            if not ok: raise MiniAppError('stale', 409)
            return {'message': 'Предложение отклонено'}
        if action == 'calendar.confirm':
            ok = service.state.confirm_calendar_web(identity, service.account, proposal_id, expected, request_id=request_id)
            if not ok: raise MiniAppError('stale', 409)
            status = await service.create_confirmed(proposal_id, expected, guard=lambda: self.guard(identity))
            return {'status': status, 'message': 'Встреча записана' if status == 'created' else
                    'Запись не подтверждена. Проверь календарь; повторную запись автоматически не выполняем.'}
        raise MiniAppError('unsupported')
