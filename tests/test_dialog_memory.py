"""Real temporary SQLite, synthetic identities/text; never read app credentials."""
from contextlib import closing
from dataclasses import replace
import importlib.util
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

import dialog_memory as memory
import storage


class DialogMemoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic.db"
        path_patch = patch.object(storage, "DB_PATH", self.path)
        path_patch.start()
        self.addCleanup(path_patch.stop)
        for target in ("socket.create_connection", "socket.socket.connect", "socket.getaddrinfo"):
            guard = patch(target, side_effect=AssertionError("offline only"))
            guard.start()
            self.addCleanup(guard.stop)
        storage.initialize_storage()
        storage.set_setting("owner_user_id", "101")
        self.store = memory.DialogStore()
        self.key = memory.DialogKey(101, "synthetic-business", 202)

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, parameters).fetchall()

    def archive(self, message_id, text="synthetic text", *, chat=202,
                connection="synthetic-business", sender=202, deleted=False, voice=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO messages(business_connection_id,chat_id,message_id,sender_id,
                original_text,current_text,media_type,received_at,deleted)
                VALUES(?,?,?,?,?,?,?,?,?)""",
                       (connection, chat, message_id, sender, text, text,
                        "voice" if voice else None, "2026-01-01T00:00:00+00:00", int(deleted)))
            if voice is not None:
                db.execute("""INSERT INTO voice_transcripts VALUES(?,?,?,?,?,?)""",
                           (connection, chat, message_id, voice, 5, "2026-01-01T00:00:00+00:00"))

    def command(self, number=1, **changes):
        return replace(memory.OwnerCommand(303, 101, 101, number), **changes)

    def mutate(self, *, command=None, **changes):
        snapshot = self.store.snapshot(self.key)
        return self.store.mutate_dialog(self.key, command or self.command(),
                                       expected_revision=snapshot.revision,
                                       expected_global_revision=snapshot.global_revision, **changes)

    def test_import_and_constructor_perform_no_io(self):
        name = "synthetic_dialog_memory_import"
        spec = importlib.util.spec_from_file_location(name, Path(memory.__file__))
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {name: module}), patch.object(storage, "get_setting") as lookup, \
                patch.object(sqlite3, "connect") as connect:
            spec.loader.exec_module(module)
            module.DialogStore()
        lookup.assert_not_called()
        connect.assert_not_called()

    def test_defaults_do_not_register_a_dialog_or_read_archive(self):
        self.archive(1, "not automatically registered")
        options = self.store.get_options(101)
        self.assertEqual((options.mode, options.style, options.delay_seconds, options.owner_pause_seconds),
                         ("auto", "normal", 6, 900))
        self.assertEqual(self.store.list_dialogs(101), ())
        self.assertIsNone(self.store.snapshot(self.key))
        self.assertFalse(self.store.remember(self.key, 2, "human", "unregistered"))

    def test_owner_denied_before_dialog_database_open(self):
        storage.set_setting("owner_user_id", "999")
        with patch.object(memory.sqlite3, "connect", wraps=sqlite3.connect) as connect:
            with self.assertRaisesRegex(memory.DialogMemoryError, "dialog_owner_denied"):
                self.store.snapshot(self.key)
        # The sole connection belongs to the required fresh storage owner lookup.
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(self.query("SELECT name FROM sqlite_master WHERE name='dialog_memory'"), [])

    def test_strict_owner_ids_and_connection_keys(self):
        for bad in (True, 0, -1, 2**63, "101"):
            with self.subTest(value=bad), self.assertRaises(memory.DialogMemoryError):
                self.store.snapshot(replace(self.key, owner_id=bad))
        for bad in ("", "a\nsecret", " " , "x" * 257, "кириллица"):
            with self.subTest(connection=repr(bad)), self.assertRaises(memory.DialogMemoryError):
                self.store.ensure_dialog(replace(self.key, connection_id=bad))
        for owner in (" 101", "0101", "101.0", "True", ""):
            storage.set_setting("owner_user_id", owner)
            with self.subTest(owner=owner), self.assertRaises(memory.DialogMemoryError):
                self.store.get_options(101)

    def test_owner_loss_prevents_reads_and_cas(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, "human", "old owner data")
        snapshot = self.store.snapshot(self.key)
        storage.set_setting("owner_user_id", "404")
        self.assertFalse(self.store.is_current(snapshot))
        for call in (lambda: self.store.snapshot(self.key), lambda: self.store.export_snapshot(self.key),
                     lambda: self.store.list_dialogs(101),
                     lambda: self.store.commit_summary(snapshot, "must not save")):
            with self.assertRaises(memory.DialogMemoryError):
                call()
        self.assertEqual(self.store.list_dialogs(404), ())
        new_key = replace(self.key, owner_id=404)
        self.assertIsNone(self.store.snapshot(new_key))

    def test_owner_rechecked_inside_transaction_and_before_return(self):
        self.store.ensure_dialog(self.key)
        original = self.store._options
        def changed(db, owner):
            options = original(db, owner)
            db.execute("UPDATE settings SET value='404' WHERE key='owner_user_id'")
            return options
        with patch.object(self.store, "_options", side_effect=changed):
            with self.assertRaisesRegex(memory.DialogMemoryError, "dialog_owner_denied"):
                self.store.snapshot(self.key)
        self.assertEqual(storage.get_setting("owner_user_id"), "101")  # rollback
        with patch.object(storage, "get_setting", side_effect=["101", "404"]):
            with self.assertRaisesRegex(memory.DialogMemoryError, "dialog_owner_denied"):
                self.store.snapshot(self.key)

    def test_exact_dialog_and_owner_isolation(self):
        other_chat = replace(self.key, chat_id=203)
        other_connection = replace(self.key, connection_id="other")
        for key, text in ((self.key, "A"), (other_chat, "B"), (other_connection, "C")):
            self.store.ensure_dialog(key)
            self.store.remember(key, 1, "human", text)
        self.assertEqual([e.text for e in self.store.snapshot(self.key).recent], ["A"])
        self.assertEqual([e.text for e in self.store.snapshot(other_chat).recent], ["B"])
        self.assertEqual([e.text for e in self.store.snapshot(other_connection).recent], ["C"])

    def test_bootstrap_filters_foreign_sender_connection_chat_deleted_and_private_reference(self):
        self.archive(1, "counterpart")
        self.archive(2, "wrong connection", connection="foreign")
        self.archive(3, "wrong sender", sender=404)
        self.archive(4, "owner reference", sender=101)
        self.archive(5, "deleted", deleted=True)
        self.archive(6, "wrong chat", chat=303, sender=303)
        self.archive(7, "", voice="synthetic voice transcript")
        storage.set_setting("owner_context", "private reference must stay private")
        self.assertTrue(self.store.ensure_dialog(self.key, "Synthetic contact"))
        snapshot = self.store.snapshot(self.key)
        self.assertEqual([(e.message_id, e.text, e.voice) for e in snapshot.initial],
                         [(1, "counterpart", False), (7, "synthetic voice transcript", True)])
        self.assertEqual(snapshot.label, "Synthetic contact")
        self.assertEqual(snapshot.recent, ())

    def test_bootstrap_is_one_time_bounded_to_200_complete_rows_12000_chars(self):
        for number in range(1, 251):
            self.archive(number, "x" * 100)
        self.store.ensure_dialog(self.key)
        first = self.store.snapshot(self.key)
        self.assertEqual(len(first.initial), 120)
        self.assertEqual(first.initial[0].message_id, 131)
        self.assertEqual(sum(len(e.text) for e in first.initial), 12000)
        self.archive(251, "not backfilled later")
        self.assertFalse(self.store.ensure_dialog(self.key))
        self.assertEqual(self.store.snapshot(self.key).initial, first.initial)

    def test_bootstrap_keeps_voice_caption_and_transcript_with_same_origin_and_bound(self):
        self.archive(1, "synthetic caption", voice="synthetic transcription")
        self.archive(2, "a" * 6000, voice="b" * 6000)
        self.store.ensure_dialog(self.key)
        initial = self.store.snapshot(self.key).initial
        self.assertEqual([(e.message_id, e.text, e.voice) for e in initial],
                         [(1, "synthetic caption\n\nsynthetic transcription", True)])

    def test_bootstrap_200_row_limit_and_oversize_rejection(self):
        for number in range(1, 206):
            self.archive(number, "x")
        self.archive(206, "z" * 12001)
        self.store.ensure_dialog(self.key)
        initial = self.store.snapshot(self.key).initial
        self.assertEqual(len(initial), 199)
        self.assertEqual(initial[0].message_id, 7)
        self.assertEqual(initial[-1].message_id, 205)

    def test_record_dedup_and_recent_deduplicates_bootstrap(self):
        self.archive(1, "archived")
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.store.remember(self.key, 1, "human", "archived"))
        snapshot = self.store.snapshot(self.key)
        self.assertEqual(snapshot.initial, ())
        self.assertFalse(self.store.remember(self.key, 1, "human", "duplicate changed text"))
        self.assertEqual(self.store.snapshot(self.key), snapshot)

    def test_recent_is_100_entries_and_bounded_complete_text(self):
        self.store.ensure_dialog(self.key)
        for number in range(1, 46):
            self.store.remember(self.key, number, "human", "x" * 400)
        snapshot = self.store.snapshot(self.key)
        self.assertEqual(len(snapshot.recent), 30)
        self.assertEqual(snapshot.recent[0].message_id, 16)
        self.assertEqual(self.query("SELECT COUNT(*) FROM dialog_entries")[0][0], 45)
        self.assertEqual(sum(len(e.text) for e in snapshot.recent), 12000)

    def test_late_transcripts_do_not_evict_newer_telegram_messages(self):
        self.store.ensure_dialog(self.key)
        for mid in range(101, 171):
            self.store.remember(self.key, mid, 'human', f'Question {mid}')
        for mid in range(1, 46):
            self.store.remember(self.key, mid, 'owner', f'Late transcript {mid}', voice=True)
        view = self.store.snapshot(self.key)
        self.assertEqual(len(view.retained), 100)
        self.assertEqual([entry.message_id for entry in self.store.short_memory_entries(view)],
                         list(range(101, 171)))

    def test_retains_last_100_even_after_summary_and_restart(self):
        self.store.ensure_dialog(self.key)
        for number in range(1, 106):
            self.store.remember(self.key, number, 'human', 'текст '+str(number))
        snapshot = self.store.snapshot(self.key)
        self.assertEqual(len(snapshot.retained), 100)
        self.assertEqual(snapshot.retained[0].message_id, 6)
        self.assertTrue(self.store.commit_summary(snapshot, 'Краткая справка'))
        restarted = memory.DialogStore().snapshot(self.key)
        self.assertEqual(restarted.recent, ())
        self.assertEqual(restarted.retained, snapshot.retained)

    def test_strict_entry_text_identity_role_and_voice_validation(self):
        self.store.ensure_dialog(self.key)
        for text in ("", "  ", "x\x00y", "\ud800", "x" * 12001, 2):
            with self.subTest(text=repr(text)), self.assertRaises(memory.DialogMemoryError):
                self.store.remember(self.key, 1, "human", text)
        for message_id, role, voice in ((True, "human", False), (-1, "human", False),
                                        (1, "system", False), (1, "owner", 1)):
            with self.assertRaises(memory.DialogMemoryError):
                self.store.remember(self.key, message_id, role, "synthetic", voice)
        self.assertTrue(self.store.remember(self.key, 1, "human", "🧪" * 3000, True))

    def test_summary_cas_rejects_new_text_owner_assistant_and_global_changes(self):
        self.store.ensure_dialog(self.key)
        for number, role in enumerate(("human", "owner", "assistant"), 1):
            snapshot = self.store.snapshot(self.key)
            self.store.remember(self.key, number, role, "synthetic")
            self.assertFalse(self.store.is_current(snapshot))
            self.assertFalse(self.store.commit_summary(snapshot, "stale"))
        snapshot = self.store.snapshot(self.key)
        self.assertTrue(self.store.mutate_options(self.command(), expected_revision=0, mode="sol"))
        self.assertFalse(self.store.is_current(snapshot))
        self.assertFalse(self.store.commit_summary(snapshot, "stale"))

    def test_summary_coverage_uses_sequence_not_telegram_id(self):
        self.archive(500, "initial")
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 900, "human", "incoming")
        snapshot = self.store.snapshot(self.key)
        self.assertTrue(self.store.commit_summary(snapshot, "brief memory"))
        self.assertFalse(self.store.commit_summary(snapshot, "second completion"))
        self.store.remember(self.key, 2, "assistant", "last reply")
        current = self.store.snapshot(self.key)
        self.assertEqual(current.summary, "brief memory")
        self.assertEqual(current.covered_through, 1)
        self.assertEqual(current.coverage_end, 2)
        self.assertEqual(current.initial, ())
        self.assertEqual([e.message_id for e in current.recent], [2])
        self.assertEqual([e.message_id for e in self.store.export_snapshot(self.key).recent], [900, 2])

    def test_summary_bound_and_private_repr(self):
        self.store.ensure_dialog(self.key, "private synthetic label")
        self.store.remember(self.key, 1, "human", "private synthetic sentence")
        snapshot = self.store.snapshot(self.key)
        with self.assertRaises(memory.DialogMemoryError):
            self.store.commit_summary(snapshot, "x" * 2501)
        self.assertTrue(self.store.commit_summary(snapshot, "x" * 2500))
        for representation in (repr(snapshot), repr(snapshot.recent[0])):
            self.assertNotIn("private synthetic", representation)
            self.assertNotIn("synthetic-business", representation)

    def test_summary_coverage_comes_from_current_database_not_caller_number(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, "human", "first")
        snapshot = replace(self.store.snapshot(self.key), coverage_end=2**62)
        self.assertTrue(self.store.commit_summary(snapshot, "summary"))
        self.store.remember(self.key, 2, "human", "must remain uncovered")
        current = self.store.snapshot(self.key)
        self.assertEqual(current.covered_through, 1)
        self.assertEqual([e.message_id for e in current.recent], [2])

    def test_edit_delete_remove_stale_text_summary_and_initial_without_rebootstrap(self):
        for deleted in (False, True):
            with self.subTest(deleted=deleted):
                key = replace(self.key, connection_id="delete" if deleted else "edit")
                self.archive(10 if deleted else 11, "old archived", connection=key.connection_id)
                self.store.ensure_dialog(key)
                self.store.remember(key, 1, "human", "old text")
                self.store.remember(key, 2, "owner", "keep")
                self.store.commit_summary(self.store.snapshot(key), "old fact")
                snapshot = self.store.snapshot(key)
                self.assertTrue(self.store.invalidate_message(key, 1, deleted=deleted))
                self.assertFalse(self.store.is_current(snapshot))
                self.assertFalse(self.store.ensure_dialog(key))
                current = self.store.snapshot(key)
                self.assertEqual((current.summary, current.initial), ("", ()))
                self.assertEqual([e.text for e in current.recent], ["keep"])
                if not deleted:
                    self.assertTrue(self.store.remember(key, 1, "human", "corrected"))

    def test_clear_retains_initialization_and_sequence_after_restart(self):
        self.archive(1, "old archive")
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 2, "human", "old memory")
        self.assertTrue(self.mutate(clear_memory=True))
        restarted = memory.DialogStore()
        self.assertFalse(restarted.ensure_dialog(self.key))
        current = restarted.snapshot(self.key)
        self.assertEqual((current.summary, current.initial, current.recent), ("", (), ()))
        self.assertTrue(restarted.remember(self.key, 3, "human", "fresh"))
        self.assertEqual(restarted.snapshot(self.key).recent[0].sequence, 2)

    def test_exclusion_invalidates_ai_but_preserves_owner_export(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, "human", "retained")
        before = self.store.snapshot(self.key)
        self.assertTrue(self.mutate(excluded=True))
        self.assertFalse(self.store.is_current(before))
        current = self.store.export_snapshot(self.key)
        self.assertTrue(current.excluded)
        self.assertFalse(self.store.is_current(current))
        self.assertTrue(self.store.is_current(current, allow_excluded=True))
        self.assertFalse(self.store.remember(self.key, 2, "human", "excluded input"))
        self.assertFalse(self.store.commit_summary(current, "excluded analysis"))
        self.assertEqual([e.text for e in current.recent], ["retained"])
        self.assertTrue(self.mutate(command=self.command(2), excluded=False))
        self.assertTrue(self.store.is_current(self.store.snapshot(self.key)))

    def test_original_command_ids_global_and_dialog_share_atomic_watermark(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.mutate(command=self.command(10), mode="luna"))
        self.assertFalse(self.store.mutate_options(self.command(10), expected_revision=0, mode="sol"))
        self.assertFalse(self.store.mutate_options(self.command(9), expected_revision=0, delay_seconds=7))
        self.assertTrue(self.store.mutate_options(self.command(11), expected_revision=0, mode="sol"))
        self.assertFalse(self.mutate(command=self.command(10), excluded=True))
        current = self.store.snapshot(self.key)
        self.assertEqual((current.mode, current.global_mode, current.excluded), ("luna", "sol", False))

    def test_stale_cas_command_is_consumed_and_cannot_be_replayed_after_refresh(self):
        self.store.ensure_dialog(self.key)
        before = self.store.snapshot(self.key)
        self.store.remember(self.key, 1, "human", "changed")
        self.assertFalse(self.store.mutate_dialog(self.key, self.command(20),
            expected_revision=before.revision, expected_global_revision=0, mode="sol"))
        self.assertFalse(self.mutate(command=self.command(20), mode="sol"))
        self.assertTrue(self.mutate(command=self.command(21), mode="luna"))
        self.assertFalse(self.store.mutate_options(self.command(22), expected_revision=99, mode="sol"))
        self.assertFalse(self.store.mutate_options(self.command(22), expected_revision=0, mode="sol"))

    def test_options_and_watermarks_persist_and_owner_switch_does_not_share_settings(self):
        self.assertTrue(self.store.mutate_options(self.command(12), expected_revision=0,
                                               mode="sol", delay_seconds=8, owner_pause_seconds=945))
        restarted = memory.DialogStore()
        self.assertEqual(restarted.get_options(101), memory.GlobalOptions(101, 1, "sol", "normal", 8, 945))
        self.assertFalse(restarted.mutate_options(self.command(12), expected_revision=1, mode="luna"))
        storage.set_setting("owner_user_id", "404")
        self.assertEqual(restarted.get_options(404), memory.GlobalOptions(404))

    def test_command_identity_options_and_timing_fail_closed(self):
        self.store.ensure_dialog(self.key)
        for command in (self.command(owner_id=404), self.command(chat_id=202), self.command(bot_id=True),
                        self.command(message_id=0)):
            with self.assertRaises(memory.DialogMemoryError):
                self.store.mutate_options(command, expected_revision=0, mode="luna")
        for changes in ({"mode": "grok"}, {"mode": []}, {"style": {}}, {"style": "malicious"}, {"delay_seconds": float("nan")},
                        {"delay_seconds": 0}, {"owner_pause_seconds": 3601}, {"delay_seconds": True}):
            with self.assertRaises(memory.DialogMemoryError):
                self.store.mutate_options(self.command(), expected_revision=0, **changes)
        self.assertEqual(self.store.get_options(101), memory.GlobalOptions(101))
        self.assertEqual(self.query("SELECT * FROM dialog_commands"), [])

    def test_harsh_style_applies_only_to_selected_dialog_and_invalidates_its_snapshot(self):
        other_key = replace(self.key, chat_id=203)
        self.store.ensure_dialog(self.key)
        self.store.ensure_dialog(other_key)
        before = self.store.snapshot(self.key)
        other = self.store.snapshot(other_key)
        self.assertTrue(self.mutate(style="harsh"))
        self.assertFalse(self.store.is_current(before))
        self.assertTrue(self.store.is_current(other))
        self.assertEqual(self.store.snapshot(self.key).style, "aggressive_mock")
        self.assertEqual(self.store.snapshot(other_key).style, "normal")
        self.assertTrue(self.mutate(command=self.command(2), style="normal"))
        with self.assertRaises(memory.DialogMemoryError):
            self.store.mutate_options(self.command(3), expected_revision=0, style="harsh")

    def test_legacy_global_harsh_is_never_inherited_by_existing_or_new_dialog(self):
        self.store.ensure_dialog(self.key)
        self.query("INSERT INTO dialog_options(owner_id,style) VALUES(101,'harsh')")
        self.assertEqual(self.store.get_options(101).style, "normal")
        self.assertEqual(self.store.snapshot(self.key).style, "normal")
        other = replace(self.key, chat_id=203)
        self.store.ensure_dialog(other)
        self.assertEqual(self.store.snapshot(other).style, "normal")

    def test_list_is_known_owner_dialogs_stable_bounded_page(self):
        for chat in range(200, 225):
            self.store.ensure_dialog(replace(self.key, chat_id=chat))
        first = self.store.list_dialogs(101, limit=8)
        second = self.store.list_dialogs(101, limit=8, offset=8)
        self.assertEqual([s.key.chat_id for s in first], list(range(224, 216, -1)))
        self.assertEqual([s.key.chat_id for s in second], list(range(216, 208, -1)))
        self.assertEqual(len(self.store.list_dialogs(101)), 20)
        for limit, offset in ((21, 0), (0, 0), (True, 0), (8, -1), (8, 10001)):
            with self.assertRaises(memory.DialogMemoryError):
                self.store.list_dialogs(101, limit=limit, offset=offset)

    def test_sql_failure_has_fixed_safe_error_and_no_partial_command(self):
        self.store.ensure_dialog(self.key)
        self.query("""CREATE TRIGGER synthetic_fail BEFORE UPDATE ON dialog_memory
            BEGIN SELECT RAISE(ABORT,'secret-path-token-synthetic'); END""")
        with self.assertRaisesRegex(memory.DialogMemoryError, "^dialog_memory_unavailable$"):
            self.mutate(mode="sol")
        self.assertEqual(self.query("SELECT * FROM dialog_commands"), [])
        self.assertEqual(self.store.snapshot(self.key).mode, "auto")


if __name__ == "__main__":
    unittest.main()
