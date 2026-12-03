"""Synthetic SQLite/identity tests only; no Telegram, keys, provider or network."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from owner_context import (MAX_CONTEXT_CHARS, OwnerContextIdentity,
                           OwnerContextRejected, OwnerContextStore)


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-context.db"
        self.owner = 101
        self.identity = OwnerContextIdentity(101, 101)
        self.factory = Mock(side_effect=lambda: sqlite3.connect(self.path, timeout=5))
        self.store = OwnerContextStore(self.factory, lambda: self.owner)
        for target in ("socket.create_connection", "socket.socket.connect"):
            network = patch(target, side_effect=AssertionError("Offline test"))
            network.start()
            self.addCleanup(network.stop)
        self.store.initialize(self.identity)
        self.factory.reset_mock()

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT owner_id, context_text FROM owner_context ORDER BY owner_id").fetchall()

    def watermarks(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT owner_id,bot_id,chat_id,message_id FROM owner_context_commands ORDER BY owner_id,bot_id").fetchall()

    def test_constructor_performs_no_lookup_or_io(self):
        factory, owner = Mock(), Mock()
        OwnerContextStore(factory, owner)
        factory.assert_not_called()
        owner.assert_not_called()

    def test_read_before_optional_schema_initialization_has_no_schema_or_watermark_write(self):
        path = Path(self.temp.name) / "empty-synthetic.db"
        statements = []
        def connect():
            db = sqlite3.connect(path)
            db.set_trace_callback(statements.append)
            return db
        store = OwnerContextStore(connect, lambda: self.owner)
        self.assertIsNone(store.get(self.identity))
        self.assertNotIn("BEGIN IMMEDIATE", statements)
        self.assertFalse(any("CREATE" in statement or "INSERT" in statement for statement in statements))
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(), [])

    def test_roundtrip_preserves_exact_text_and_replaces_one_row_after_reopen(self):
        text = "  Synthetic owner-written context.\nNo inferred facts.\t "
        self.assertIsNone(self.store.get(self.identity))
        self.assertEqual(self.store.set(self.identity, text), len(text))
        reopened = OwnerContextStore(self.factory, lambda: self.owner)
        self.assertEqual(reopened.get(self.identity), text)
        reopened.set(self.identity, "Replacement supplied by owner")
        self.assertEqual(self.rows(), [(101, "Replacement supplied by owner")])

    def test_unauthorized_identities_cannot_initialize_read_write_or_clear(self):
        identities = [OwnerContextIdentity(202, 202), replace(self.identity, chat_type="group"),
                      replace(self.identity, chat_id=202), replace(self.identity, user_is_bot=True),
                      replace(self.identity, update_kind="edited_message"),
                      replace(self.identity, update_kind="business_message"),
                      replace(self.identity, business_connection_id="synthetic-connection"),
                      replace(self.identity, sender_business_bot_id=999),
                      replace(self.identity, user_id=True), None]
        for identity in identities:
            for method, args in ((self.store.initialize, ()), (self.store.get, ()),
                                 (self.store.set, ("Synthetic",)), (self.store.clear, ())):
                with self.subTest(identity=identity, method=method.__name__), self.assertRaisesRegex(
                        OwnerContextRejected, "^owner_context_denied$"):
                    method(identity, *args)
        self.factory.assert_not_called()
        self.assertEqual(self.rows(), [])

    def test_missing_malformed_or_throwing_owner_fails_before_context_connection(self):
        for owner in (None, True, 0, -1, 2**63, "101"):
            self.owner = owner
            with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_denied$"):
                self.store.get(self.identity)
        self.store.registered_owner = Mock(side_effect=RuntimeError("PRIVATE-SYNTHETIC-DETAIL"))
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_denied$"):
            self.store.set(self.identity, "Synthetic")
        self.factory.assert_not_called()

    def test_owner_change_isolates_reads_and_clear_removes_only_current_owners_row(self):
        self.store.set(self.identity, "Owner 101 synthetic context")
        self.owner = 202
        second = OwnerContextIdentity(202, 202)
        with self.assertRaises(OwnerContextRejected):
            self.store.get(self.identity)
        self.assertIsNone(self.store.get(second))
        self.store.set(second, "Owner 202 synthetic context")
        self.assertTrue(self.store.clear(second))
        self.assertFalse(self.store.clear(second))
        self.assertEqual(self.rows(), [(101, "Owner 101 synthetic context")])
        self.owner = 101
        self.assertEqual(self.store.get(self.identity), "Owner 101 synthetic context")

    def test_input_raw_limit_empty_invalid_unicode_do_not_open_database_or_destroy_old(self):
        self.store.set(self.identity, "Existing synthetic context")
        self.factory.reset_mock()
        for text in (None, "", " \n\t", "x" * 12001, " " * 12000 + "x", "bad\ud800text"):
            with self.subTest(length=len(text) if isinstance(text, str) else None), self.assertRaisesRegex(
                    OwnerContextRejected, "^invalid_owner_context$"):
                self.store.set(self.identity, text)
        self.factory.assert_not_called()
        self.assertEqual(self.rows(), [(101, "Existing synthetic context")])
        boundary = "\U0001f642" * MAX_CONTEXT_CHARS
        self.store.set(self.identity, boundary)
        self.assertEqual(self.store.get(self.identity), boundary)

    def test_sql_error_rolls_back_overwrite_and_redacts_exception_and_logs(self):
        original = "Existing synthetic context"
        self.store.set(self.identity, original)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER stop_overwrite AFTER UPDATE ON owner_context
                BEGIN SELECT RAISE(ABORT, 'PRIVATE-SYNTHETIC-CONTEXT'); END""")
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output), self.assertRaisesRegex(
                OwnerContextRejected, "^owner_context_unavailable$") as caught:
            self.store.set(self.identity, "New synthetic text")
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("PRIVATE", str(caught.exception))
        self.assertEqual(self.rows(), [(101, original)])

    def test_commit_failure_rolls_back_without_partial_overwrite(self):
        self.store.set(self.identity, "Original")
        class BrokenCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("PRIVATE-SYNTHETIC-COMMIT-FAILURE")
        self.store.connect = lambda: sqlite3.connect(self.path, factory=BrokenCommit)
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_unavailable$"):
            self.store.set(self.identity, "Replacement")
        self.assertEqual(self.rows(), [(101, "Original")])

    def test_noop_commit_autocommit_mode_rejected_before_reporting_save(self):
        self.store.set(self.identity, "Original")
        self.store.connect = lambda: sqlite3.connect(self.path, autocommit=True)
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_connection_invalid$"):
            self.store.set(self.identity, "Replacement")
        self.assertEqual(self.rows(), [(101, "Original")])

    def test_owner_change_before_query_denies_without_mutation(self):
        self.store.set(self.identity, "Original")
        self.store.registered_owner = Mock(side_effect=[101, 101, 202])
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_denied$"):
            self.store.set(self.identity, "Replacement")
        self.assertEqual(self.rows(), [(101, "Original")])

    def test_owner_change_after_write_rolls_back_and_after_read_prevents_return(self):
        self.store.set(self.identity, "Original")
        self.store.registered_owner = Mock(side_effect=[101, 101, 101, 202])
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_denied$"):
            self.store.set(self.identity, "Replacement")
        self.assertEqual(self.rows(), [(101, "Original")])
        self.store.registered_owner = Mock(side_effect=[101, 101, 202])
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_denied$"):
            self.store.get(self.identity)

    def test_concurrent_setters_leave_exactly_one_complete_context(self):
        values = [f"Synthetic {number}: " + str(number) * 10000 for number in range(6)]
        with ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(lambda text: self.store.set(self.identity, text), values))
        self.assertEqual(results, [len(text) for text in values])
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertIn(rows[0][1], values)

    def test_schema_blocks_direct_oversized_write_and_parameterized_text_is_inert(self):
        text = "'); DELETE FROM owner_context; -- synthetic text https://example.invalid/"
        self.store.set(self.identity, text)
        self.assertEqual(self.store.get(self.identity), text)
        with closing(sqlite3.connect(self.path)) as db, db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE owner_context SET context_text = ?", ("x" * 12001,))
        self.assertEqual(self.rows(), [(101, text)])

    def test_get_rejects_corrupt_oversized_legacy_record(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA ignore_check_constraints = ON")
            db.execute("INSERT INTO owner_context VALUES (?,?)", (101, "x" * 48001))
        with self.assertRaisesRegex(OwnerContextRejected, "^invalid_owner_context$"):
            self.store.get(self.identity)

    def test_ordered_commands_keep_clear_tombstone_and_allow_only_newer_mutations(self):
        self.assertTrue(self.store.set_command(self.identity, "A", bot_id=999, message_id=100))
        self.assertTrue(self.store.clear_command(self.identity, bot_id=999, message_id=101))
        reopened = OwnerContextStore(self.factory, lambda: self.owner)
        self.assertFalse(reopened.set_command(self.identity, "A", bot_id=999, message_id=100))
        self.assertFalse(reopened.clear_command(self.identity, bot_id=999, message_id=101))
        self.assertIsNone(reopened.get(self.identity))
        self.assertEqual(self.watermarks(), [(101, 999, 101, 101)])
        self.assertTrue(reopened.set_command(self.identity, "B", bot_id=999, message_id=102))
        self.assertEqual(self.rows(), [(101, "B")])
        self.assertEqual(self.watermarks(), [(101, 999, 101, 102)])

    def test_ordered_mutations_authorize_and_validate_ids_before_connect(self):
        self.store.set_command(self.identity, "Original", bot_id=999, message_id=100)
        self.factory.reset_mock()
        wrong = OwnerContextIdentity(202, 202)
        for identity in (wrong, replace(self.identity, chat_type="group"), replace(self.identity, update_kind="business_message")):
            with self.assertRaisesRegex(OwnerContextRejected, "owner_context_denied"):
                self.store.set_command(identity, "Wrong", bot_id=999, message_id=101)
            with self.assertRaisesRegex(OwnerContextRejected, "owner_context_denied"):
                self.store.clear_command(identity, bot_id=999, message_id=101)
        for value in (True, -1, 0, "101", 2**63):
            with self.assertRaisesRegex(OwnerContextRejected, "invalid_context_command_identity"):
                self.store.clear_command(self.identity, bot_id=999, message_id=value)
            with self.assertRaisesRegex(OwnerContextRejected, "invalid_context_command_identity"):
                self.store.set_command(self.identity, "Wrong", bot_id=value, message_id=101)
        self.factory.assert_not_called()
        self.assertEqual(self.rows(), [(101, "Original")])
        self.assertEqual(self.watermarks(), [(101, 999, 101, 100)])

    def test_failed_watermark_update_rolls_back_set_and_clear_together(self):
        self.store.set_command(self.identity, "Original", bot_id=999, message_id=100)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TRIGGER abort_watermark AFTER UPDATE ON owner_context_commands
                BEGIN SELECT RAISE(ABORT, 'PRIVATE-SYNTHETIC-WATERMARK'); END""")
        for operation in (lambda: self.store.set_command(self.identity, "Replacement", bot_id=999, message_id=101),
                          lambda: self.store.clear_command(self.identity, bot_id=999, message_id=101)):
            with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_unavailable$"):
                operation()
            self.assertEqual(self.rows(), [(101, "Original")])
            self.assertEqual(self.watermarks(), [(101, 999, 101, 100)])

    def test_command_commit_failure_preserves_both_data_and_watermark(self):
        self.store.set_command(self.identity, "Original", bot_id=999, message_id=100)
        class BrokenCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError("PRIVATE-SYNTHETIC-COMMIT")
        self.store.connect = lambda: sqlite3.connect(self.path, factory=BrokenCommit)
        with self.assertRaisesRegex(OwnerContextRejected, "^owner_context_unavailable$"):
            self.store.clear_command(self.identity, bot_id=999, message_id=101)
        self.assertEqual(self.rows(), [(101, "Original")])
        self.assertEqual(self.watermarks(), [(101, 999, 101, 100)])

    def test_concurrent_ordered_commands_finish_at_highest_id_and_duplicate_once(self):
        def apply(number):
            if number % 2:
                return self.store.clear_command(self.identity, bot_id=999, message_id=number)
            return self.store.set_command(self.identity, f"Synthetic {number}", bot_id=999, message_id=number)
        with ThreadPoolExecutor(max_workers=6) as workers:
            list(workers.map(apply, [104, 101, 100, 105, 102, 103]))
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.watermarks(), [(101, 999, 101, 105)])
        with ThreadPoolExecutor(max_workers=6) as workers:
            results = list(workers.map(lambda _: apply(106), range(6)))
        self.assertEqual(results.count(True), 1)
        self.assertEqual(self.rows(), [(101, "Synthetic 106")])
        self.assertEqual(self.watermarks(), [(101, 999, 101, 106)])

    def test_command_watermarks_are_scoped_to_owner_bot_chat_and_get_does_not_advance(self):
        self.store.set_command(self.identity, "First", bot_id=999, message_id=100)
        self.assertEqual(self.store.get(self.identity), "First")
        self.assertEqual(self.watermarks(), [(101, 999, 101, 100)])
        self.store.set_command(self.identity, "Second bot", bot_id=888, message_id=1)
        self.owner = 202
        other = OwnerContextIdentity(202, 202)
        self.store.clear_command(other, bot_id=999, message_id=1)
        self.assertEqual(self.rows(), [(101, "Second bot")])
        self.assertEqual(self.watermarks(), [(101, 888, 101, 1), (101, 999, 101, 100), (202, 999, 202, 1)])


if __name__ == "__main__":
    unittest.main()
