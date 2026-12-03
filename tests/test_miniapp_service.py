"""Synthetic end-to-end adapter tests over real temporary owner/dialog/Google stores."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import storage
from dialog_memory import DialogKey, OwnerCommand
from google_client import Availability, GoogleError
from google_service import GoogleService, GoogleServiceError
from google_state import GoogleState
from miniapp_auth import MiniAppError, VerifiedMiniAppIdentity
from miniapp_service import MiniAppService
from owner_context import OwnerContextStore, OwnerContextIdentity
from owner_response_fixtures import completed_response
from owner_tasks import OwnerPolicy, SOL


class MiniAppServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_effort_sets_native_reply_wire_for_both_routes(self):
        from provider_clients import reply_options
        from claude_provider import build_request
        from storage import get_setting
        env = {'SECRETARY_TEXT_PROVIDER':'claude', 'SECRETARY_CLAUDE_DEFAULT_MODEL':'claude-opus-5-5',
               'SECRETARY_CLAUDE_COMPLEX_MODEL':'claude-fable-5-1'}
        with patch.dict('os.environ', env):
            data, ver = await self.service.screen(self.identity, 'settings')
            self.assertEqual(data['reply_effort'],'auto')
            self.assertEqual(data['reply_models']['sol'],'claude-fable-5-1')
            await self.action('settings.set_model', {'scope':'effort','model':'xhigh'}, ver)
            self.assertEqual(get_setting('reply_reasoning_effort'),'xhigh')
            for logical, native in (('gpt-5.6-luna','claude-opus-5-5'),('gpt-5.6-sol','claude-fable-5-1')):
                options = reply_options(logical, 512, effort='none')
                wire, _, _ = build_request({'model':logical,'input':'Synthetic request',**options})
                self.assertEqual(wire['model'],native)
                self.assertEqual(wire['output_config']['effort'],'xhigh')
                self.assertEqual(wire['max_tokens'],8192)
            client = Mock()
            client.responses.create = AsyncMock(return_value=completed_response('Синтетический ответ'))
            client.close = AsyncMock()
            with patch('owner_api.create_client', return_value=client):
                await self.action('ask', {'text': 'Составь короткую заметку', 'model': 'sol'})
            self.assertEqual(client.responses.create.await_args.kwargs['reasoning'], {'effort': 'xhigh'})

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic-miniapp.db'
        active = patch.object(storage, 'DB_PATH', self.path)
        active.start()
        self.addCleanup(active.stop)
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(target, side_effect=AssertionError('Offline synthetic test'))
            guard.start()
            self.addCleanup(guard.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', '101')
        self.owner = 101
        self.identity = VerifiedMiniAppIdentity(101, 303, 'A' * 43, time.time() + 900)
        self.chat_identity = OwnerContextIdentity(101, 101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.context = OwnerContextStore(self.connect, lambda: self.owner)
        self.context.initialize(self.chat_identity)
        self.gstate = GoogleState(self.connect)
        self.gstate.initialize()
        self.account = self.gstate.configure_account(self.chat_identity, 'owner@example.com', verified_email='owner@example.com')
        self.client = Mock()
        self.client.list_labels = AsyncMock(return_value={'labels': [
            {'id': 'uni', 'name': 'Секретарь/Университет', 'type': 'user'},
            {'id': 'yandex', 'name': 'Секретарь/Яндекс', 'type': 'user'}]})
        self.client.list_messages = AsyncMock(return_value={'messages': [{'id': 'synthetic_mail'}]})
        self.client.get_message = AsyncMock(side_effect=lambda key, **kwargs: {
            'id': key, 'labelIds': ['uni'], 'internalDate': '1000',
            'text': 'Приглашение на семинар. Начало 15 сентября в 10:00.',
            'payload': {'headers': [{'name': 'from', 'value': 'lecturer@example.com'},
                                   {'name': 'subject', 'value': 'Семинар'},
                                   {'name': 'date', 'value': 'Mon, 14 Sep 2026 10:00:00 +0300'}]}})
        self.client.list_events = AsyncMock(return_value={'items': []})
        self.client.free_busy = AsyncMock(return_value=Availability(True))
        self.client.create_event = AsyncMock(side_effect=lambda key, payload: {
            'id': key, 'status': 'confirmed', **payload})
        self.summary = AsyncMock(return_value='Приглашение на семинар 15 сентября в 10:00.')
        self.google = GoogleService(self.client, self.gstate, self.account,
            send_owner=AsyncMock(), current_owner=lambda: self.owner, summary_provider=self.summary)
        self.application = SimpleNamespace(bot_data={}, bot=SimpleNamespace(
            username='synthetic_bot', send_message=AsyncMock()))
        self.policy = OwnerPolicy(enabled=True, complex_model=SOL)
        self.summary_callback = Mock(return_value='accepted')
        self.service = MiniAppService(self.application, current_owner=lambda: self.owner,
            google_service=lambda: self.google, context_store=lambda: self.context,
            owner_policy=lambda: self.policy, summary_callback=self.summary_callback)
        self.key = DialogKey(101, 'synthetic_connection', 202)
        self.service.dialogs.ensure_dialog(self.key, label='Друг', username='synthetic_friend')
        # Production prepares optional screen schemas at trusted startup.
        from personalization import PersonalizationStore
        PersonalizationStore(self.connect).initialize(101)
        from privacy_vault import PrivacyVault
        PrivacyVault().initialize(101)
        from file_catalog import FileCatalog
        FileCatalog(self.connect).initialize()
        self.requests = 0
        grok = patch('xai_runtime.grok_ready', return_value=True)
        grok.start()
        self.addCleanup(grok.stop)

    def request_id(self):
        self.requests += 1
        return f'{self.requests:032x}'

    async def action(self, name, payload, revision=0, *, confirm=False):
        response, version = await self.service.action(self.identity, name, payload, revision, self.request_id())
        if confirm:
            self.assertIn('confirmation', response)
            response, version = await self.service.action(self.identity, name,
                {**payload, 'confirmation_token': response['confirmation']['token']}, revision, self.request_id())
        return response

    async def dialog(self):
        data, _ = await self.service.screen(self.identity, 'dialogs')
        return data['items'][0]

    def proposal(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        return self.gstate.prepare_calendar(self.account, title='Синтетическая встреча',
            start=start.isoformat(), end=(start + timedelta(hours=1)).isoformat(), time_zone='UTC')

    def change_owner(self):
        self.owner = 999
        storage.set_setting('owner_user_id', '999')

    async def test_bootstrap_and_settings_share_stable_pause_revision(self):
        data, first = await self.service.screen(self.identity, 'bootstrap')
        _, second = await self.service.screen(self.identity, 'bootstrap')
        settings, settings_revision = await self.service.screen(self.identity, 'settings')
        self.assertEqual(first, second)
        self.assertEqual(first, settings_revision)
        self.assertTrue(data['capabilities']['grok'])
        self.assertTrue(settings['enabled'])
        await self.action('secretary.set_enabled', {'enabled': False}, first)
        changed, revision = await self.service.screen(self.identity, 'settings')
        self.assertFalse(changed['enabled'])
        self.assertNotEqual(revision, first)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('secretary.set_enabled', {'enabled': True}, first)

    async def test_emergency_pause_works_while_other_action_lock_busy(self):
        _, version = await self.service.screen(self.identity, 'bootstrap')
        await self.service.lock.acquire()
        try:
            await self.action('secretary.set_enabled', {'enabled': False}, version)
        finally:
            self.service.lock.release()
        self.assertEqual(storage.get_setting('auto_reply_enabled'), '0')

    async def test_foreign_expired_and_fake_identity_rejected_before_data(self):
        for identity in (replace(self.identity, user_id=999),
                         replace(self.identity, expires_at=time.time() - 1),
                         SimpleNamespace(valid=lambda owner: True)):
            with self.assertRaises(MiniAppError):
                await self.service.screen(identity, 'settings')
        self.change_owner()
        with self.assertRaises(MiniAppError):
            await self.service.screen(self.identity, 'settings')

    async def test_opaque_ids_are_kind_session_account_bound(self):
        item = await self.dialog()
        self.assertNotIn('synthetic_connection', item['id'])
        foreign_session = replace(self.identity, session_id='B' * 43)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(foreign_session, 'dialogs', {'id': item['id']})
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(self.identity, 'mail', {'id': item['id']})
        mailbox, _ = await self.service.screen(self.identity, 'mail', {'source': 'university'})
        old_id = mailbox['items'][0]['id']
        self.gstate.configure_account(self.chat_identity, self.account.email, verified_email=self.account.email)
        with self.assertRaises((GoogleServiceError, MiniAppError)):
            await self.service.screen(self.identity, 'mail', {'id': old_id})

    async def test_personal_and_business_context_isolated_cas_and_clear_confirmed(self):
        _, version = await self.service.screen(self.identity, 'context', {'scope': 'personal'})
        await self.action('context.save', {'scope': 'personal', 'text': 'Личная справка.'}, version)
        data, current = await self.service.screen(self.identity, 'context', {'scope': 'personal'})
        self.assertEqual(data['text'], 'Личная справка.')
        business, business_version = await self.service.screen(self.identity, 'context', {'scope': 'business'})
        self.assertEqual(business['text'], '')
        await self.action('context.save', {'scope': 'business', 'text': 'Справка для собеседников.'}, business_version)
        self.assertEqual(self.context.get(self.identity), 'Личная справка.')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('context.save', {'scope': 'personal', 'text': 'Устаревшее'}, version)
        await self.action('context.clear', {'scope': 'personal'}, current, confirm=True)
        self.assertIsNone(self.context.get(self.identity))
        self.assertEqual(self.service.dialogs.get_options(101).general_context, 'Справка для собеседников.')

    async def test_dialog_changes_and_txt_export_use_same_real_stores(self):
        self.service.dialogs.remember(self.key, 1, 'human', 'Текст голосового', voice=True)
        item = await self.dialog()
        exported = await self.action('dialog.export', {'id': item['id']}, item['revision'])
        self.assertIn('[голосовое]', exported['text'])
        await self.action('dialog.context_save', {'id': item['id'], 'text': 'Этот человек коллега.'}, item['control_revision'])
        item = await self.dialog()
        await self.action('dialog.set_model', {'id': item['id'], 'model': 'sol'}, item['control_revision'])
        item = await self.dialog()
        await self.action('dialog.set_excluded', {'id': item['id'], 'excluded': True}, item['control_revision'])
        saved = self.service.dialogs.snapshot(self.key)
        self.assertEqual(saved.mode, 'sol')
        self.assertTrue(saved.excluded)
        self.assertEqual(saved.dialog_context, 'Этот человек коллега.')

    async def test_grok_three_styles_independent_lease_stop_and_no_global_change(self):
        for style in ('mock', 'aggressive', 'aggressive_mock'):
            item = await self.dialog()
            await self.action('dialog.grok_start', {'id': item['id'], 'style': style}, item['revision'], confirm=True)
            saved = self.service.dialogs.snapshot(self.key)
            self.assertEqual(saved.style, style)
            self.assertTrue(time.time() + 1190 < saved.grok_expires_at < time.time() + 1201)
        item = await self.dialog()
        await self.action('dialog.grok_stop', {'id': item['id']}, item['revision'])
        self.assertEqual(self.service.dialogs.snapshot(self.key).style, 'normal')
        self.assertEqual(self.service.dialogs.get_options(101).style, 'normal')

    async def test_active_grok_view_keeps_hidden_live_lease_reachable_for_stop(self):
        item = await self.dialog()
        await self.action('dialog.grok_start', {'id': item['id'], 'style': 'mock'}, item['revision'], confirm=True)
        _, version = await self.service.screen(self.identity, 'dialogs')
        await self.action('dialogs.hide', {}, version, confirm=True)
        normal, _ = await self.service.screen(self.identity, 'dialogs')
        self.assertEqual(normal['items'], [])
        active, _ = await self.service.screen(self.identity, 'dialogs', {'view': 'active'})
        self.assertTrue(active['active_only'])
        self.assertFalse(active['can_clear'])
        self.assertFalse(active['has_more'])
        self.assertEqual(len(active['items']), 1)
        item = active['items'][0]
        await self.action('dialog.grok_stop', {'id': item['id']}, item['revision'])
        active, _ = await self.service.screen(self.identity, 'dialogs', {'view': 'active'})
        self.assertEqual(active['items'], [])

    async def test_stale_confirmation_cannot_clear_new_memory(self):
        self.service.dialogs.remember(self.key, 1, 'human', 'Старое сообщение')
        item = await self.dialog()
        first = await self.action('dialog.memory_clear', {'id': item['id']}, item['revision'])
        self.service.dialogs.remember(self.key, 2, 'human', 'Новое сообщение')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('dialog.memory_clear', {'id': item['id'],
                'confirmation_token': first['confirmation']['token']}, item['revision'])
        self.assertEqual(len(self.service.dialogs.export_snapshot(self.key).retained), 2)

    async def test_hide_restore_uses_shared_list_and_retains_data(self):
        data, version = await self.service.screen(self.identity, 'dialogs')
        await self.action('dialogs.hide', {}, version, confirm=True)
        self.assertEqual(self.service.dialogs.list_dialogs(101), ())
        self.assertIsNotNone(self.service.dialogs.snapshot(self.key))
        data, version = await self.service.screen(self.identity, 'dialogs')
        self.assertTrue(data['can_restore'])
        await self.action('dialogs.restore', {}, version)
        self.assertEqual(len(self.service.dialogs.list_dialogs(101)), 1)

    async def test_list_confirmation_cannot_silently_adopt_newer_screen_watermark(self):
        _, version = await self.service.screen(self.identity, 'dialogs')
        first = await self.action('dialogs.hide', {}, version)
        self.service.dialogs.remember(self.key, 2, 'human', 'Новое сообщение')
        await self.service.screen(self.identity, 'dialogs')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('dialogs.hide', {'confirmation_token': first['confirmation']['token']}, version)
        self.assertEqual(len(self.service.dialogs.list_dialogs(101)), 1)

    async def test_mail_list_detail_only_summary_button_invokes_ai(self):
        listing, version = await self.service.screen(self.identity, 'mail', {'source': 'university'})
        self.assertEqual(listing['items'][0]['source'], 'university')
        self.assertNotEqual(listing['sources'][1]['status'], 'ready')
        mail_id = listing['items'][0]['id']
        detail, _ = await self.service.screen(self.identity, 'mail', {'id': mail_id})
        self.assertIn('Приглашение', detail['mail']['body'])
        self.summary.assert_not_awaited()
        summarized = await self.action('mail.summarize', {'id': mail_id}, version)
        self.assertIn('семинар', summarized['summary'])
        await self.action('mail.summarize', {'id': mail_id}, version)
        self.assertEqual(self.summary.await_count, 1)

    async def test_calendar_prepare_never_inserts_and_confirmation_inserts_once(self):
        proposal = self.proposal()
        listing, _ = await self.service.screen(self.identity, 'calendar')
        item = listing['proposals'][0]
        self.assertEqual(item['availability'], 'free')
        self.client.create_event.assert_not_awaited()
        response = await self.action('calendar.confirm', {'id': item['id']}, item['revision'], confirm=True)
        self.assertEqual(response['status'], 'created')
        self.assertEqual(self.client.create_event.await_count, 1)
        self.assertEqual(self.gstate.get_calendar(self.account, proposal.proposal_id).status, 'created')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('calendar.confirm', {'id': item['id']}, item['revision'], confirm=True)
        self.assertEqual(self.client.create_event.await_count, 1)

    async def test_calendar_proposed_duration_is_visible_before_owner_confirmation(self):
        start = datetime.now(timezone.utc) + timedelta(days=1)
        proposal = self.gstate.prepare_calendar(self.account, title='Встреча',
            start=start.isoformat(), end=(start + timedelta(minutes=30)).isoformat(),
            time_zone='UTC', interlocutor_key='synthetic-person', duration_proposed=True)
        listing, _ = await self.service.screen(self.identity, 'calendar')
        item = listing['proposals'][0]
        self.assertTrue(item['duration_proposed'])
        self.assertEqual(item['end'], proposal.end)
        self.client.create_event.assert_not_awaited()

    async def test_dialog_all_view_matches_initial_list_and_rejects_unknown_view(self):
        default, version = await self.service.screen(self.identity, 'dialogs')
        selected, selected_version = await self.service.screen(self.identity, 'dialogs', {'view': 'all'})
        self.assertEqual(selected, default)
        self.assertEqual(selected_version, version)
        with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
            await self.service.screen(self.identity, 'dialogs', {'view': 'other'})

    async def test_calendar_screen_requests_exact_seven_day_window(self):
        await self.service.screen(self.identity, 'calendar')
        start, end = self.client.list_events.await_args.args
        self.assertEqual(datetime.fromisoformat(end) - datetime.fromisoformat(start), timedelta(days=7))
        self.assertEqual(self.client.list_events.await_args.kwargs['max_results'], 30)

    async def test_slow_calendar_drafts_bound_concurrency_keep_events_and_cancel_reads(self):
        proposals = [self.proposal() for _ in range(8)]
        self.client.list_events.return_value = {'items': [{'id': 'synthetic_event', 'summary': 'Событие',
            'start': {'date': '2026-09-14'}, 'end': {'date': '2026-09-15'}}]}
        active, peak, cancelled = 0, 0, 0
        all_started = asyncio.Event()
        block = asyncio.Event()

        async def slow(*args, **kwargs):
            nonlocal active, peak, cancelled
            active += 1
            peak = max(active, peak)
            if active == 4:
                all_started.set()
            try:
                await block.wait()
                return Availability(True)
            except asyncio.CancelledError:
                cancelled += 1
                raise
            finally:
                active -= 1

        self.client.free_busy.side_effect = slow
        with patch('miniapp_service.CALENDAR_SCREEN_SECONDS', 0.2):
            result_task = asyncio.create_task(self.service.screen(self.identity, 'calendar'))
            await asyncio.wait_for(all_started.wait(), 1)
            result, _ = await asyncio.wait_for(result_task, 1)
        self.assertEqual(len(result['events']), 1)
        self.assertEqual(len(result['proposals']), 8)
        self.assertEqual({item['availability'] for item in result['proposals']}, {'unknown'})
        self.assertEqual(peak, 4)
        self.assertEqual(active, 0)
        self.assertEqual(cancelled, 4)
        self.assertEqual(self.client.free_busy.await_count, 4)
        self.client.create_event.assert_not_awaited()
        self.assertTrue(all(self.gstate.get_calendar(self.account, proposal.proposal_id) == proposal
                            for proposal in proposals))

    async def test_calendar_confirmation_rechecks_busy_after_free_screen_without_inserting(self):
        self.proposal()
        listing, _ = await self.service.screen(self.identity, 'calendar')
        item = listing['proposals'][0]
        self.assertEqual(item['availability'], 'free')
        self.client.free_busy.return_value = Availability(True, busy=True)
        result = await self.action('calendar.confirm', {'id': item['id']}, item['revision'], confirm=True)
        self.assertEqual(result['status'], 'needs_reconfirmation')
        self.assertEqual(self.client.free_busy.await_count, 2)
        self.client.create_event.assert_not_awaited()

    async def test_calendar_generation_change_during_availability_rejects_old_event_view(self):
        self.proposal()
        self.client.list_events.return_value = {'items': [{'id': 'synthetic_event', 'summary': 'PRIVATE OLD EVENT',
            'start': {'date': '2026-09-14'}, 'end': {'date': '2026-09-15'}}]}
        async def busy(*args, **kwargs):
            self.gstate.configure_account(self.chat_identity, self.account.email, verified_email=self.account.email)
            return Availability(True)
        self.client.free_busy.side_effect = busy
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(self.identity, 'calendar')

    async def test_calendar_prepare_collects_details_without_google_write(self):
        initial = await self.action('calendar.prepare', {'text': 'Название: Обсуждение проекта'})
        self.assertEqual(initial['draft']['status'], 'needs_details')
        self.assertTrue(initial['draft']['id'])
        complete = await self.action('calendar.prepare', {'draft_id': initial['draft']['id'],
                                    'text': 'завтра с 15:00 до 16:00'})
        self.assertEqual(complete['draft']['status'], 'awaiting')
        self.assertEqual(complete['draft']['availability'], 'free')
        self.assertEqual(complete['draft']['title'], 'Обсуждение проекта')
        self.client.create_event.assert_not_awaited()

    async def test_failed_source_refresh_shows_error_cache_not_false_success(self):
        data, _ = await self.service.screen(self.identity, 'mail', {'source': 'university'})
        self.assertEqual(len(data['items']), 1)
        self.client.list_messages.side_effect = TimeoutError()
        result = await self.action('mail.refresh', {'source': 'university'})
        self.assertEqual(result['status'], 'error')
        self.assertEqual(len(result['items']), 1)
        self.assertIsNone(result['checked_at'])
        self.assertNotEqual(result['message'], 'Почта обновлена')

    async def test_auth_mail_summary_error_has_fixed_reason_without_provider_call(self):
        data, _ = await self.service.screen(self.identity, 'mail', {'source': 'university'})
        original = self.client.get_message.side_effect
        self.client.get_message.side_effect = lambda key, **kwargs: {
            **original(key, **kwargs), 'text': 'Ваш код для входа: 123456'}
        with self.assertRaisesRegex(MiniAppError, 'summary_sensitive') as caught:
            await self.action('mail.summarize', {'id': data['items'][0]['id']})
        self.assertEqual(caught.exception.status, 422)
        self.summary.assert_not_awaited()

    async def test_manual_ask_sol_luna_and_saved_default_use_existing_client_context(self):
        self.context.set(self.chat_identity, 'Я врач.')
        client = Mock()
        client.responses.create = AsyncMock(return_value=completed_response('Ответ на личную задачу.'))
        client.close = AsyncMock()
        with patch('owner_api.create_client', return_value=client):
            await self.action('ask', {'text': 'Составь короткую заметку', 'model': 'sol'})
            self.assertEqual(client.responses.create.await_args.kwargs['model'], SOL)
            await self.action('ask', {'text': 'Составь короткую заметку', 'model': 'luna'})
            self.assertEqual(client.responses.create.await_args.kwargs['model'], 'gpt-5.6-luna')
            settings, version = await self.service.screen(self.identity, 'settings')
            await self.action('settings.set_model', {'scope': 'personal', 'model': 'sol'}, version)
            await self.action('ask', {'text': 'Краткая задача'})
            options = client.responses.create.await_args.kwargs
            self.assertEqual(options['model'], SOL)
            self.assertIn('Я врач.', options['input'][0]['content'][0]['text'])
            self.assertEqual(options['tools'], [])
            self.assertFalse(options['store'])
        self.assertEqual(client.close.await_count, 3)

    async def test_ask_late_context_or_owner_change_drops_result_without_retry(self):
        client = Mock()
        async def complete(**kwargs):
            self.context.set(self.chat_identity, 'Новая справка')
            return completed_response('Late response')
        client.responses.create = AsyncMock(side_effect=complete)
        client.close = AsyncMock()
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('ask', {'text': 'Короткая задача'})
        self.assertEqual(client.responses.create.await_count, 1)

    async def test_action_replay_is_not_retried_and_payload_bound(self):
        request_id = self.request_id()
        await self.service.action(self.identity, 'notifications.test', {}, 0, request_id)
        with self.assertRaisesRegex(MiniAppError, 'already_attempted'):
            await self.service.action(self.identity, 'notifications.test', {}, 0, request_id)
        with self.assertRaisesRegex(MiniAppError, 'conflict'):
            await self.service.action(self.identity, 'notifications.test', {'extra': 1}, 0, request_id)
        self.application.bot.send_message.assert_awaited_once()
        self.assertEqual(self.application.bot.send_message.await_args.kwargs['chat_id'], 101)

    async def test_notification_connect_and_summary_use_only_owner(self):
        await self.action('notifications.connect', {})
        self.assertEqual(storage.get_setting('notification_chat_id'), '101')
        result = await self.action('summary.create', {})
        self.assertIn('личном чате', result['message'])
        self.summary_callback.assert_called_once_with(101)
        self.change_owner()
        with self.assertRaises(MiniAppError):
            await self.action('notifications.connect', {})

    async def test_dialog_detail_shows_only_five_recent_entries_and_clear_is_shared(self):
        for number in range(1, 9):
            self.service.dialogs.remember(self.key, number,
                ('human', 'owner', 'assistant')[number % 3], f'Сообщение {number}', voice=number == 8)
        foreign = DialogKey(101, 'another_connection', 204)
        self.service.dialogs.ensure_dialog(foreign, label='Другой')
        self.service.dialogs.remember(foreign, 10, 'human', 'Не из этого диалога')
        listing, _ = await self.service.screen(self.identity, 'dialogs')
        item = next(row for row in listing['items'] if row['name'] == 'Друг')
        self.assertNotIn('memory_recent', item)
        result, version = await self.service.screen(self.identity, 'dialogs', {'id': item['id']})
        detail = result['dialog']
        self.assertEqual(detail['memory_status'], 'ready')
        self.assertEqual([entry['text'] for entry in detail['memory_recent']],
                         [f'Сообщение {number}' for number in range(4, 9)])
        self.assertEqual(detail['memory_recent'][-1],
                         {'role': 'assistant', 'text': 'Сообщение 8', 'voice': True})
        self.assertEqual(detail['message_count'], 8)
        await self.action('dialog.memory_clear', {'id': item['id']}, version, confirm=True)
        cleared, _ = await self.service.screen(self.identity, 'dialogs', {'id': item['id']})
        self.assertEqual(cleared['dialog']['memory_recent'], [])
        self.assertEqual(cleared['dialog']['memory_status'], 'empty')
        self.assertEqual(self.service.dialogs.snapshot(foreign).recent[0].text, 'Не из этого диалога')
        self.summary.assert_not_awaited()

    async def test_dialog_effective_model_tracks_inheritance_without_changing_configured_choice(self):
        item = await self.dialog()
        self.assertEqual((item['model'], item['global_model'], item['effective_model']), ('auto', 'auto', 'auto'))
        _, version = await self.service.screen(self.identity, 'settings')
        await self.action('settings.set_model', {'scope': 'business', 'model': 'sol'}, version)
        item = await self.dialog()
        self.assertEqual((item['model'], item['global_model'], item['effective_model']), ('auto', 'sol', 'sol'))
        await self.action('dialog.set_model', {'id': item['id'], 'model': 'luna'}, item['revision'])
        item = await self.dialog()
        self.assertEqual((item['model'], item['global_model'], item['effective_model']), ('luna', 'sol', 'luna'))
        await self.action('dialog.set_model', {'id': item['id'], 'model': 'auto'}, item['revision'])
        detail, _ = await self.service.screen(self.identity, 'dialogs', {'id': item['id']})
        self.assertEqual(detail['dialog']['effective_model'], 'sol')

    async def calendar_event(self):
        item = {'id': 'synthetic_event', 'status': 'confirmed', 'summary': 'Семинар',
            'start': {'date': '2026-09-14'}, 'end': {'date': '2026-09-15'},
            'location': 'Корпус 2', 'description': '<b>Подготовить вопросы</b>'}
        self.client.list_events.return_value = {'items': [item]}
        self.client.get_event = AsyncMock(return_value={**item, 'description': 'Свежая программа встречи',
            'htmlLink': 'https://private.example/', 'attendees': [{'email': 'private@example.com'}]})
        listing, _ = await self.service.screen(self.identity, 'calendar')
        return listing['events'][0]

    async def test_calendar_detail_reads_fresh_bounded_projection_without_event_mutation(self):
        item = await self.calendar_event()
        self.assertNotIn('description', item)
        before = self.path.read_bytes()
        data, _ = await self.service.screen(self.identity, 'calendar', {'id': item['id']})
        self.assertEqual(data['event'], {**item, 'description': 'Свежая программа встречи'})
        self.client.get_event.assert_awaited_once_with('synthetic_event')
        self.assertEqual(self.path.read_bytes(), before)
        self.client.create_event.assert_not_awaited()
        self.client.free_busy.assert_not_awaited()
        self.application.bot.send_message.assert_not_awaited()

    async def test_calendar_detail_handles_deleted_or_unavailable_without_private_error(self):
        item = await self.calendar_event()
        self.client.get_event.return_value = {'id': 'synthetic_event', 'status': 'cancelled'}
        with self.assertRaisesRegex(MiniAppError, '^event_missing$'):
            await self.service.screen(self.identity, 'calendar', {'id': item['id']})
        for error, code in ((GoogleError('private upstream detail', 404), 'event_missing'),
                            (GoogleError('private upstream detail', 500), 'unavailable'),
                            (TimeoutError('private upstream detail'), 'unavailable')):
            self.client.get_event.side_effect = error
            with self.assertRaisesRegex(MiniAppError, '^' + code + '$'):
                await self.service.screen(self.identity, 'calendar', {'id': item['id']})

    async def test_calendar_detail_reference_cannot_cross_account_generation_or_session(self):
        item = await self.calendar_event()
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(replace(self.identity, session_id='B' * 43), 'calendar', {'id': item['id']})
        account = self.gstate.configure_account(self.chat_identity, self.account.email, verified_email=self.account.email)
        self.google = GoogleService(self.client, self.gstate, account,
            send_owner=AsyncMock(), current_owner=lambda: self.owner)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(self.identity, 'calendar', {'id': item['id']})
        self.client.get_event.assert_not_awaited()

    async def test_calendar_detail_discards_result_after_owner_or_account_changes(self):
        item = await self.calendar_event()
        value = self.client.get_event.return_value
        async def change_account(*args):
            self.gstate.configure_account(self.chat_identity, self.account.email, verified_email=self.account.email)
            return value
        self.client.get_event.side_effect = change_account
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(self.identity, 'calendar', {'id': item['id']})
        self.google = GoogleService(self.client, self.gstate, self.gstate.current_account(self.identity),
            send_owner=AsyncMock(), current_owner=lambda: self.owner)
        listing, _ = await self.service.screen(self.identity, 'calendar')
        async def change_owner(*args):
            self.change_owner()
            return value
        self.client.get_event.side_effect = change_owner
        with self.assertRaises(MiniAppError):
            await self.service.screen(self.identity, 'calendar', {'id': listing['events'][0]['id']})

    async def test_local_status_counts_metadata_without_changing_pause_revision_or_database(self):
        with closing(self.connect()) as db, db:
            db.execute("INSERT INTO messages(chat_id,message_id,current_text,received_at) VALUES(202,1,?,?)",
                       ('PRIVATE MESSAGE NOT STATUS', datetime.now(timezone.utc).isoformat()))
            db.execute("INSERT INTO messages(chat_id,message_id,received_at,summarized) VALUES(202,2,?,1)",
                       (datetime.now(timezone.utc).isoformat(),))
        media = Path(self.temp.name) / 'media'
        media.mkdir()
        (media / 'one.mp4').touch()
        (media / 'two.jpg').touch()
        (media / 'directory').mkdir()
        settings, version = await self.service.screen(self.identity, 'settings')
        before = self.path.read_bytes()
        with patch('media_archive.MEDIA_DIR', media), patch.dict('os.environ', {'SECRETARY_VOICE_ENABLED': '1'}):
            data, status_version = await self.service.screen(self.identity, 'status')
        self.assertEqual(status_version, version)
        control_settings = {key: value for key, value in settings.items() if key != 'usage'}
        self.assertEqual({key: data[key] for key in control_settings}, control_settings)
        self.assertEqual(data['status']['database'], 'ready')
        self.assertEqual(data['status']['pending_messages'], 1)
        self.assertEqual(data['status']['media_files'], 2)
        self.assertFalse(data['status']['media_limited'])
        self.assertEqual(data['status']['voice'], 'enabled')
        self.assertEqual(data['status']['owner_ask'], 'enabled')
        self.assertNotIn('PRIVATE', str(data))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.client.mock_calls, [])
        self.summary.assert_not_awaited()
        await self.action('secretary.set_enabled', {'enabled': False}, version)

    async def test_usage_readout_does_not_invalidate_settings_controls(self):
        with patch('usage_meter.usage_summary', return_value={'calls': 1, 'estimated_usd': .001}):
            first, version = await self.service.screen(self.identity, 'settings')
        with patch('usage_meter.usage_summary', return_value={'calls': 2, 'estimated_usd': .002}):
            second, newer = await self.service.screen(self.identity, 'settings')
        self.assertEqual(version, newer)
        self.assertNotEqual(first['usage'], second['usage'])
        await self.action('secretary.set_enabled', {'enabled': False}, version)

    async def test_local_status_does_not_create_missing_database_or_expose_corrupt_data(self):
        missing = Path(self.temp.name) / 'missing.db'
        with patch.object(storage, 'DB_PATH', missing):
            data, _ = await self.service.screen(self.identity, 'status')
        self.assertEqual(data['status']['database'], 'missing')
        self.assertIsNone(data['status']['pending_messages'])
        self.assertFalse(missing.exists())
        missing.write_bytes(b'PRIVATE INVALID DATABASE')
        with patch.object(storage, 'DB_PATH', missing):
            data, _ = await self.service.screen(self.identity, 'status')
        self.assertEqual(data['status']['database'], 'unavailable')
        self.assertNotIn('PRIVATE', str(data))
        self.assertEqual(missing.read_bytes(), b'PRIVATE INVALID DATABASE')

    async def test_local_status_db_owner_is_checked_even_if_configured_owner_is_cached(self):
        storage.set_setting('owner_user_id', '999')
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.service.screen(self.identity, 'status')

    async def test_local_media_count_is_bounded_and_error_state_is_not_a_zero_count(self):
        entries = Mock()
        entries.__enter__ = Mock(return_value=iter([SimpleNamespace(is_file=lambda **kwargs: True)] * 1005))
        entries.__exit__ = Mock(return_value=False)
        with patch('miniapp_service.os.scandir', return_value=entries):
            data, _ = await self.service.screen(self.identity, 'status')
        self.assertEqual(data['status']['media_files'], 1000)
        self.assertTrue(data['status']['media_limited'])
        with patch('miniapp_service.os.scandir', side_effect=PermissionError('PRIVATE PATH')):
            data, _ = await self.service.screen(self.identity, 'status')
        self.assertIsNone(data['status']['media_files'])
        self.assertNotIn('PRIVATE', str(data))

    async def test_journal_read_lists_and_detail_share_saved_results_without_new_work(self):
        import owner_journal
        guard = lambda: True
        summary = owner_journal.begin(101, 'summary', guard=guard)
        owner_journal.ready(101, summary, ['<b>Сводка</b> ' + 'А' * 500], guard=guard)
        owner_journal.finish(101, summary, 'delivered', guard=guard)
        notice = owner_journal.begin(101, 'delete', guard=guard)
        owner_journal.ready(101, notice, ['Сообщение удалено'], guard=guard)
        owner_journal.finish(101, notice, 'uncertain', guard=guard)
        before = self.path.read_bytes()
        summaries, _ = await self.service.screen(self.identity, 'journal', {'scope': 'summaries'})
        notices, _ = await self.service.screen(self.identity, 'journal', {'scope': 'notifications'})
        self.assertEqual(len(summaries['items']), 1)
        self.assertEqual(len(notices['items']), 1)
        item = summaries['items'][0]
        self.assertNotIn('entry_id', item)
        self.assertNotIn('text', item)
        self.assertNotEqual(item['id'], summary)
        self.assertEqual(len(item['preview']), 300)
        self.assertEqual((item['kind'], item['status']), ('summary', 'delivered'))
        detail, _ = await self.service.screen(self.identity, 'journal', {'scope': 'summaries', 'id': item['id']})
        self.assertEqual(detail['item']['text'], 'Сводка ' + 'А' * 500)
        self.assertNotIn('preview', detail['item'])
        self.assertEqual((notices['items'][0]['kind'], notices['items'][0]['status']), ('delete', 'uncertain'))
        self.assertEqual(self.path.read_bytes(), before)
        self.summary.assert_not_awaited()
        self.summary_callback.assert_not_called()
        self.application.bot.send_message.assert_not_awaited()

    async def test_journal_ids_cannot_cross_scope_session_owner_or_retention(self):
        import owner_journal
        key = owner_journal.begin(101, 'summary', guard=lambda: True)
        result, _ = await self.service.screen(self.identity, 'journal', {'scope': 'summaries'})
        item = result['items'][0]
        for identity, scope in ((self.identity, 'notifications'),
                                (replace(self.identity, session_id='B' * 43), 'summaries')):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.service.screen(identity, 'journal', {'scope': scope, 'id': item['id']})
        with closing(self.connect()) as db, db:
            db.execute('UPDATE owner_journal SET created_at=? WHERE entry_id=?',
                       (time.time() - 31 * 86400, key))
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.screen(self.identity, 'journal', {'scope': 'summaries', 'id': item['id']})
        self.change_owner()
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.service.screen(self.identity, 'journal', {'scope': 'summaries'})

    async def test_journal_empty_read_creates_no_schema_and_refuses_bad_scope(self):
        before = self.path.read_bytes()
        result, _ = await self.service.screen(self.identity, 'journal')
        self.assertEqual(result, {'items': [], 'limit': 100, 'retention_days': 30})
        self.assertEqual(self.path.read_bytes(), before)
        with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
            await self.service.screen(self.identity, 'journal', {'scope': 'arbitrary'})


if __name__ == '__main__':
    unittest.main()
