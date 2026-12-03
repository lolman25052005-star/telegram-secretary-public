"""Synthetic real Telegram dispatch, scoped DB and local document results."""
from datetime import datetime, timezone
from contextlib import closing
from dataclasses import asdict
import asyncio
import hashlib
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch
from telegram import Chat, Document, Message, Update, User
import test_dialog_voice as fixture

ns = fixture.runtime_module.DocumentRuntimeMixin._process_document.__globals__


class DocumentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = fixture.DialogVoiceTests.cleanup_runtime
    event = fixture.DialogVoiceTests.event
    replies = fixture.DialogVoiceTests.replies
    notices = fixture.DialogVoiceTests.notices
    emit = fixture.DialogVoiceTests.emit
    settle = fixture.DialogVoiceTests.settle
    until = fixture.DialogVoiceTests.until
    key = fixture.DialogVoiceTests.key
    save_audio = fixture.DialogVoiceTests.save_audio
    voice = fixture.DialogVoiceTests.voice
    attempts = fixture.DialogVoiceTests.attempts

    async def asyncSetUp(self):
        await fixture.DialogVoiceTests.asyncSetUp(self)
        self.archive.side_effect = None
        self.archive.return_value = ('document', 'synthetic-only.txt')
        from file_catalog import FileCatalog
        def catalog():
            store = FileCatalog(lambda: sqlite3.connect(fixture.storage.DB_PATH))
            store.initialize()
            return store
        self.catalog = catalog
        self.parse = AsyncMock(return_value={'text': 'Семинар состоится в пятницу.', 'status': 'ok'})
        for space in (ns, ns['register_attachment'].__globals__):
            binding = patch.dict(space, {'storage': fixture.storage, 'catalog': catalog,
                'archived_bytes': AsyncMock(return_value=b'Synthetic'), 'read_document': self.parse})
            binding.start()
            self.addCleanup(binding.stop)

    def new_runtime(self):
        runtime = fixture.DialogVoiceTests.new_runtime(self)
        runtime.archive_speech = True
        return runtime

    def document(self, number=1, *, owner=False):
        message = Message(number, datetime.now(timezone.utc), Chat(202, 'private'),
            from_user=User(101 if owner else 202, 'Synthetic', is_bot=False), caption='Проверь дату',
            document=Document('file', 'unique', file_name='plan.txt', mime_type='text/plain', file_size=9),
            business_connection_id='connection-a')
        return Update(number, business_message=message)

    async def flush(self):
        await self.until(lambda: not getattr(self.runtime,'_ingress_queues',{})
            and self.runtime.document_jobs == 0
            and all(not state.ingesting for state in self.runtime.conversations.values()))
        self.tick += 7
        for state in self.runtime.conversations.values():
            state.wake.set()
        await self.settle()

    async def test_document_caption_and_excerpt_one_reply_and_duplicate_no_read(self):
        await self.emit(self.document())
        await self.flush()
        self.parse.assert_awaited_once()
        self.dialog_ai.assert_awaited_once()
        request = self.dialog_ai.await_args.args[0]
        self.assertIn('Проверь дату', request.text)
        self.assertIn('Семинар состоится', request.text)
        self.assertEqual(request.mode, 'sol')
        self.assertEqual(len(self.catalog().search(101, 'plan')), 1)
        await self.emit(self.document())
        await self.flush()
        self.parse.assert_awaited_once()

    async def test_owner_document_preserves_author_and_does_not_reply(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        from personalization import PersonalizationStore, PersonalizationError, policy_prompt_data
        from dialog_memory import DialogKey
        binding=patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError,DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data,storage=fixture.storage)
        binding.start();self.addCleanup(binding.stop)
        self.runtime.personalization=PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH),clock=lambda:self.now)
        self.runtime.personalization.configure_reply_timing(101,expected_revision=0,
            changes={'normal_owner_pause_seconds':0})
        await self.emit(self.document(owner=True))
        await self.flush()
        self.parse.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()
        self.assertTrue(any(x.role == 'owner' and 'Семинар' in x.text
                            for x in self.memory.export_snapshot(self.key()).retained))

    async def assert_document_mode(self, mode, *, stealth=False):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        if stealth:
            from personalization import PersonalizationStore, SemanticDecision, PersonalizationError, policy_prompt_data
            from dialog_memory import DialogKey
            # The PTB fixture loads main under temporary module aliases. Bind
            # its cached mixin to these actual policy/key classes as in the
            # personalized-runtime integration suite, without mocking policy.
            active=patch.dict(type(self.runtime)._personal_request.__globals__,
                PersonalizationError=PersonalizationError, DialogKey=DialogKey,
                policy_prompt_data=policy_prompt_data, storage=fixture.storage)
            active.start();self.addCleanup(active.stop)
            store=PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH),
                                       clock=lambda:self.now)
            store.configure_global(101, expected_revision=0, enabled=True,
                                   global_stealth=True, stealth_model=mode, signature_enabled=False)
            self.runtime.personalization=store
            self.dialog_ai.return_value=fixture.analysis(dialog_summary='Синтетическая память',
                semantic_decision=asdict(SemanticDecision()))
        else:
            from dialog_memory import OwnerCommand
            snapshot=self.memory.snapshot(self.key())
            self.assertTrue(self.memory.mutate_dialog(self.key(), OwnerCommand(999,101,101,9000),
                expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision,
                mode=mode))
        await self.emit(self.document())
        await self.until(lambda:not getattr(self.runtime,'_ingress_queues',{})
            and self.runtime.document_jobs==0
            and all(not state.ingesting for state in self.runtime.conversations.values()))
        self.now+=301;self.tick+=301
        for state in self.runtime.conversations.values(): state.wake.set()
        await self.settle()
        self.dialog_ai.assert_awaited_once()
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.mode, 'sol' if mode=='auto' else mode)
        self.assertEqual(request.stealth, stealth)
        self.assertIn('Семинар состоится', request.text)

    async def test_document_normal_explicit_luna_is_preserved(self):
        await self.assert_document_mode('luna')

    async def test_document_stealth_auto_escalates_after_personal_mode_selection(self):
        await self.assert_document_mode('auto', stealth=True)

    async def test_document_stealth_explicit_luna_is_preserved(self):
        await self.assert_document_mode('luna', stealth=True)

    async def test_document_stealth_explicit_sol_is_preserved(self):
        await self.assert_document_mode('sol', stealth=True)

    async def test_document_auto_does_not_clear_explicit_grok_style(self):
        fixture.DialogVoiceTests.timed_grok(self, 'mock')
        await self.emit(self.document());await self.flush()
        self.dialog_ai.assert_awaited_once()
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.mode, 'sol')
        self.assertEqual(request.grok_style, 'mock')

    async def test_identical_miniapp_extraction_while_job_waits_does_not_consume_reply(self):
        entered,release=asyncio.Event(),asyncio.Event()
        result=dict(self.parse.return_value)
        async def parse(*args,**kwargs):
            entered.set();await release.wait();return result
        self.parse.side_effect=parse
        try:
            await self.emit(self.document());await asyncio.wait_for(entered.wait(),5)
            store=self.catalog();item=store.search(101,'plan')[0]
            detail=store.get(101,item['asset_id'])
            extraction={'text':result['text'],'source_revision':detail['source_revision'],'truncated':False}
            digest=hashlib.sha256(b'Synthetic').hexdigest()
            self.assertTrue(store.set_extraction(101,item['asset_id'],extraction,digest))
            self.assertFalse(store.set_extraction(101,item['asset_id'],extraction,digest))
        finally:release.set()
        await self.flush()
        self.parse.assert_awaited_once();self.dialog_ai.assert_awaited_once();self.assertEqual(len(self.replies()),1)
        self.assertIn(result['text'],self.dialog_ai.await_args.args[0].text)
        self.assertEqual(self.catalog().get(101,item['asset_id'])['revision'],1)
        await self.emit(self.document());await self.flush()
        self.parse.assert_awaited_once();self.dialog_ai.assert_awaited_once();self.assertEqual(len(self.replies()),1)

    async def test_changed_source_while_extraction_waits_still_rejects_old_result(self):
        entered,release=asyncio.Event(),asyncio.Event()
        result=dict(self.parse.return_value)
        async def parse(*args,**kwargs):
            entered.set();await release.wait();return result
        self.parse.side_effect=parse
        try:
            await self.emit(self.document());await asyncio.wait_for(entered.wait(),5)
            with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db,db:
                db.execute("UPDATE messages SET current_text='Changed caption' WHERE chat_id=202 AND message_id=1")
        finally:release.set()
        await self.flush()
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])
        item=self.catalog().search(101,'plan')[0]
        self.assertEqual(item['status'],'stale')
        self.assertIsNone(self.catalog().get(101,item['asset_id'])['extracted_text'])

    async def test_unsupported_doc_does_not_claim_content_was_read(self):
        self.parse.return_value = {'text': '', 'status': 'unsupported'}
        await self.emit(self.document())
        await self.flush()
        self.assertIn('Содержимое не прочитано', self.dialog_ai.await_args.args[0].text)

