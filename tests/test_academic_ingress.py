"""First new Telegram message survives a pending academic access invalidation."""
from pathlib import Path
import unittest
import sqlite3
from unittest.mock import Mock, patch

from academic_collection import AcademicCollectionStore
from academic_integration import build_academic_context, MemoryPreparation, prepare_academic_memory
from personalization import PersonalizationStore
from test_academic_collection import SOURCE, DEST, RULE
import test_dialog_business as fixture


class AcademicIngressTests(unittest.IsolatedAsyncioTestCase):
    new_runtime = fixture.DialogBusinessTests.new_runtime
    cleanup_runtime = fixture.DialogBusinessTests.cleanup_runtime
    event = fixture.DialogBusinessTests.event
    emit = fixture.DialogBusinessTests.emit
    settle = fixture.DialogBusinessTests.settle
    replies = fixture.DialogBusinessTests.replies
    notices = fixture.DialogBusinessTests.notices
    intake = fixture.DialogBusinessTests.intake
    advance = fixture.DialogBusinessTests.advance
    flush = fixture.DialogBusinessTests.flush
    key = fixture.DialogBusinessTests.key
    wait_until = fixture.DialogBusinessTests.wait_until

    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        self.store = AcademicCollectionStore(Path(fixture.storage.DB_PATH).with_name('academic-ingress.sqlite'),
            owner_id=101, owner_guard=lambda:True, private_guard=lambda _:True)
        self.store.configure(SOURCE,title='Учебные объявления',destination_id=DEST,
                             enabled=True,rule=RULE,publishers=[900])
        self.runtime.academic_prepare = lambda key: prepare_academic_memory(self.store, self.memory, key)
        self.runtime.academic_retrieval = lambda snapshot, text: build_academic_context(snapshot, text, self.memory, lambda:True)
        binding = patch('academic_integration.configured_store',return_value=self.store)
        binding.start()
        self.addCleanup(binding.stop)

    def scope_changed(self):
        self.store.grant(self.key(), source_ids=[SOURCE], groups=['701-151'], courses=['3'],
                         expected_revision=self.store.status()['revision'])
        self.assertIsNotNone(self.store.pending_memory(self.key()))

    async def test_reset_before_capture_preserves_first_new_message_only(self):
        old='Старое сообщение, которое теперь недоступно'
        fresh='Первый новый вопрос про расписание?'
        await self.emit(self.event(101,old))
        await self.intake()
        self.assertIn(101,self.runtime.conversations[('connection-a',202)].pending)
        drafts = PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH))
        drafts.configure_global(101,expected_revision=0,enabled=True)
        policy = drafts.snapshot(self.key())
        draft = drafts.begin_draft(self.key(),'old-pending-academic',expected_revision=policy.revision,
                                   expected_context_epoch=policy.context_epoch,body='Старый черновик до пересмотра доступа')
        self.assertEqual(drafts.draft_status(draft), 'current')
        self.scope_changed()
        await self.emit(self.event(102,fresh))
        await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        request = self.dialog_ai.await_args.args[0]
        self.assertIn(fresh,request.text)
        self.assertNotIn(old,request.text)
        self.assertNotIn(old,str(request.history))
        self.assertNotEqual(drafts.draft_status(draft), 'current')
        self.assertEqual(len(self.replies()),1)
        self.assertIsNone(self.store.pending_memory(self.key()))
        self.assertNotIn(old, [entry.text for entry in self.memory.snapshot(self.key()).recent])

    async def test_failed_cleanup_blocks_capture_and_waits_for_a_genuinely_new_event(self):
        self.memory.ensure_dialog(self.key(),'Синтетический диалог')
        self.scope_changed()
        denied = self.event(201,'Сообщение при незавершённой очистке?')
        with patch.object(self.memory,'invalidate_academic_memory',return_value=False):
            await self.emit(denied)
            await self.flush()
        self.assertEqual(len(self.replies()),0)
        self.assertIsNotNone(self.store.pending_memory(self.key()))
        self.assertIsNone(fixture.storage.get_message(202,201))
        await self.emit(denied)
        await self.flush()
        self.assertEqual(len(self.replies()),0)
        await self.emit(self.event(202,'Следующий новый вопрос?'))
        await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertEqual(self.dialog_ai.await_count,1)

    async def test_operator_can_clear_marker_without_rearming_previous_buffer(self):
        old = 'Старый буфер с отозванными данными?'
        await self.emit(self.event(101,old))
        await self.intake()
        self.scope_changed()
        self.assertIs(prepare_academic_memory(self.store,self.memory,self.key()),MemoryPreparation.CLEARED)
        await self.emit(self.event(102,'Свежая реплика после изменения доступа?'))
        await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertNotIn(old,self.dialog_ai.await_args.args[0].text)
        self.assertEqual(len(self.replies()),1)

    async def test_access_change_during_generation_prevents_delivery(self):
        self.memory.ensure_dialog(self.key(),'Синтетический диалог')
        self.scope_changed()
        def revoke(_request):
            self.store.grant(self.key(),source_ids=[],groups=[],courses=[],expected_revision=self.store.status()['revision'])
            return fixture.analysis(dialog_summary='Старый ответ после отзыва доступа')
        self.dialog_ai.side_effect = revoke
        await self.emit(self.event(103,'Что было объявлено группе?'))
        await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertEqual(self.replies(),[])

    def test_compare_and_swap_must_ack_exact_epoch_before_readmission(self):
        store, dialogs = Mock(), Mock()
        store.pending_memory.return_value=8
        store.ack_memory.return_value=False
        dialogs.export_snapshot.return_value=None
        with patch('academic_category.category_scope',return_value=((), 'empty')):
            self.assertIs(prepare_academic_memory(store,dialogs,self.key(),directory=Mock()), MemoryPreparation.BLOCKED)
        store.ack_memory.assert_called_once_with(self.key(),8)

