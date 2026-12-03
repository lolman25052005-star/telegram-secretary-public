"""Synthetic, temporary SQLite checks for explicit Business reference contexts."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dialog_memory as memory


class DialogContextStoreTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'synthetic.db'
        patcher = patch.object(memory.storage, 'DB_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(name, side_effect=AssertionError('offline only'))
            guard.start()
            self.addCleanup(guard.stop)
        memory.storage.initialize_storage()
        memory.storage.set_setting('owner_user_id', '101')
        self.store = memory.DialogStore(clock=lambda: 1000.0)
        self.key = memory.DialogKey(101, 'synthetic-business', 202)

    def command(self, number):
        return memory.OwnerCommand(303, 101, 101, number)

    def update(self, number, *, snapshot=None, **values):
        before = snapshot or self.store.snapshot(self.key)
        return self.store.mutate_dialog(self.key, self.command(number),
            expected_control_revision=before.control_revision,
            expected_global_revision=before.global_revision, **values)

    def query(self, sql, values=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, values).fetchall()

    def test_additive_migration_preserves_rows_options_and_legacy_revision(self):
        # The schema before Business contexts and a separate control revision.
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE dialog_options (
                owner_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
                mode TEXT NOT NULL DEFAULT 'auto', style TEXT NOT NULL DEFAULT 'normal',
                delay_seconds REAL NOT NULL DEFAULT 6.0,
                owner_pause_seconds REAL NOT NULL DEFAULT 900)""")
            db.execute("""CREATE TABLE dialog_memory (
                owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT 0, last_sequence INTEGER NOT NULL DEFAULT 0,
                covered_through INTEGER NOT NULL DEFAULT 0, summary TEXT NOT NULL DEFAULT '',
                initial TEXT NOT NULL DEFAULT '[]', label TEXT NOT NULL DEFAULT '',
                mode TEXT NOT NULL DEFAULT 'auto', style TEXT NOT NULL DEFAULT 'normal',
                excluded INTEGER NOT NULL DEFAULT 0, grok_expires_at REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(owner_id,connection_id,chat_id))""")
            db.execute("INSERT INTO dialog_options VALUES(101,4,'sol','normal',7,1000)")
            db.execute("""INSERT INTO dialog_memory(owner_id,connection_id,chat_id,revision,
                last_sequence,covered_through,summary,label,style,grok_expires_at)
                VALUES(101,'synthetic-business',202,7,6,6,'stored summary','Old label','mock',1500)""")
        memory.storage.set_setting('owner_context', 'personal reference must remain personal')
        snapshot = self.store.snapshot(self.key)
        self.assertEqual((snapshot.revision, snapshot.control_revision, snapshot.global_revision), (7, 7, 4))
        self.assertEqual((snapshot.summary, snapshot.label, snapshot.style), ('stored summary', 'Old label', 'mock'))
        self.assertEqual((snapshot.dialog_context, snapshot.general_context, snapshot.username), ('', '', None))
        self.assertEqual(self.store.get_options(101).general_context, '')
        # Reinitializing must not reset or increment either revision or re-migrate.
        self.assertEqual(memory.DialogStore(clock=lambda: 1000).snapshot(self.key), snapshot)
        self.assertEqual(memory.storage.get_setting('owner_context'), 'personal reference must remain personal')

    def test_defaults_never_copy_personal_context_and_repr_hides_references(self):
        memory.storage.set_setting('owner_context', 'PERSONAL_ONLY')
        self.store.ensure_dialog(self.key)
        self.assertEqual(self.store.get_options(101).general_context, '')
        self.assertEqual(self.store.snapshot(self.key).dialog_context, '')
        self.assertTrue(self.store.mutate_options(self.command(1), expected_revision=0,
                                                context_text='GENERAL_REFERENCE'))
        self.assertTrue(self.update(2, context_text='PERSON_REFERENCE'))
        snapshot = self.store.snapshot(self.key)
        self.assertEqual((snapshot.general_context, snapshot.dialog_context), ('GENERAL_REFERENCE', 'PERSON_REFERENCE'))
        self.assertNotIn('REFERENCE', repr(snapshot))
        self.assertNotIn('REFERENCE', repr(self.store.get_options(101)))
        self.assertEqual(memory.storage.get_setting('owner_context'), 'PERSONAL_ONLY')

    def test_message_churn_invalidates_generation_but_not_shown_controls(self):
        self.store.ensure_dialog(self.key)
        shown = self.store.snapshot(self.key)
        for number, role in enumerate(('human', 'owner', 'assistant'), 1):
            self.assertTrue(self.store.remember(self.key, number, role, 'synthetic incoming'))
        latest = self.store.snapshot(self.key)
        self.assertEqual(latest.control_revision, shown.control_revision)
        self.assertFalse(self.store.is_current(shown))
        self.assertFalse(self.store.commit_summary(shown, 'must not save'))
        self.assertTrue(self.update(1, snapshot=shown, style='aggressive', context_text='known reference'))
        current = self.store.snapshot(self.key)
        self.assertEqual((current.revision, current.control_revision), (latest.revision + 1, 1))
        self.assertEqual([e.message_id for e in current.recent], [1, 2, 3])
        self.assertFalse(self.store.is_current(latest))

    def test_summary_and_message_edits_leave_control_revision_unchanged(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, 'human', 'synthetic incoming')
        before = self.store.snapshot(self.key)
        self.assertTrue(self.store.commit_summary(before, 'factual summary'))
        self.assertTrue(self.store.invalidate_message(self.key, 1, deleted=True))
        after = self.store.snapshot(self.key)
        self.assertEqual(after.control_revision, before.control_revision)
        self.assertEqual(after.revision, before.revision + 2)
        self.assertTrue(self.update(1, snapshot=before, mode='luna'))

    def test_stale_control_and_replayed_command_cannot_overwrite_context(self):
        self.store.ensure_dialog(self.key)
        shown = self.store.snapshot(self.key)
        self.assertTrue(self.update(10, snapshot=shown, context_text='new reference'))
        self.assertFalse(self.update(11, snapshot=shown, context_text='stale reference'))
        current = self.store.snapshot(self.key)
        # Failed stale CAS still records command order, as existing controls do.
        self.assertFalse(self.update(11, snapshot=current, context_text='replayed reference'))
        self.assertFalse(self.update(9, snapshot=current, context_text='older reference'))
        self.assertEqual(self.store.snapshot(self.key).dialog_context, 'new reference')
        self.assertTrue(self.update(12, snapshot=current, context_text=''))
        self.assertEqual(self.store.snapshot(self.key).dialog_context, '')

    def test_both_cas_reject_clear_after_new_input_and_legacy_data_cas_survives(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, 'human', 'already shown')
        shown = self.store.snapshot(self.key)
        self.store.remember(self.key, 2, 'human', 'arrived after confirmation opened')
        self.assertFalse(self.update(1, snapshot=shown, expected_revision=shown.revision, clear_memory=True))
        self.assertEqual(len(self.store.snapshot(self.key).recent), 2)
        self.assertFalse(self.store.mutate_dialog(self.key, self.command(2),
            expected_revision=shown.revision, expected_global_revision=0, mode='sol'))
        latest = self.store.snapshot(self.key)
        self.assertTrue(self.store.mutate_dialog(self.key, self.command(3),
            expected_revision=latest.revision, expected_global_revision=0, mode='luna'))
        self.assertEqual(self.store.snapshot(self.key).control_revision, 1)

    def test_clear_memory_changes_control_revision_but_preserves_explicit_reference(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.update(1, context_text='reference independent of memory'))
        self.store.remember(self.key, 1, 'human', 'remembered message')
        before = self.store.snapshot(self.key)
        self.assertTrue(self.update(2, snapshot=before, expected_revision=before.revision, clear_memory=True))
        after = self.store.snapshot(self.key)
        self.assertEqual(after.recent, ())
        self.assertEqual(after.dialog_context, before.dialog_context)
        self.assertEqual(after.control_revision, before.control_revision + 1)

    def test_global_context_has_atomic_snapshot_cas_and_explicit_clear(self):
        self.store.ensure_dialog(self.key)
        shown = self.store.snapshot(self.key)
        self.assertTrue(self.store.mutate_options(self.command(1), expected_revision=0, context_text='general'))
        self.assertFalse(self.update(2, snapshot=shown, context_text='stale global'))
        self.assertFalse(self.store.is_current(shown))
        self.assertFalse(self.store.mutate_options(self.command(3), expected_revision=0, context_text='stale'))
        after = self.store.snapshot(self.key)
        self.assertEqual((after.global_revision, after.general_context), (1, 'general'))
        self.assertTrue(self.store.mutate_options(self.command(4), expected_revision=1, mode='sol'))
        self.assertEqual(self.store.get_options(101).general_context, 'general')
        self.assertTrue(self.store.mutate_options(self.command(5), expected_revision=2, context_text=''))
        self.assertEqual(self.store.snapshot(self.key).general_context, '')
        self.assertEqual(self.store.snapshot(self.key).control_revision, 0)

    def test_changed_or_cleared_dialog_context_forgets_derivatives_not_raw_text_or_lease(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.update(1, context_text='old reference', style='aggressive', mode='sol'))
        self.store.remember(self.key, 1, 'human', 'original human message')
        for number, reference in ((2, 'replacement reference'), (3, '')):
            before_summary = self.store.snapshot(self.key)
            self.assertTrue(self.store.commit_summary(before_summary, 'derived from previous reference'))
            self.query("UPDATE dialog_memory SET initial=? WHERE owner_id=101", ('[[99,"derived initial",false]]',))
            before = self.store.snapshot(self.key)
            self.assertTrue(self.update(number, snapshot=before, context_text=reference))
            after = self.store.snapshot(self.key)
            self.assertEqual((after.summary, after.initial, after.covered_through), ('', (), 0))
            self.assertEqual(after.retained, before.retained)
            self.assertEqual(after.recent, after.retained)
            self.assertEqual((after.style, after.grok_expires_at, after.mode),
                             (before.style, before.grok_expires_at, before.mode))
            self.assertEqual(after.revision, before.revision + 1)
            self.assertEqual(after.control_revision, before.control_revision + 1)
            self.assertFalse(self.store.is_current(before))

    def test_changed_global_context_clears_only_owner_derivatives_including_excluded_rows(self):
        other = replace(self.key, chat_id=204)
        for key in (self.key, other):
            self.store.ensure_dialog(key)
            self.store.remember(key, 1, 'human', 'kept raw text')
        self.assertTrue(self.update(1, style='mock', mode='luna'))
        for key in (self.key, other):
            self.assertTrue(self.store.commit_summary(self.store.snapshot(key), 'previous derived reference'))
        self.query('UPDATE dialog_memory SET excluded=1 WHERE chat_id=204')
        self.query("""INSERT INTO dialog_memory(owner_id,connection_id,chat_id,revision,summary,initial)
            VALUES(404,'foreign',909,7,'foreign summary','[[1,"foreign initial",false]]')""")
        before = [self.store.snapshot(key) for key in (self.key, other)]
        self.assertTrue(self.store.mutate_options(self.command(2), expected_revision=0, context_text='new general'))
        for old, key in zip(before, (self.key, other)):
            after = self.store.snapshot(key)
            self.assertEqual((after.summary, after.initial, after.covered_through), ('', (), 0))
            self.assertEqual((after.retained, after.recent), (old.retained, old.retained))
            self.assertEqual((after.style, after.grok_expires_at, after.mode, after.excluded, after.control_revision),
                             (old.style, old.grok_expires_at, old.mode, old.excluded, old.control_revision))
            self.assertEqual(after.revision, old.revision + 1)
            self.assertEqual(after.general_context, 'new general')
        self.assertEqual(self.query('SELECT revision,summary FROM dialog_memory WHERE owner_id=404'),
                         [(7, 'foreign summary')])
        self.assertTrue(self.store.commit_summary(self.store.snapshot(self.key), 'new derived summary'))
        preserved = self.store.snapshot(self.key)
        self.assertTrue(self.store.mutate_options(self.command(3), expected_revision=1, context_text='new general'))
        unchanged = self.store.snapshot(self.key)
        self.assertEqual((unchanged.revision, unchanged.summary, unchanged.covered_through),
                         (preserved.revision, preserved.summary, preserved.covered_through))
        self.assertTrue(self.store.mutate_options(self.command(4), expected_revision=2, context_text=''))
        cleared = self.store.snapshot(self.key)
        self.assertEqual((cleared.general_context, cleared.summary, cleared.covered_through), ('', '', 0))
        self.assertEqual(cleared.retained, preserved.retained)

    def test_raw_800_character_limit_utf8_and_invalid_cas_are_rejected_before_command(self):
        self.store.ensure_dialog(self.key)
        for bad in ('x' * 801, 'x\x00y', '\ud800', True, 123):
            for operation in ('dialog', 'global'):
                with self.subTest(bad=repr(bad), operation=operation), self.assertRaises(memory.DialogMemoryError):
                    if operation == 'dialog':
                        self.update(1, context_text=bad)
                    else:
                        self.store.mutate_options(self.command(1), expected_revision=0, context_text=bad)
        for bad in (-1, True, '0'):
            with self.subTest(revision=bad), self.assertRaises(memory.DialogMemoryError):
                self.store.mutate_dialog(self.key, self.command(1), expected_global_revision=0,
                    expected_control_revision=bad, context_text='context')
        with self.assertRaises(memory.DialogMemoryError):
            self.store.mutate_dialog(self.key, self.command(1), expected_global_revision=0, context_text='context')
        self.assertEqual(self.query('SELECT * FROM dialog_commands'), [])
        self.assertTrue(self.update(1, context_text='🧪' * 800))
        self.assertTrue(self.store.mutate_options(self.command(2), expected_revision=0, context_text='я' * 800))

    def test_owner_and_dialog_scope_block_reads_writes_and_owner_change_rolls_back(self):
        self.store.ensure_dialog(self.key)
        other = replace(self.key, chat_id=204)
        self.store.ensure_dialog(other)
        self.assertTrue(self.update(1, context_text='specific reference'))
        self.assertEqual(self.store.snapshot(other).dialog_context, '')
        invalid_command = replace(self.command(2), owner_id=404, chat_id=404)
        with self.assertRaises(memory.DialogMemoryError):
            self.store.mutate_dialog(self.key, invalid_command, expected_control_revision=1,
                                     expected_global_revision=0, context_text='foreign')
        original_options = self.store._options
        def changed_owner(db, owner):
            value = original_options(db, owner)
            db.execute("UPDATE settings SET value='404' WHERE key='owner_user_id'")
            return value
        before = self.store.snapshot(self.key)
        with patch.object(self.store, '_options', side_effect=changed_owner):
            with self.assertRaisesRegex(memory.DialogMemoryError, 'dialog_owner_denied'):
                self.update(2, snapshot=before, context_text='must rollback')
        self.assertEqual(memory.storage.get_setting('owner_user_id'), '101')
        self.assertEqual(self.store.snapshot(self.key).dialog_context, 'specific reference')
        self.assertEqual(self.query('SELECT message_id FROM dialog_commands'), [(1,)])
        memory.storage.set_setting('owner_user_id', '404')
        with self.assertRaises(memory.DialogMemoryError):
            self.store.get_options(101)
        self.assertEqual(self.store.get_options(404).general_context, '')
        self.assertIsNone(self.store.snapshot(replace(self.key, owner_id=404)))


if __name__ == '__main__':
    unittest.main()
