"""Synthetic exact-name file requests: no network, model calls or real recipients."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import storage
from abuse_limits import AbuseRejected
from catalog_file_runtime import CatalogFileRuntimeMixin, requested_catalog_file
from dialog_memory import DialogKey


REQUEST = 'Пришли мне файл report.pdf из Telegram'
DATA = b'Synthetic attachment bytes'


def asset(**changes):
    value = dict(asset_id=17, owner_id=101, connection_id='connection-a', chat_id=202,
        message_id=7, source_revision=0, revision=0, status='registered', filename='report.pdf',
        mime_type='application/pdf', media_type='document', declared_bytes=len(DATA),
        archived=True, content_sha256=None)
    return {**value, **changes}


def gmail_asset(**changes):
    return dict(source='gmail', message_id='mail_17', attachment_id='attachment_17',
        filename='report.pdf', mime_type='application/pdf', declared_bytes=len(DATA),
        readable=True, inline=False, **changes)


class Runtime(CatalogFileRuntimeMixin):
    def __init__(self):
        self._catalog_connection_epoch = 0
        self._catalog_connection_epochs = {}
        self._verified_ingress = {}
        self._retire = Mock()
        self.allowed = self.personal_current = self.privacy_current = self.grok_current = True
        self.memory = NS(is_current=Mock(return_value=True), remember=Mock(),
                         export_snapshot=Mock(return_value=NS(excluded=False)))
        self.personal = NS(authority={'ordinary_reply': True}, stealth_model='auto')
        self.privacy = NS(stealth=False)
        self._trusted_connection = AsyncMock(return_value=True)
        self._record_assistant = Mock()
        self._private_reply_status_notice = AsyncMock()
        self.item = asset()
        self.store = NS(find_exact=Mock(return_value=[dict(self.item)]), get=Mock(side_effect=lambda *args: dict(self.item)))
        self.google = None

    def _catalog_store(self): return self.store
    def connection_epoch(self, connection_id): return self._catalog_connection_epochs.get(connection_id,0)
    def _invalidate(self, state): self.allowed=False
    def _catalog_google(self, context): return self.google
    def _allowed(self, state, version):
        return self.allowed and state.version == version and storage.get_setting('owner_user_id') == str(state.owner_id)
    def _personal_policy(self, snapshot): return self.personal
    def _personal_current(self, personal): return self.personal_current
    def _privacy_snapshot(self, snapshot): return self.privacy
    def _privacy_current(self, privacy, snapshot): return self.privacy_current
    def _actual_stealth(self, privacy, personal): return privacy.stealth
    def _grok_lease_current(self, state, lease): return self.grok_current
    def _dialog_key(self, state): return DialogKey(state.owner_id, *state.key)
    def _abuse_reason(self, error): return 'abuse_limit'


class CatalogRequestTests(unittest.TestCase):
    def test_explicit_exact_name_and_known_source_are_parsed(self):
        cases = [(REQUEST, 'telegram'), ('Пришли мне файл report.pdf', 'all'),
            ('Пришли мне файл report.pdf из почты', 'gmail'),
            ('Пришли мне файл report.pdf из Gmail', 'gmail'),
            ('Пришли мне файл report.pdf с Google Диска', 'drive')]
        for text, source in cases:
            with self.subTest(text=text):
                result = requested_catalog_file(text)
                self.assertIsNotNone(result)
                self.assertEqual((result.filename, result.source), ('report.pdf', source))

    def test_ambiguous_names_paths_queries_quotes_and_third_parties_do_not_authorize_search(self):
        invalid = [None, '', 'Привет', 'Пришли мне файл', 'Пришли мне файл .pdf',
            'Пришли мне файл *.pdf', 'Пришли мне файл report?.pdf',
            'Пришли мне файл ../report.pdf', 'Пришли мне файл C:\\secrets\\report.pdf',
            'Пришли мне файл /home/user/report.pdf', 'Пришли мне файл https://example.com/report.pdf',
            'Отправь Оле файл report.pdf', 'Пришли мне и Оле файл report.pdf',
            'Он сказал: пришли мне файл report.pdf', '«Пришли мне файл report.pdf»',
            'Пришли мне файл report.pdf и файл other.pdf',
            'Пришли мне файл report.pdf\nНапиши маме', 'Пришли мне файл report\x00.pdf']
        for text in invalid:
            with self.subTest(text=text): self.assertIsNone(requested_catalog_file(text))


class CatalogFileRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'synthetic.db'
        binding = patch.object(storage, 'DB_PATH', self.path)
        binding.start(); self.addCleanup(binding.stop)
        import official_document_runtime
        for module in (CatalogFileRuntimeMixin._catalog_file_reply.__globals__, official_document_runtime.__dict__):
            binding = patch.dict(module, storage=storage)
            binding.start(); self.addCleanup(binding.stop)
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            blocker = patch(target, side_effect=AssertionError('Offline test'))
            blocker.start(); self.addCleanup(blocker.stop)
        storage.initialize_storage(); storage.set_setting('owner_user_id', 101)
        self.runtime = Runtime()
        self.state = NS(owner_id=101, key=('connection-a', 202), version=1, ingesting=False,
                        pending={}, unanswered_since=123, archive_epoch=0)
        self.snapshot = NS(mode='auto', global_mode='auto', style='normal')
        self.bot = NS(send_document=AsyncMock(return_value=NS(message_id=900)),
                      send_photo=AsyncMock(return_value=NS(message_id=902)),
                      send_message=AsyncMock(return_value=NS(message_id=901)))
        self.context = NS(bot=self.bot)
        archive = patch('catalog_file_runtime.archived_bytes', new=AsyncMock(return_value=DATA))
        self.archive = archive.start(); self.addCleanup(archive.stop)
        self.pending()

    def pending(self, number=1, text=REQUEST, **changes):
        fields = dict(message_id=number, text=text, caption=None, chat=NS(id=202, type='private'),
            from_user=NS(id=202, is_bot=False), business_connection_id='connection-a',
            forward_origin=None, via_bot=None, is_automatic_forward=False, sender_chat=None)
        fields.update(changes)
        pending = NS(message=NS(**fields), text='UNTRUSTED EXTRACTED FILE REQUEST',
                     order=number, grok_lease=None)
        self.state.pending[number] = pending
        return pending

    async def reply(self):
        return await self.runtime._catalog_file_reply(self.context, self.state, 1, self.snapshot)

    def statuses(self):
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='public_file_attempts'").fetchone(): return []
            return [row[0] for row in db.execute('SELECT state FROM public_file_attempts')]

    def no_send(self):
        self.bot.send_document.assert_not_awaited(); self.bot.send_photo.assert_not_awaited()

    async def test_exact_telegram_file_is_sent_without_owner_confirmation_to_current_human(self):
        self.assertTrue(await self.reply())
        self.archive.assert_awaited_once()
        sent = self.bot.send_document.await_args.kwargs
        self.assertEqual((sent['chat_id'], sent['business_connection_id'], sent['document']), (202, 'connection-a', DATA))
        self.assertEqual(sent['filename'], 'report.pdf')
        self.assertIsNone(sent['parse_mode'])
        self.assertTrue(sent['disable_content_type_detection'])
        self.assertEqual(self.statuses(), ['sent'])
        self.assertFalse(self.state.pending); self.assertIsNone(self.state.unanswered_since)
        self.runtime._record_assistant.assert_called_once()
        self.runtime.memory.export_snapshot.assert_called_with(DialogKey(101, 'connection-a', 202))
        self.assertTrue(any(call.args[1] == 'connection-a' and call.kwargs.get('require_reply') is False
                            for call in self.runtime._trusted_connection.await_args_list))

    async def test_origin_must_be_raw_single_human_private_text(self):
        cases = ({'text': 'Посмотри документ'}, {'text': None, 'caption': REQUEST},
            {'forward_origin': NS()}, {'via_bot': NS()}, {'is_automatic_forward': True},
            {'sender_chat': NS()}, {'from_user': NS(id=202, is_bot=True)},
            {'from_user': NS(id=303, is_bot=False)}, {'from_user': NS(id=101, is_bot=False)},
            {'chat': NS(id=303, type='private')}, {'chat': NS(id=202, type='group')},
            {'business_connection_id': 'other'}, {'document': NS()}, {'photo': [NS()]},
            {'video': NS()}, {'video_note': NS()}, {'audio': NS()}, {'voice': NS()})
        for fields in cases:
            self.pending(**fields)
            with self.subTest(fields=fields): self.assertFalse(await self.reply())
        self.runtime.store.find_exact.assert_not_called(); self.archive.assert_not_awaited(); self.no_send()

    async def test_mixed_message_burst_preserves_both_for_ordinary_processing(self):
        self.pending(2, text='Ещё один важный вопрос')
        self.assertFalse(await self.reply()); self.assertEqual(len(self.state.pending), 2)
        self.runtime.store.find_exact.assert_not_called(); self.no_send()

    async def test_explicit_and_inherited_luna_allow_deterministic_send(self):
        self.snapshot.mode='luna'; self.assertTrue(await self.reply())
        self.pending(2)
        self.snapshot.mode='auto'; self.snapshot.global_mode='luna'; self.assertTrue(await self.reply())
        self.pending(3)
        self.snapshot.global_mode='auto'; self.runtime.privacy.stealth=True
        self.runtime.personal.stealth_model='luna'; self.assertTrue(await self.reply())
        self.assertEqual(self.bot.send_document.await_count,3)
        self.assertEqual(self.snapshot.global_mode,'auto')
        self.assertEqual(self.runtime.personal.stealth_model,'luna')

    async def test_disabled_reply_authority_never_searches(self):
        self.runtime.privacy.stealth=False; self.runtime.personal.authority['ordinary_reply']=False
        self.assertFalse(await self.reply())
        self.runtime.store.find_exact.assert_not_called(); self.no_send()

    async def test_revocation_before_lookup_prevents_archive_and_sends(self):
        for field in ('allowed', 'personal_current', 'privacy_current', 'grok_current', 'memory', 'owner'):
            with self.subTest(field=field):
                storage.set_setting('owner_user_id', 101); self.runtime=Runtime(); self.pending()
                if field=='memory': self.runtime.memory.is_current.return_value=False
                elif field=='owner': storage.set_setting('owner_user_id', 999)
                else: setattr(self.runtime, field, False)
                self.assertTrue(await self.reply())
                self.runtime.store.find_exact.assert_not_called()
        self.archive.assert_not_awaited(); self.no_send()

    async def test_missing_and_ambiguous_results_never_list_private_filenames(self):
        for number, items in ((1, []), (2, [asset(filename='SECRET_A.pdf'), asset(asset_id=18, filename='SECRET_B.pdf')])):
            self.pending(number); self.runtime.store.find_exact.return_value=items
            self.assertTrue(await self.reply())
            text = self.bot.send_message.await_args.kwargs['text']
            self.assertNotIn('SECRET_', text); self.assertNotIn('connection-a', text)
            self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'], 202)
        self.archive.assert_not_awaited(); self.no_send()

    async def test_archive_error_is_fixed_notice_not_private_exception_or_file(self):
        self.archive.side_effect=RuntimeError('PRIVATE_PATH_OR_SOURCE_DETAIL')
        self.assertTrue(await self.reply())
        self.no_send()
        self.assertNotIn('PRIVATE_', str(self.bot.send_message.await_args_list))
        self.pending(); self.assertTrue(await self.reply()); self.archive.assert_awaited_once()

    async def test_current_controls_revoked_during_read_cancel_without_attachment(self):
        for number, field in enumerate(('allowed', 'personal_current', 'privacy_current', 'grok_current', 'memory'), 1):
            with self.subTest(field=field):
                self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
                async def changed(item):
                    if field=='memory': self.runtime.memory.is_current.return_value=False
                    else: setattr(self.runtime, field, False)
                    return DATA
                self.archive.side_effect=changed
                self.assertTrue(await self.reply()); self.no_send()
                self.assertEqual(self.statuses()[-1], 'cancelled')
                self.assertFalse(self.state.pending)

    async def test_source_deleted_or_revised_during_read_cannot_send_old_bytes(self):
        for number, change in enumerate(({'status': 'deleted'}, {'source_revision': 1}), 1):
            self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
            async def changed(item): self.runtime.item.update(change); return DATA
            self.archive.side_effect=changed
            self.assertTrue(await self.reply()); self.no_send()

    async def test_excluded_source_dialogue_never_reads_original_attachment(self):
        self.runtime.memory.export_snapshot.return_value=NS(excluded=True)
        self.assertTrue(await self.reply()); self.archive.assert_not_awaited(); self.no_send()

    async def test_source_connection_revocation_during_read_blocks_send(self):
        source_enabled=True
        async def trust(context, connection, **kwargs):
            return connection!='connection-a' or source_enabled
        async def changed(item):
            nonlocal source_enabled
            source_enabled=False
            return DATA
        self.runtime._trusted_connection.side_effect=trust; self.archive.side_effect=changed
        self.assertTrue(await self.reply()); self.no_send()

    async def test_source_connection_revoked_during_photo_validation_cancels_delivery(self):
        source_enabled=True
        async def trust(context, connection, **kwargs):
            return connection!='connection-a' or source_enabled
        async def decode(data):
            nonlocal source_enabled
            source_enabled=False
            return 'photo'
        self.runtime._trusted_connection.side_effect=trust
        with patch('file_delivery.delivery_kind', side_effect=decode):
            self.assertTrue(await self.reply())
        self.no_send(); self.assertEqual(self.statuses(), ['cancelled'])

    async def test_source_connection_event_during_final_recipient_lookup_cancels_file(self):
        from business_runtime import BusinessRuntime
        # The same scoped source connection changes while a send is being prepared.
        self.runtime.conversations = {self.state.key: self.state}
        target_checks = 0
        async def trust(context, connection, **kwargs):
            nonlocal target_checks
            if connection == self.state.key[0]:
                target_checks += 1
                if target_checks == 2:
                    BusinessRuntime.connection_changed(self.runtime, NS(id='connection-a', user=NS(id=101)))
            return True
        self.runtime._trusted_connection.side_effect = trust
        self.assertTrue(await self.reply())
        self.assertEqual(target_checks, 2)
        self.no_send(); self.assertEqual(self.statuses(), ['cancelled'])

    async def test_source_connection_event_at_scheduled_send_boundary_cancels_file(self):
        from business_runtime import BusinessRuntime
        self.runtime.conversations = {self.state.key: self.state}
        original = asyncio.wait_for
        async def schedule(coroutine, timeout):
            if timeout == 35:
                BusinessRuntime.connection_changed(self.runtime, NS(id='connection-a', user=NS(id=101)))
            return await original(coroutine, timeout)
        with patch('catalog_file_runtime.asyncio.wait_for', side_effect=schedule):
            self.assertTrue(await self.reply())
        self.no_send(); self.assertNotEqual(self.statuses(), ['sent'])

    async def test_changed_digest_or_size_never_delivers_substituted_bytes(self):
        import hashlib
        for number, metadata in enumerate(({'declared_bytes':len(DATA)+1},
                {'content_sha256':hashlib.sha256(b'Synthetic other original').hexdigest()}), 1):
            self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
            self.runtime.item.update(metadata)
            self.runtime.store.find_exact.return_value=[dict(self.runtime.item)]
            self.assertTrue(await self.reply()); self.no_send()

    async def test_new_message_and_same_id_edit_are_preserved(self):
        for incoming, number in ((10, 10), (20, 21)):
            self.runtime=Runtime(); self.state.pending.clear(); self.state.version=1; self.pending(incoming)
            async def changed(item):
                self.pending(number, text='Новый текущий вопрос'); self.state.version+=1
                return DATA
            self.archive.side_effect=changed
            self.assertTrue(await self.reply()); self.no_send()
            self.assertEqual(list(self.state.pending), [number])
            self.assertEqual(self.state.pending[number].message.text, 'Новый текущий вопрос')

    async def test_owner_pause_at_scheduled_send_boundary_prevents_file(self):
        original=asyncio.wait_for
        async def schedule(coroutine, timeout):
            if timeout==35: self.runtime.allowed=False
            return await original(coroutine, timeout)
        with patch('catalog_file_runtime.asyncio.wait_for', side_effect=schedule):
            self.assertTrue(await self.reply())
        self.no_send(); self.assertNotEqual(self.statuses(), ['sent'])

    async def test_shared_work_admission_precedes_source_search_and_bytes(self):
        with patch('catalog_file_runtime.admit_work', side_effect=AbuseRejected('abuse_rate_limit')):
            self.assertTrue(await self.reply())
        self.runtime.store.find_exact.assert_not_called(); self.archive.assert_not_awaited(); self.no_send()
        self.runtime._private_reply_status_notice.assert_awaited_once()

    async def test_uncertain_send_is_not_retried_or_recorded_as_delivered(self):
        self.bot.send_document.side_effect=TimeoutError('Uncertain synthetic delivery')
        self.assertTrue(await self.reply()); self.assertEqual(self.statuses(), ['uncertain'])
        self.runtime._record_assistant.assert_not_called(); self.runtime.memory.remember.assert_not_called()
        self.pending(); self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.archive.assert_awaited_once()

    async def test_cancellation_during_send_reserves_uncertain_outcome(self):
        begun=asyncio.Event()
        async def send(**kwargs): begun.set(); await asyncio.Event().wait()
        self.bot.send_document.side_effect=send
        task=asyncio.create_task(self.reply()); await asyncio.wait_for(begun.wait(), 2); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(self.statuses(), ['uncertain'])
        self.pending(); self.assertTrue(await self.reply()); self.bot.send_document.assert_awaited_once()

    async def test_shared_daily_attempt_cap_stops_eleventh_file(self):
        for number in range(1, 12):
            self.pending(number); self.assertTrue(await self.reply())
        self.assertEqual(self.archive.await_count, 10)
        self.assertEqual(self.bot.send_document.await_count, 10)
        self.assertEqual(self.statuses(), ['sent']*10)
        self.runtime._private_reply_status_notice.assert_awaited_once()

    def google_source(self):
        self.runtime.google=NS(account=NS(owner_id=101, generation=3), _guard=Mock(), client=NS())
        source=NS(find_exact=AsyncMock(return_value={'items': [gmail_asset()], 'complete': True}),
                  read=AsyncMock(return_value=DATA))
        active=patch('catalog_file_runtime.GoogleFileSource', return_value=source)
        active.start(); self.addCleanup(active.stop)
        return source

    async def test_exact_gmail_request_waits_for_owner_without_private_lookup(self):
        source=self.google_source(); self.pending(text='Пришли мне файл report.pdf из Gmail')
        self.assertTrue(await self.reply()); self.no_send()
        source.find_exact.assert_not_awaited(); source.read.assert_not_awaited()
        self.runtime.store.find_exact.assert_not_called(); self.archive.assert_not_awaited()
        self.assertIn('подтверд',self.bot.send_message.await_args.kwargs['text'])

    async def test_gmail_ambiguity_or_outage_does_not_revoke_authorized_same_chat_file(self):
        source=self.google_source(); source.find_exact.side_effect=RuntimeError('PRIVATE_MAIL_FAILURE')
        self.pending(text='Пришли мне файл report.pdf')
        self.assertTrue(await self.reply())
        source.find_exact.assert_not_awaited(); source.read.assert_not_awaited()
        self.archive.assert_awaited_once(); self.bot.send_document.assert_awaited_once()
        self.assertNotIn('PRIVATE_MAIL_FAILURE',str(self.bot.send_message.await_args_list))

    async def test_telegram_choice_is_independent_of_private_google_generation(self):
        source=self.google_source(); self.pending(text='Пришли мне файл report.pdf')
        async def read(item): self.runtime.google.account.generation+=1; return DATA
        self.archive.side_effect=read
        self.assertTrue(await self.reply())
        source.find_exact.assert_not_awaited(); self.bot.send_document.assert_awaited_once()

    async def test_new_google_connection_during_scoped_telegram_read_does_not_cancel(self):
        self.pending(text='Пришли мне файл report.pdf')
        async def read(item):
            self.runtime.google=NS(account=NS(owner_id=101,generation=3),_guard=Mock(),client=NS())
            return DATA
        self.archive.side_effect=read
        self.assertTrue(await self.reply()); self.bot.send_document.assert_awaited_once()

    async def test_google_wrong_owner_never_searches_or_downloads(self):
        source=self.google_source(); self.runtime.google.account.owner_id=999
        self.pending(text='Пришли мне файл report.pdf из Gmail')
        self.assertTrue(await self.reply()); self.no_send()
        source.find_exact.assert_not_awaited(); source.read.assert_not_awaited()

    async def test_drive_request_remains_owner_confirmation_only_and_never_queries_mail(self):
        source=self.google_source(); self.pending(text='Пришли мне файл report.pdf с Google Диска')
        self.assertTrue(await self.reply()); self.no_send()
        self.runtime.store.find_exact.assert_not_called(); source.find_exact.assert_not_awaited()
        source.read.assert_not_awaited(); self.archive.assert_not_awaited()
        self.assertIn('подтверд', self.bot.send_message.await_args.kwargs['text'].lower())


import test_dialog_business as fixture


class CatalogFileDispatchTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime=fixture.DialogBusinessTests.cleanup_runtime
    new_runtime=fixture.DialogBusinessTests.new_runtime
    emit=fixture.DialogBusinessTests.emit
    event=fixture.DialogBusinessTests.event
    settle=fixture.DialogBusinessTests.settle
    wait_until=fixture.DialogBusinessTests.wait_until
    key=fixture.DialogBusinessTests.key
    intake=fixture.DialogBusinessTests.intake
    advance=fixture.DialogBusinessTests.advance
    flush=fixture.DialogBusinessTests.flush
    change=fixture.DialogBusinessTests.change

    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        # main was imported inside the PTB fixture's temporary sys.modules map.
        # Full discovery can import a second module object under the same name:
        # bind the globals ACTUALLY captured by this runtime, not that later alias.
        runtime_globals = type(self.runtime)._catalog_file_reply.__globals__
        for module in (runtime_globals, runtime_globals['_claim'].__globals__,
                       runtime_globals['_finish'].__globals__):
            active=patch.dict(module, storage=fixture.storage)
            active.start(); self.addCleanup(active.stop)
        self.bot.send_document=AsyncMock(return_value=NS(message_id=900))
        self.memory.ensure_dialog(self.key(), 'Synthetic recipient')
        self.memory.ensure_dialog(self.key(303), 'Synthetic source')
        self.change(mode='sol')
        self.item=asset(connection_id='connection-a')
        self.store=NS(find_exact=Mock(return_value=[dict(self.item)]), get=Mock(side_effect=lambda *args: dict(self.item)))
        self.runtime._catalog_store=lambda: self.store
        self.runtime._catalog_google=lambda context: None
        self.archive_bytes=AsyncMock(return_value=DATA)
        active=patch.dict(runtime_globals, archived_bytes=self.archive_bytes)
        active.start(); self.addCleanup(active.stop)

    async def test_business_dispatch_sends_exact_catalog_file_without_ai_or_owner_notice(self):
        await self.emit(self.event(text=REQUEST)); await self.flush()
        self.archive_bytes.assert_awaited_once(); self.bot.send_document.assert_awaited_once()
        self.dialog_ai.assert_not_awaited(); self.analyze.assert_not_called()
        sent=self.bot.send_document.await_args.kwargs
        self.assertEqual((sent['chat_id'], sent['business_connection_id'], sent['document']),
                         (202, 'connection-a', DATA))
        self.assertTrue(any(entry.message_id==900 and entry.role=='assistant'
                            for entry in self.memory.snapshot(self.key()).retained))

    async def test_owner_intervention_during_archive_read_prevents_actual_dispatch(self):
        started=asyncio.Event(); release=asyncio.Event()
        async def read(item): started.set(); await release.wait(); return DATA
        self.archive_bytes.side_effect=read
        await self.emit(self.event(text=REQUEST)); await self.intake(); self.advance()
        await self.wait_until(started.is_set)
        await self.emit(self.event(2, 'Я сам отвечу', owner=True))
        release.set(); await self.settle()
        self.bot.send_document.assert_not_awaited(); self.dialog_ai.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
