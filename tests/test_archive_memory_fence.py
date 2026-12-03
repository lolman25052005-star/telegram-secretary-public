"""Real temporary SQLite; synthetic messages only, no provider or Telegram."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
from archive_history import HumanChatMapping, archived_context, import_telegram_desktop
from archive_profiles import record_assistant_reply
from dialog_memory import DialogKey, DialogMemoryError, DialogStore, OwnerCommand


class ArchiveMemoryFenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'synthetic.sqlite'
        patched = patch.object(storage, 'DB_PATH', self.path)
        patched.start()
        self.addCleanup(patched.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.store = DialogStore()
        self.key = DialogKey(101, 'connection-one', 202)
        self.store.ensure_dialog(self.key)
        self.command_number = 0

    def read(self, sql, params=()):
        with closing(self.connect()) as db:
            return db.execute(sql, params).fetchall()

    def live(self, number, text, key=None, voice=False):
        key = key or self.key
        storage.save_message(key.connection_id, key.chat_id, number, key.chat_id,
                             'Synthetic', None, text, 'voice' if voice else None, None)

    def assistant(self, number, text, key=None):
        key = key or self.key
        return record_assistant_reply(key.owner_id, key.connection_id, key.chat_id, number,
            text, '2026-10-06T12:00:00+00:00', origin='assistant_auto',
            connect=self.connect, owner_guard=lambda: True)

    def imported(self, number, text, key=None):
        key = key or self.key
        payload = {'id': key.chat_id, 'type': 'personal_chat', 'messages': [
            {'id': number, 'type': 'message', 'date': '2020-01-01T00:00:00',
             'from_id': 'user' + str(key.chat_id), 'text': text}]}
        return import_telegram_desktop(json.dumps(payload).encode(), owner_id=key.owner_id,
            mappings=(HumanChatMapping(key.owner_id, key.chat_id, key.connection_id, True),),
            connect=self.connect, owner_guard=lambda: True)

    def context(self, key=None, **kwargs):
        key = key or self.key
        return archived_context(mapping=HumanChatMapping(key.owner_id, key.chat_id,
            key.connection_id, True), query='', connect=self.connect,
            owner_guard=kwargs.pop('owner_guard', lambda: True), **kwargs)

    def clear(self, key=None, snapshot=None):
        key = key or self.key
        snapshot = snapshot or self.store.snapshot(key)
        self.command_number += 1
        return self.store.mutate_dialog(key, OwnerCommand(303, 101, 101, self.command_number),
            expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision,
            clear_memory=True)

    def test_clear_fences_all_old_sources_but_retains_owner_archive(self):
        self.live(10, 'OLD LIVE TEXT')
        self.assistant(11, 'OLD ASSISTANT TEXT')
        self.imported(12, 'OLD IMPORT TEXT')
        self.store.remember(self.key, 10, 'human', 'OLD LIVE TEXT')
        before = self.store.snapshot(self.key)
        self.assertIn('OLD LIVE', self.context())
        self.assertTrue(self.clear())
        self.assertEqual(self.context(), '')
        self.assertFalse(self.store.snapshot(self.key).retained)
        self.assertGreater(self.store.snapshot(self.key).revision, before.revision)
        self.assertEqual(self.read('SELECT count(*) FROM messages')[0][0], 1)
        self.assertEqual(self.read('SELECT count(*) FROM conversation_ledger')[0][0], 1)
        self.assertEqual(self.read('SELECT count(*) FROM imported_chat_text')[0][0], 1)

    def test_new_intake_and_assistant_work_without_timestamp_or_message_id_order(self):
        self.live(1000, 'OLD LIVE')
        self.assistant(1100, 'OLD ASSISTANT')
        self.assertTrue(self.clear())
        self.live(2, 'NEW LIVE')
        self.assistant(3, 'NEW ASSISTANT')
        result = self.context()
        self.assertIn('NEW LIVE', result)
        self.assertIn('NEW ASSISTANT', result)
        self.assertNotIn('OLD', result)

    def test_old_edits_asr_and_reimport_do_not_restore_cleared_memory(self):
        self.live(10, 'OLD', voice=True)
        self.imported(20, 'OLD IMPORT')
        self.assertTrue(self.clear())
        with closing(self.connect()) as db, db:
            db.execute("UPDATE messages SET current_text='EDIT AFTER CLEAR' WHERE message_id=10")
            db.execute('INSERT INTO voice_transcripts VALUES(?,?,?,?,?,?)',
                ('connection-one', 202, 10, 'ASR FINISHED AFTER CLEAR', 5, '2026-10-07T00:00:00+00:00'))
        self.assertEqual(self.imported(20, 'OLD IMPORT')['duplicates'], 1)
        self.assertEqual(self.imported(30, 'NEWLY IMPORTED OLD HISTORY')['imported'], 1)
        self.assertEqual(self.context(), '')

    def test_clear_empty_scope_before_optional_import_or_ledger_tables(self):
        self.assertTrue(self.clear())
        self.imported(20, 'LATER IMPORT NOT OPT IN')
        self.assistant(21, 'FRESH ASSISTANT')
        self.assertNotIn('LATER IMPORT', self.context())
        self.assertIn('FRESH ASSISTANT', self.context())

    def test_exact_connection_chat_and_owner_isolation(self):
        other_chat = DialogKey(101, 'connection-one', 204)
        other_connection = DialogKey(101, 'connection-two', 202)
        self.live(10, 'SCOPE ONE')
        self.live(11, 'OTHER CHAT', other_chat)
        self.live(12, 'OTHER CONNECTION', other_connection)
        self.assertTrue(self.clear())
        self.assertEqual(self.context(), '')
        self.assertIn('OTHER CHAT', self.context(other_chat))
        self.assertIn('OTHER CONNECTION', self.context(other_connection))
        self.assertEqual(self.read('SELECT owner_id,connection_id,chat_id FROM memory_archive_fences'),
                         [(101, 'connection-one', 202)])

    def test_stale_clear_cannot_write_fence_or_erase_new_memory(self):
        stale = self.store.snapshot(self.key)
        self.live(10, 'ARRIVED AFTER SNAPSHOT')
        self.store.remember(self.key, 10, 'human', 'ARRIVED AFTER SNAPSHOT')
        self.assertFalse(self.clear(snapshot=stale))
        self.assertEqual(self.read('SELECT count(*) FROM memory_archive_fences')[0][0], 0)
        self.assertIn('ARRIVED AFTER SNAPSHOT', self.context())

    def test_transaction_failure_rolls_back_memory_and_fence(self):
        self.live(10, 'KEEP ME')
        self.store.remember(self.key, 10, 'human', 'KEEP ME')
        with closing(self.connect()) as db, db:
            db.execute("CREATE TRIGGER deny_clear BEFORE DELETE ON dialog_entries BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with self.assertRaises(DialogMemoryError):
            self.clear()
        self.assertEqual(self.read('SELECT count(*) FROM memory_archive_fences')[0][0], 0)
        self.assertIn('KEEP ME', self.context())
        self.assertTrue(self.store.snapshot(self.key).retained)

    def test_clear_committed_during_read_discards_old_snapshot(self):
        with closing(self.connect()) as db:
            db.execute('PRAGMA journal_mode=WAL')
        self.live(10, 'CONCURRENT OLD TEXT')
        calls = [0]
        def guard():
            calls[0] += 1
            if calls[0] == 2:
                self.assertTrue(self.clear())
            return True
        self.assertEqual(self.context(owner_guard=guard), '')
        self.assertGreaterEqual(calls[0], 2)

    def test_repeated_clear_moves_boundary_and_preserves_all_archive_rows(self):
        self.live(10, 'FIRST')
        self.assertTrue(self.clear())
        self.live(11, 'SECOND')
        self.assistant(12, 'SECOND ASSISTANT')
        self.assertIn('SECOND', self.context())
        self.assertTrue(self.clear())
        self.assertEqual(self.context(), '')
        self.live(13, 'THIRD')
        self.assertIn('THIRD', self.context())
        self.assertNotIn('SECOND', self.context())
        self.assertEqual(self.read('SELECT count(*) FROM messages')[0][0], 3)


if __name__ == '__main__':
    unittest.main()
