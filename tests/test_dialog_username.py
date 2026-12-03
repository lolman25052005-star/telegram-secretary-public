"""Username routing uses only fresh local human identity metadata, never lookup APIs."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import dialog_memory as memory


class DialogUsernameTests(unittest.TestCase):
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
        self.store = memory.DialogStore()
        self.key = memory.DialogKey(101, 'synthetic-business', 202)

    def command(self, number):
        return memory.OwnerCommand(303, 101, 101, number)

    def test_exact_normalized_match_keeps_key_and_never_registers_unknown_name(self):
        self.assertEqual(self.store.find_dialogs_by_username(101, '@Unknown_User'), ())
        self.assertEqual(self.store.list_dialogs(101), ())
        self.assertTrue(self.store.ensure_dialog(self.key, 'First label', username='@Known_User'))
        matches = self.store.find_dialogs_by_username(101, '@KNOWN_user')
        self.assertIsInstance(matches, tuple)
        self.assertEqual([item.key for item in matches], [self.key])
        self.assertEqual(matches[0].username, 'known_user')
        self.assertNotIn('known_user', repr(matches[0]))
        self.assertEqual(self.store.find_dialogs_by_username(101, 'Known_Use'), ())
        self.assertEqual(self.store.find_dialogs_by_username(101, 'Known_Users'), ())

    def test_username_renamed_then_missing_clears_only_alias_not_identity_or_memory(self):
        self.store.ensure_dialog(self.key, 'Old label', username='Old_Name')
        self.store.remember(self.key, 1, 'human', 'kept memory')
        before = self.store.snapshot(self.key)
        self.assertFalse(self.store.ensure_dialog(self.key, 'New label', username='New_Name'))
        self.assertEqual(self.store.find_dialogs_by_username(101, 'Old_Name'), ())
        after = self.store.find_dialogs_by_username(101, '@new_name')[0]
        self.assertEqual(after.key, self.key)
        self.assertEqual(after.label, 'New label')
        self.assertEqual((after.revision, after.control_revision, after.recent),
                         (before.revision, before.control_revision, before.recent))
        self.store.ensure_dialog(self.key, username=None)
        self.assertEqual(self.store.find_dialogs_by_username(101, 'New_Name'), ())
        self.assertIsNone(self.store.snapshot(self.key).username)
        self.assertEqual(self.store.snapshot(self.key).recent, before.recent)

    def test_legacy_omitted_username_and_label_do_not_erase_current_metadata(self):
        self.store.ensure_dialog(self.key, 'Existing label', username='Known_Name')
        self.assertFalse(self.store.ensure_dialog(self.key))
        after = self.store.snapshot(self.key)
        self.assertEqual((after.label, after.username), ('Existing label', 'known_name'))
        self.assertEqual(after.control_revision, 0)

    def test_fresh_same_human_alias_updates_all_connections_but_keeps_choices_distinct(self):
        second = replace(self.key, connection_id='other-business')
        self.store.ensure_dialog(self.key, username='Old_Name')
        self.store.ensure_dialog(second, username='Old_Name')
        self.store.ensure_dialog(second, username='New_Name')
        self.assertEqual(self.store.find_dialogs_by_username(101, 'Old_Name'), ())
        self.assertEqual({item.key for item in self.store.find_dialogs_by_username(101, 'New_Name')},
                         {self.key, second})
        self.store.ensure_dialog(self.key, username=None)
        self.assertEqual(self.store.find_dialogs_by_username(101, 'New_Name'), ())

    def test_reassigned_name_invalidates_old_alias_without_substituting_chat_id(self):
        second = replace(self.key, chat_id=204)
        self.store.ensure_dialog(self.key, username='Moved_Name')
        self.store.remember(self.key, 1, 'human', 'first account memory')
        self.store.ensure_dialog(second, username='Moved_Name')
        self.assertEqual([item.key for item in self.store.find_dialogs_by_username(101, 'Moved_Name')], [second])
        self.assertIsNone(self.store.snapshot(self.key).username)
        self.assertEqual(self.store.snapshot(self.key).recent[0].text, 'first account memory')
        self.assertEqual(self.store.snapshot(second).recent, ())

    def test_lookup_can_find_hidden_but_never_excluded_dialogs_and_does_not_reopen_list(self):
        self.store.ensure_dialog(self.key, username='Known_Name')
        view, _ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(self.command(1), expected_revision=view.revision,
                                                  through=view.through))
        hidden, rows = self.store.dialog_list_page(101)
        self.assertEqual(rows, ())
        self.assertEqual([item.key for item in self.store.find_dialogs_by_username(101, '@known_name')], [self.key])
        self.assertEqual(self.store.dialog_list_page(101), (hidden, ()))
        snapshot = self.store.snapshot(self.key)
        self.assertTrue(self.store.mutate_dialog(self.key, self.command(2), expected_global_revision=0,
            expected_control_revision=snapshot.control_revision, excluded=True))
        self.assertEqual(self.store.find_dialogs_by_username(101, 'Known_Name'), ())

    def test_owner_scope_prevents_foreign_reads_updates_and_alias_invalidation(self):
        self.store.ensure_dialog(self.key, username='Known_Name')
        memory.storage.set_setting('owner_user_id', '404')
        with self.assertRaisesRegex(memory.DialogMemoryError, 'dialog_owner_denied'):
            self.store.find_dialogs_by_username(101, 'Known_Name')
        with self.assertRaises(memory.DialogMemoryError):
            self.store.ensure_dialog(self.key, username=None)
        self.assertEqual(self.store.find_dialogs_by_username(404, 'Known_Name'), ())
        foreign = memory.DialogKey(404, 'other-business', 909)
        self.store.ensure_dialog(foreign, username='Known_Name')
        self.assertEqual([item.key for item in self.store.find_dialogs_by_username(404, 'Known_Name')], [foreign])
        memory.storage.set_setting('owner_user_id', '101')
        self.assertEqual([item.key for item in self.store.find_dialogs_by_username(101, 'Known_Name')], [self.key])

    def test_invalid_search_usernames_never_clear_register_or_alias_chat_ids(self):
        self.store.ensure_dialog(self.key, username='Known_Name')
        for bad in ('@', 'x' * 33, '@@Known_Name', ' known_name', 'known_name ',
                    'https://t.me/known_name', 'known-name', 'имя12', 'known_\n', '',
                    'name\x00x', '\ud800xxxx', 202, True, None):
            with self.subTest(bad=repr(bad)), self.assertRaisesRegex(memory.DialogMemoryError, 'invalid_dialog_username'):
                self.store.find_dialogs_by_username(101, bad)
        self.assertEqual(self.store.snapshot(self.key).username, 'known_name')
        self.assertEqual(memory.normalize_username('@Ab_12'), 'ab_12')
        self.assertEqual(memory.normalize_username('A' * 32), 'a' * 32)
        # Numeric text is an alias only; never interpreted as a Telegram chat id.
        self.assertEqual(self.store.find_dialogs_by_username(101, '12345'), ())
        self.assertEqual([item.key for item in self.store.list_dialogs(101)], [self.key])

    def test_short_observed_usernames_are_exact_case_insensitive_known_aliases(self):
        for name in ('a', 'ab', 'abc', 'abcd', 'x' * 32):
            with self.subTest(length=len(name)):
                self.store.ensure_dialog(self.key, username=name)
                matches = self.store.find_dialogs_by_username(101, '@' + name.upper())
                self.assertEqual([item.key for item in matches], [self.key])
                self.assertEqual(matches[0].username, name)
                self.assertEqual(self.store.find_dialogs_by_username(101, 'unknown'), ())

    def test_invalid_observed_metadata_clears_alias_but_preserves_dialog_state(self):
        self.store.ensure_dialog(self.key, username='Known_Name')
        self.store.remember(self.key, 1, 'human', 'retained synthetic message')
        original = self.store.snapshot(self.key)
        for bad in (None, '', '@', 'x' * 33, 'имя', 'bad name', 'https://t.me/name', '\ud800', [], {}, True, 123):
            with self.subTest(kind=type(bad).__name__):
                self.store.ensure_dialog(self.key, username='Known_Name')
                self.assertFalse(self.store.ensure_dialog(self.key, username=bad))
                current = self.store.snapshot(self.key)
                self.assertIsNone(current.username)
                self.assertEqual(self.store.find_dialogs_by_username(101, 'Known_Name'), ())
                self.assertEqual((current.revision, current.control_revision, current.recent),
                                 (original.revision, original.control_revision, original.recent))

    def test_bounded_deterministic_lookup_preserves_connection_ambiguity(self):
        for number in range(12):
            self.store.ensure_dialog(replace(self.key, connection_id=f'connection-{number:02d}'), username='Known_Name')
        matches = self.store.find_dialogs_by_username(101, 'Known_Name')
        self.assertEqual(len(matches), 9)
        self.assertEqual([item.key.connection_id for item in matches], [f'connection-{n:02d}' for n in range(9)])
        self.assertEqual(len(self.store.find_dialogs_by_username(101, 'Known_Name', limit=1)), 1)
        for bad in (0, -1, 10, True, '9'):
            with self.subTest(limit=bad), self.assertRaises(memory.DialogMemoryError):
                self.store.find_dialogs_by_username(101, 'Known_Name', limit=bad)


if __name__ == '__main__':
    unittest.main()
