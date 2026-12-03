"""Draft revocation is a DB invariant, independent of UI callbacks or uptime."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
from dialog_memory import DialogStore, DialogKey, OwnerCommand, DialogMemoryError
from personalization import PersonalizationStore, PersonalizationError
from privacy_vault import PrivacyVault, PrivacyError


class DraftControlFenceTests(unittest.TestCase):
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
        self.dialogs, self.personal, self.vault = DialogStore(), PersonalizationStore(), PrivacyVault()
        self.one = DialogKey(101, 'connection-A', 202)
        self.two = DialogKey(101, 'connection-A', 303)
        self.other = DialogKey(101, 'connection-B', 202)
        for key in (self.one, self.two, self.other):
            self.dialogs.ensure_dialog(key)
        self.personal.configure_global(101, expected_revision=0, enabled=True)

    def draft(self, key, event='synthetic'):
        p = self.personal.snapshot(key)
        return self.personal.begin_draft(key, event, expected_revision=p.revision,
            expected_context_epoch=p.context_epoch, expected_global_revision=p.global_revision,
            body='SYNTHETIC OLD FACT IN DRAFT')

    def mutate(self, key, **changes):
        snap = self.dialogs.snapshot(key)
        return self.dialogs.mutate_dialog(key, OwnerCommand(999, 101, 101, 1),
            expected_revision=snap.revision, expected_global_revision=snap.global_revision, **changes)

    def revision(self):
        return self.vault.overview(101, 'connection-A')['revision']

    def fact(self):
        return self.vault.put_fact(101, 'connection-A', label='Synthetic', text='SYNTHETIC PRIVATE',
            level='selected', allowed_chat_ids=(202,), expected_revision=self.revision())[0]

    def assert_cancelled(self, lease):
        # Use a restarted store; no in-memory callback can be responsible.
        store = PersonalizationStore()
        self.assertFalse(store.is_current(lease))
        self.assertEqual(store.get_draft(lease.key, lease.draft_id)['state'], 'cancelled')
        with self.assertRaises(PersonalizationError):
            store.claim_send(lease, owner_confirmed=True)

    def test_direct_fact_revoke_without_ui_callback_cancels_pending_drafts(self):
        identifier = self.fact()
        first, same_connection, other = self.draft(self.one), self.draft(self.two), self.draft(self.other)
        self.vault.delete_fact(101, 'connection-A', identifier, expected_revision=self.revision())
        self.assert_cancelled(first)
        self.assert_cancelled(same_connection)
        self.assertTrue(PersonalizationStore().is_current(other))

    def test_direct_recipient_change_fences_old_private_draft(self):
        self.vault.set_recipient(self.one, expected_revision=self.revision(), stealth=True)
        lease = self.draft(self.one)
        self.vault.set_recipient(self.one, expected_revision=self.revision(), stealth=False)
        self.assert_cancelled(lease)

    def test_memory_clear_cancels_only_exact_dialogue_and_retains_old_body_for_owner(self):
        first, second, other = self.draft(self.one), self.draft(self.two), self.draft(self.other)
        self.assertTrue(self.mutate(self.one, clear_memory=True))
        self.assert_cancelled(first)
        self.assertTrue(self.personal.is_current(second))
        self.assertTrue(self.personal.is_current(other))
        self.assertEqual(self.personal.get_draft(self.one, first.draft_id)['body'], 'SYNTHETIC OLD FACT IN DRAFT')

    def test_direct_dialogue_model_control_invalidates_pending_draft(self):
        lease = self.draft(self.one)
        self.assertTrue(self.mutate(self.one, mode='sol'))
        self.assert_cancelled(lease)

    def test_direct_global_context_change_invalidates_all_owner_drafts(self):
        first, other = self.draft(self.one), self.draft(self.other)
        options = self.dialogs.get_options(101)
        self.assertTrue(self.dialogs.mutate_options(OwnerCommand(999, 101, 101, 1),
            expected_revision=options.revision, context_text='NEW PUBLIC CONTEXT'))
        self.assert_cancelled(first)
        self.assert_cancelled(other)

    def test_privacy_transaction_failure_rolls_back_fact_and_draft_revocation_together(self):
        identifier = self.fact()
        lease = self.draft(self.one)
        with patch.object(PrivacyVault, '_bump', side_effect=RuntimeError('synthetic failure')):
            with self.assertRaises(PrivacyError):
                self.vault.delete_fact(101, 'connection-A', identifier, expected_revision=self.revision())
        self.assertTrue(self.personal.is_current(lease))
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM privacy_facts WHERE fact_id=?', (identifier,)).fetchone()[0], 1)

    def test_clear_transaction_failure_rolls_back_control_and_cancel(self):
        lease = self.draft(self.one)
        with closing(self.connect()) as db, db:
            db.execute("CREATE TRIGGER deny_archive_fence BEFORE INSERT ON memory_archive_fences BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        before = self.dialogs.snapshot(self.one)
        with self.assertRaises(DialogMemoryError):
            self.mutate(self.one, clear_memory=True)
        self.assertTrue(self.personal.is_current(lease))
        self.assertEqual(self.dialogs.snapshot(self.one).revision, before.revision)

    def test_sending_claim_is_not_reopened_or_cancelled_during_revocation(self):
        identifier = self.fact()
        lease = self.draft(self.one)
        self.personal.claim_send(lease, owner_confirmed=True)
        self.vault.delete_fact(101, 'connection-A', identifier, expected_revision=self.revision())
        self.assertEqual(self.personal.get_draft(self.one, lease.draft_id)['state'], 'sending')
        self.assertTrue(self.personal.finish_delivery(lease, outcome='sent'))
        with self.assertRaises(PersonalizationError):
            self.personal.claim_send(lease, owner_confirmed=True)


if __name__ == '__main__':
    unittest.main()
