"""Owner provisioning regression tests using synthetic IDs and temporary SQLite."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sqlite3
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts import provision_owner


class OwnerProvisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "nested" / "secretary.db"

    def settings(self):
        with closing(sqlite3.connect(self.database)) as db:
            return dict(db.execute("SELECT key, value FROM settings"))

    def save_owner(self, value):
        provision_owner.storage.initialize_storage(self.database)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO settings (key, value) VALUES ('owner_user_id', ?)", (value,))

    def test_creates_selected_database_with_owner_only_and_canonical_schema(self):
        original_path = provision_owner.storage.DB_PATH
        self.assertTrue(provision_owner.provision_owner(101, self.database))
        self.assertEqual(self.settings(), {"owner_user_id": "101"})
        self.assertEqual(provision_owner.storage.DB_PATH, original_path)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 0)

    def test_same_owner_is_idempotent_and_keeps_other_settings(self):
        provision_owner.provision_owner(101, self.database)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO settings (key, value) VALUES ('notification_chat_id', '202')")
        self.assertFalse(provision_owner.provision_owner(101, self.database))
        self.assertEqual(self.settings(), {"owner_user_id": "101", "notification_chat_id": "202"})

    def test_different_owner_is_never_replaced(self):
        provision_owner.provision_owner(101, self.database)
        with self.assertRaises(provision_owner.OwnerProvisionError):
            provision_owner.provision_owner(202, self.database)
        self.assertEqual(self.settings(), {"owner_user_id": "101"})

    def test_corrupt_owner_is_never_replaced(self):
        for index, value in enumerate(["", "invalid", "-1", "0", " 101", "+101", "00101", "101.0"]):
            with self.subTest(value=value):
                db_path = Path(self.temp.name) / f"corrupt-{index}.db"
                provision_owner.storage.initialize_storage(db_path)
                with closing(sqlite3.connect(db_path)) as db, db:
                    db.execute("INSERT INTO settings (key, value) VALUES ('owner_user_id', ?)", (value,))
                with self.assertRaises(provision_owner.OwnerProvisionError):
                    provision_owner.provision_owner(101, db_path)
                with closing(sqlite3.connect(db_path)) as db:
                    self.assertEqual(db.execute("SELECT value FROM settings WHERE key = 'owner_user_id'").fetchone()[0], value)

    def test_invalid_ids_fail_before_creating_database(self):
        for value in [0, -1, True, False, 1.5, "101", None]:
            with self.subTest(value=value):
                with self.assertRaises(provision_owner.OwnerProvisionError):
                    provision_owner.provision_owner(value, self.database)
                self.assertFalse(self.database.exists())

    def test_uses_application_default_path_when_database_is_omitted(self):
        with patch.object(provision_owner.storage, "DB_PATH", self.database):
            provision_owner.provision_owner(101)
        self.assertEqual(self.settings(), {"owner_user_id": "101"})

    def test_simultaneous_owners_cannot_replace_each_other(self):
        barrier = Barrier(2)

        def claim(user_id):
            barrier.wait(timeout=10)
            try:
                return provision_owner.provision_owner(user_id, self.database)
            except provision_owner.OwnerProvisionError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, [101, 202]))
        self.assertCountEqual(results, [True, "conflict"])
        self.assertIn(self.settings()["owner_user_id"], ["101", "202"])

    def test_cli_status_does_not_echo_id_or_database_path(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = provision_owner.main(["--owner-user-id", "101", "--database", str(self.database)])
        self.assertEqual(result, 0)
        self.assertIn("Initial owner configured.", stdout.getvalue())
        self.assertNotIn("101", stdout.getvalue() + stderr.getvalue())
        self.assertNotIn(str(self.database), stdout.getvalue() + stderr.getvalue())

    def test_cli_rejects_replacement_without_echoing_ids(self):
        self.save_owner("101")
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            result = provision_owner.main(["--owner-user-id", "202", "--database", str(self.database)])
        self.assertEqual(result, 1)
        self.assertIn("refusing to replace", stderr.getvalue())
        self.assertNotIn("101", stderr.getvalue())
        self.assertNotIn("202", stderr.getvalue())
        self.assertEqual(self.settings(), {"owner_user_id": "101"})


if __name__ == "__main__":
    unittest.main()
