"""Durable timed modes on real temporary SQLite; no Telegram, AI or secrets."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dialog_memory as memory
import storage


class GrokExpiryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "synthetic.db"
        guard = patch.object(storage, "DB_PATH", self.path)
        guard.start()
        self.addCleanup(guard.stop)
        for target in ("socket.create_connection", "socket.socket.connect", "socket.getaddrinfo"):
            guard = patch(target, side_effect=AssertionError("offline only"))
            guard.start()
            self.addCleanup(guard.stop)
        storage.initialize_storage()
        storage.set_setting("owner_user_id", "101")
        self.now = 10000.0
        self.store = memory.DialogStore(clock=lambda: self.now)
        self.key = memory.DialogKey(101, "synthetic-business", 202)
        self.command_id = 0

    def query(self, sql, parameters=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, parameters).fetchall()

    def command(self, number=None):
        self.command_id = self.command_id + 1 if number is None else number
        return memory.OwnerCommand(303, 101, 101, self.command_id)

    def change(self, key=None, *, command=None, **changes):
        key = key or self.key
        snapshot = self.store.snapshot(key)
        return self.store.mutate_dialog(key, command or self.command(),
            expected_revision=snapshot.revision,
            expected_global_revision=snapshot.global_revision, **changes)

    def test_three_distinct_styles_expire_at_exact_twenty_minute_boundary(self):
        self.assertEqual(memory.GROK_STYLES, {"mock", "aggressive", "aggressive_mock"})
        self.assertEqual(memory.STYLES, {"normal", *memory.GROK_STYLES})
        for index, style in enumerate(sorted(memory.GROK_STYLES)):
            with self.subTest(style=style):
                key = replace(self.key, chat_id=202 + index)
                self.now = 10000.0
                self.store.ensure_dialog(key)
                self.assertTrue(self.change(key, style=style))
                before = self.store.snapshot(key)
                self.assertEqual((before.style, before.grok_expires_at), (style, 11200.0))
                self.now = 11199.999
                self.assertTrue(self.store.is_current(before))
                self.assertEqual(self.store.snapshot(key).style, style)
                self.now = 11200.0
                self.assertFalse(self.store.is_current(before))
                self.assertFalse(self.store.commit_summary(before, "expired style must not be saved"))
                after = self.store.snapshot(key)
                self.assertEqual((after.style, after.revision, after.grok_expires_at),
                                 ("normal", before.revision, 11200.0))
                self.assertTrue(self.store.is_current(after))

    def test_export_and_page_use_same_expiry_without_extending_it(self):
        self.store.ensure_dialog(self.key)
        self.store.remember(self.key, 1, "human", "synthetic retained text")
        self.assertTrue(self.change(style="mock"))
        self.now += 1199
        active = self.store.export_snapshot(self.key)
        self.assertEqual(self.store.list_dialogs(101)[0].style, "mock")
        self.assertTrue(self.store.is_current(active, allow_excluded=True))
        self.now += 1
        self.assertFalse(self.store.is_current(active, allow_excluded=True))
        exported = self.store.export_snapshot(self.key)
        self.assertEqual(exported.style, "normal")
        self.assertEqual(self.store.list_dialogs(101)[0].style, "normal")
        self.assertEqual(exported.grok_expires_at, 11200.0)
        self.assertEqual([e.text for e in exported.recent], ["synthetic retained text"])

    def test_restart_initialization_and_reads_do_not_restart_timer(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.change(style="aggressive"))
        self.now += 1100
        restarted = memory.DialogStore(clock=lambda: self.now)
        restarted.initialize(101)
        restarted.initialize(101)
        self.assertFalse(restarted.ensure_dialog(self.key))
        current = restarted.snapshot(self.key)
        self.assertEqual((current.style, current.grok_expires_at), ("aggressive", 11200.0))
        self.now += 100
        self.assertEqual(restarted.snapshot(self.key).style, "normal")
        another = memory.DialogStore(clock=lambda: self.now)
        self.assertEqual(another.snapshot(self.key).style, "normal")
        self.assertEqual(another.snapshot(self.key).grok_expires_at, 11200.0)

    def test_regular_changes_remember_summary_and_clear_do_not_extend_expiry(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.change(style="aggressive_mock"))
        self.now += 300
        self.assertTrue(self.change(mode="sol"))
        self.store.remember(self.key, 1, "human", "new text")
        self.assertTrue(self.store.commit_summary(self.store.snapshot(self.key), "brief"))
        self.assertTrue(self.change(clear_memory=True))
        self.assertTrue(self.change(excluded=True))
        self.assertTrue(self.change(excluded=False))
        self.assertEqual(self.store.snapshot(self.key).grok_expires_at, 11200.0)
        self.now = 11200.0
        self.assertEqual(self.store.snapshot(self.key).style, "normal")

    def test_new_explicit_selection_gets_own_timer_but_repeated_command_does_not(self):
        self.store.ensure_dialog(self.key)
        command = self.command()
        self.assertTrue(self.change(style="mock", command=command))
        self.now += 100
        self.assertFalse(self.change(style="mock", command=command))
        self.assertEqual(self.store.snapshot(self.key).grok_expires_at, 11200.0)
        old = self.store.snapshot(self.key)
        self.assertTrue(self.change(style="aggressive"))
        self.assertEqual(self.store.snapshot(self.key).grok_expires_at, 11300.0)
        self.assertFalse(self.store.is_current(old))
        self.now = 11300.0
        self.assertTrue(self.change(style="aggressive"))
        self.assertEqual(self.store.snapshot(self.key).grok_expires_at, 12500.0)

    def test_stop_clears_expiry_and_isolated_other_dialog_does_not_change(self):
        self.store.ensure_dialog(self.key)
        other = replace(self.key, chat_id=204)
        self.store.ensure_dialog(other)
        other_before = self.store.snapshot(other)
        self.assertTrue(self.change(style="harsh"))
        self.assertEqual(self.store.snapshot(self.key).style, "aggressive_mock")
        self.assertTrue(self.store.is_current(other_before))
        self.assertEqual(self.store.snapshot(other).grok_expires_at, 0)
        self.assertTrue(self.change(style="normal"))
        stopped = self.store.snapshot(self.key)
        self.assertEqual((stopped.style, stopped.grok_expires_at), ("normal", 0))
        self.now += 1300
        self.assertTrue(self.store.is_current(stopped))

    def test_exclusion_keeps_its_timer_and_expired_export_is_owner_only(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.change(style="mock", excluded=True))
        active = self.store.export_snapshot(self.key)
        self.assertFalse(self.store.is_current(active))
        self.assertTrue(self.store.is_current(active, allow_excluded=True))
        self.now += 1200
        self.assertFalse(self.store.is_current(active, allow_excluded=True))
        expired = self.store.export_snapshot(self.key)
        self.assertEqual(expired.style, "normal")
        self.assertTrue(self.store.is_current(expired, allow_excluded=True))
        storage.set_setting("owner_user_id", "404")
        self.assertFalse(self.store.is_current(expired, allow_excluded=True))
        with self.assertRaises(memory.DialogMemoryError):
            self.store.snapshot(self.key)

    def test_upgrade_from_old_schema_disables_only_legacy_style_once(self):
        # Reproduce the previous two tables before any DialogStore access.
        self.query("""CREATE TABLE dialog_memory (
            owner_id INTEGER NOT NULL, connection_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,last_sequence INTEGER NOT NULL DEFAULT 0,
            covered_through INTEGER NOT NULL DEFAULT 0,summary TEXT NOT NULL DEFAULT '',
            initial TEXT NOT NULL DEFAULT '[]',label TEXT NOT NULL DEFAULT '',
            mode TEXT NOT NULL DEFAULT 'auto',style TEXT NOT NULL DEFAULT 'normal',
            excluded INTEGER NOT NULL DEFAULT 0,PRIMARY KEY(owner_id,connection_id,chat_id))""")
        self.query("""CREATE TABLE dialog_options (owner_id INTEGER PRIMARY KEY,
            revision INTEGER NOT NULL DEFAULT 0,mode TEXT NOT NULL DEFAULT 'auto',
            style TEXT NOT NULL DEFAULT 'normal',delay_seconds REAL NOT NULL DEFAULT 6,
            owner_pause_seconds REAL NOT NULL DEFAULT 30)""")
        self.query("INSERT INTO dialog_options VALUES(101,7,'sol','normal',8,30)")
        self.query("""INSERT INTO dialog_memory(owner_id,connection_id,chat_id,revision,style,summary)
            VALUES(101,'synthetic-business',202,4,'harsh','preserved memory')""")
        self.query("""INSERT INTO dialog_memory(owner_id,connection_id,chat_id,revision,mode,excluded)
            VALUES(101,'synthetic-business',204,8,'luna',1)""")
        self.store.initialize(101)
        current = self.store.snapshot(self.key)
        self.assertEqual((current.style, current.grok_expires_at, current.revision,
                          current.summary, current.owner_pause_seconds),
                         ("normal", 0, 5, "preserved memory", 900))
        self.assertEqual(self.store.get_options(101), memory.GlobalOptions(101,7,"sol","normal",8,900))
        other = self.store.snapshot(replace(self.key, chat_id=204))
        self.assertEqual((other.revision, other.mode, other.excluded), (8,"luna",True))
        self.assertEqual(self.query("SELECT owner_pause_seconds FROM dialog_options"), [(30.0,)])
        restarted = memory.DialogStore(clock=lambda: self.now)
        restarted.initialize(101)
        self.assertEqual(restarted.snapshot(self.key).revision, 5)
        self.assertTrue(self.change(style="mock"))
        self.assertEqual(memory.DialogStore(clock=lambda: self.now).snapshot(self.key).style, "mock")

    def test_migration_failure_rolls_back_column_style_and_revision(self):
        # Isolate a second old-schema database, keeping the original proven state.
        original = self.path
        self.path = self.path.with_name("failed-upgrade.db")
        with patch.object(storage, "DB_PATH", self.path):
            storage.initialize_storage()
            storage.set_setting("owner_user_id", "101")
            self.query("""CREATE TABLE dialog_memory(owner_id INTEGER,connection_id TEXT,
                chat_id INTEGER,revision INTEGER,style TEXT)""")
            self.query("INSERT INTO dialog_memory VALUES(101,'synthetic-business',202,4,'harsh')")
            self.query("""CREATE TRIGGER synthetic_fail BEFORE UPDATE ON dialog_memory
                BEGIN SELECT RAISE(ABORT,'synthetic-private-detail'); END""")
            with self.assertRaisesRegex(memory.DialogMemoryError, "^dialog_memory_unavailable$"):
                memory.DialogStore(clock=lambda: self.now).initialize(101)
            self.assertNotIn("grok_expires_at", [row[1] for row in self.query("PRAGMA table_info(dialog_memory)")])
            self.assertEqual(self.query("SELECT revision,style FROM dialog_memory"), [(4,"harsh")])
        self.path = original

    def test_pause_has_nine_hundred_second_minimum_and_preserves_larger_value(self):
        self.assertEqual(memory.GlobalOptions(101).owner_pause_seconds, 900)
        self.assertEqual(self.store.get_options(101).owner_pause_seconds, 900)
        for value in (0, 30, 899.99, True, "900", float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(memory.DialogMemoryError):
                self.store.mutate_options(self.command(), expected_revision=0, owner_pause_seconds=value)
        self.assertTrue(self.store.mutate_options(self.command(), expected_revision=0,
                                                mode="luna", delay_seconds=7, owner_pause_seconds=1800))
        options = memory.DialogStore(clock=lambda: self.now).get_options(101)
        self.assertEqual((options.owner_pause_seconds, options.mode, options.delay_seconds), (1800,"luna",7))

    def test_invalid_clock_or_deadline_cannot_authorize_or_extend_active_mode(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.change(style="mock"))
        before = self.store.snapshot(self.key)
        for bad in (None, True, "10000", -1, float("nan"), float("inf")):
            with self.subTest(clock=bad):
                broken = memory.DialogStore(clock=lambda value=bad: value)
                self.assertFalse(broken.is_current(before))
                with self.assertRaisesRegex(memory.DialogMemoryError, "^invalid_dialog_clock$"):
                    broken.snapshot(self.key)
                with self.assertRaises(memory.DialogMemoryError):
                    broken.mutate_dialog(self.key, self.command(), expected_revision=before.revision,
                        expected_global_revision=before.global_revision, style="aggressive")
                self.assertEqual(self.store.snapshot(self.key), before)
        self.now = 9999.0
        self.assertEqual(self.store.snapshot(self.key).style, "normal")
        self.assertFalse(self.store.is_current(before))
        self.now = 10000.0
        for expires in (0, -1, "malformed", float("inf"), 9999999999):
            with self.subTest(deadline=expires):
                self.query("UPDATE dialog_memory SET grok_expires_at=?", (expires,))
                self.assertEqual(self.store.snapshot(self.key).style, "normal")
                self.assertFalse(self.store.is_current(before))

    def test_forged_style_or_deadline_snapshot_cannot_commit_summary(self):
        self.store.ensure_dialog(self.key)
        self.assertTrue(self.change(style="aggressive"))
        snapshot = self.store.snapshot(self.key)
        for forged in (replace(snapshot, style="mock"), replace(snapshot, style="normal"),
                       replace(snapshot, grok_expires_at=99999999)):
            self.assertFalse(self.store.is_current(forged))
            self.assertFalse(self.store.commit_summary(forged, "must not be committed"))
        self.assertTrue(self.store.commit_summary(snapshot, "authorized synthetic summary"))


if __name__ == "__main__":
    unittest.main()
