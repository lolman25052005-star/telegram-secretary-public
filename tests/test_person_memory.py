"""Synthetic local archives and mocked Business sends; no real conversations."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
from archive_history import HumanChatMapping, import_telegram_desktop
from dialog_memory import DialogStore, DialogKey, OwnerCommand
from person_memory import PersonEvidence, build_person_memory


class PersonMemoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'synthetic.sqlite'
        changed = patch.object(storage, 'DB_PATH', self.path)
        changed.start(); self.addCleanup(changed.stop)
        storage.initialize_storage(); storage.set_setting('owner_user_id', 101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.key = DialogKey(101, 'connection-a', 202)
        self.memory = DialogStore()
        self.memory.ensure_dialog(self.key, 'Synthetic')
        self.allowed = self.source_enabled = True

    def imported(self, records):
        messages = [dict(id=number, type='message', date='2026-09-01T12:00:00',
            from_id='user'+str(sender), text=text) for number, sender, text in records]
        raw = json.dumps(dict(type='personal_chat', id=202, messages=messages)).encode()
        return import_telegram_desktop(raw, owner_id=101,
            mappings=(HumanChatMapping(101,202,'connection-a',True),), connect=self.connect,
            owner_guard=lambda:self.allowed)

    def evidence(self, query='', **kwargs):
        return build_person_memory(self.memory.snapshot(self.key), query, connect=self.connect,
            owner_guard=lambda:self.allowed, source_guard=lambda:self.source_enabled, **kwargs)

    def live(self, number, text, *, sender=202, chat=202, connection='connection-a'):
        storage.save_message(connection, chat, number, sender, 'Synthetic', None, text, None, None)

    def test_full_cursor_beyond800_keeps_old_relevant_evidence_without_claiming_telegram_complete(self):
        self.imported([(1,202,'Подготовка ОСОБОГО проекта начинается в сентябре.')]
            + [(number,202,'Другой синтетический текст') for number in range(2,1202)])
        evidence = self.evidence('особого проекта')
        data = json.loads(evidence.rendered)
        self.assertTrue(evidence.current())
        self.assertEqual(data['scanned_records'],1201)
        self.assertEqual(data['scan'],'all_eligible_locally_stored_text')
        self.assertEqual(data['quotes'][0]['message_id'],1)
        self.assertIn('ОСОБОГО',data['quotes'][0]['quote'])
        self.assertLessEqual(len(evidence.rendered),3000)
        self.assertTrue(data['historical_unverified'])
        self.assertEqual(data['quotes'][0]['date'],'2026-09-01T12:00:00')
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM imported_chat_text').fetchone()[0],1201)

    def test_owner_assistant_foreign_chats_and_connections_never_become_person_profile(self):
        self.imported([(1,101,'OWNER_UNKNOWN_PRIVATE'),(2,202,'Own direct quote')])
        self.live(3,'ANOTHER_PERSON_PRIVATE',chat=303,sender=303)
        self.live(4,'OTHER_CONNECTION_PRIVATE',connection='connection-b')
        self.live(5,'OWNER_SPEECH_PRIVATE',sender=101)
        result = self.evidence().rendered
        self.assertIn('Own direct quote',result)
        self.assertNotIn('PRIVATE',result)
        self.assertEqual(json.loads(result)['scanned_records'],1)

    def test_live_edit_and_delete_shadow_import_and_revoke_used_quote(self):
        self.imported([(1,202,'Imported old version')])
        evidence = self.evidence()
        self.live(1,'Live replacement')
        self.assertFalse(evidence.current())
        evidence = self.evidence()
        self.assertIn('Live replacement',evidence.rendered)
        self.assertNotIn('Imported old',evidence.rendered)
        storage.mark_deleted(202,1)
        self.assertFalse(evidence.current())
        self.assertEqual(self.evidence().rendered,'')

    def test_source_date_or_text_hash_change_revokes_and_no_cross_owner_reads(self):
        self.imported([(1,202,'Synthetic quote')])
        evidence = self.evidence()
        with closing(self.connect()) as db, db:
            db.execute("UPDATE imported_chat_text SET sent_at='2026-09-02T12:00:00'")
        self.assertFalse(evidence.current())
        evidence = self.evidence()
        snapshot = self.memory.snapshot(self.key)
        storage.set_setting('owner_user_id',999)
        self.assertFalse(evidence.current())
        self.assertEqual(build_person_memory(snapshot,'',connect=self.connect,
            owner_guard=lambda:True).rendered,'')

    def test_disabled_source_or_owner_guard_invalidates_existing_lease(self):
        self.live(1,'Direct quote')
        evidence = self.evidence()
        self.source_enabled = False
        self.assertFalse(evidence.current()); self.assertEqual(self.evidence().rendered,'')
        self.source_enabled = True
        self.assertTrue(evidence.current())
        self.allowed = False
        self.assertFalse(evidence.current()); self.assertEqual(self.evidence().rendered,'')

    def test_exclusion_and_clear_keep_archive_but_remove_automatic_profile(self):
        self.imported([(1,202,'Archive before clear')])
        self.live(2,'Live before clear')
        evidence = self.evidence()
        snapshot = self.memory.snapshot(self.key)
        self.assertTrue(self.memory.mutate_dialog(self.key,OwnerCommand(999,101,101,501),
            expected_revision=snapshot.revision,expected_global_revision=snapshot.global_revision,
            clear_memory=True))
        self.assertFalse(evidence.current()); self.assertEqual(self.evidence().rendered,'')
        self.live(3,'Only new permitted quote')
        evidence = self.evidence()
        self.assertIn('Only new permitted',evidence.rendered)
        self.assertNotIn('before clear',evidence.rendered)
        with closing(self.connect()) as db, db:
            db.execute('UPDATE dialog_memory SET excluded=1')
        self.assertFalse(evidence.current()); self.assertEqual(self.evidence().rendered,'')
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM imported_chat_text').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],2)

    def test_incomplete_scan_and_missing_optional_schema_return_empty(self):
        self.live(1,'One quote')
        ticks = iter((0.0,1.0,2.0,3.0))
        result = self.evidence(seconds=.1,monotonic=lambda:next(ticks))
        self.assertEqual(result,PersonEvidence())
        result = build_person_memory(self.memory.snapshot(self.key),'',
            connect=lambda:sqlite3.connect(':memory:'),owner_guard=lambda:True)
        self.assertEqual(result,PersonEvidence())

    def test_selected_message_excerpt_is_explicit_and_full_body_hash_protected(self):
        self.live(1,'Long prose. '*1500+'UNIQUE_MARKER actual historical statement')
        evidence = self.evidence('unique_marker')
        quote = json.loads(evidence.rendered)['quotes'][0]
        self.assertGreater(quote['quote_start'],0)
        self.assertIn('UNIQUE_MARKER',quote['quote'])
        with closing(self.connect()) as db, db:
            db.execute("UPDATE messages SET current_text='Changed unquoted prefix. '||current_text")
        self.assertFalse(evidence.current())


import test_dialog_business as fixture


class PersonMemoryRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.DialogBusinessTests.asyncSetUp
    new_runtime = fixture.DialogBusinessTests.new_runtime
    deleted_event = fixture.DialogBusinessTests.deleted_event
    emit = fixture.DialogBusinessTests.emit
    settle = fixture.DialogBusinessTests.settle
    replies = fixture.DialogBusinessTests.replies
    notices = fixture.DialogBusinessTests.notices
    cleanup_runtime = fixture.DialogBusinessTests.cleanup_runtime
    wait_until = fixture.DialogBusinessTests.wait_until
    event = fixture.DialogBusinessTests.event
    key = fixture.DialogBusinessTests.key
    intake = fixture.DialogBusinessTests.intake
    advance = fixture.DialogBusinessTests.advance
    flush = fixture.DialogBusinessTests.flush

    async def test_profile_reaches_request_and_is_not_saved_as_dialog_summary(self):
        self.runtime.person_retrieval=lambda *_:PersonEvidence('{"kind":"extractive_direct_history","quotes":[]}',lambda:True)
        await self.emit(self.event()); await self.flush()
        request=self.dialog_ai.await_args.args[0]
        self.assertIn('extractive_direct_history',request.person_profile)
        self.assertEqual(len(self.replies()),1)
        self.assertNotIn('extractive_direct_history',self.memory.snapshot(self.key()).summary)

    async def test_invalidated_during_model_never_sends(self):
        permitted=[True]
        self.runtime.person_retrieval=lambda *_:PersonEvidence('{"quotes":[]}',lambda:permitted[0])
        async def generate(_request):
            permitted[0]=False
            return fixture.analysis()
        self.dialog_ai.side_effect=generate
        await self.emit(self.event()); await self.flush()
        self.assertEqual(len(self.replies()),0)

    async def test_invalidated_after_summary_commit_is_checked_again_at_send(self):
        permitted=[True]
        self.runtime.person_retrieval=lambda *_:PersonEvidence('{"quotes":[]}',lambda:permitted[0])
        original=self.memory.commit_summary
        def commit(*args,**kwargs):
            result=original(*args,**kwargs)
            permitted[0]=False
            return result
        with patch.object(self.memory,'commit_summary',side_effect=commit):
            await self.emit(self.event()); await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertEqual(len(self.replies()),0)

    async def test_missing_optional_adapter_does_not_block_existing_reply(self):
        def unavailable(*_):
            raise OSError('synthetic inaccessible optional archive')
        self.runtime.person_retrieval=unavailable
        await self.emit(self.event()); await self.flush()
        self.assertEqual(self.dialog_ai.await_args.args[0].person_profile,'')
        self.assertEqual(len(self.replies()),1)

    async def test_profile_based_draft_cannot_retain_quotes_after_source_lease_expires(self):
        self.runtime.person_retrieval=lambda *_:PersonEvidence('{"quotes":[]}',lambda:True)
        result=fixture.analysis()
        result.suggested_reply='Приду к 18:00; HISTORICAL_PROFILE_QUOTE'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Встреча завтра?')); await self.flush()
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            bodies=[row[0] for row in db.execute('SELECT body FROM personalization_drafts')]
        self.assertEqual(bodies,[fixture.runtime_module.OWNER_DECISION_REPLY])
        self.assertFalse(any('HISTORICAL_PROFILE_QUOTE' in row['text'] for row in self.replies()))
