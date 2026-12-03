import hashlib
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import owner_journal as journal
import storage


class OwnerJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'synthetic.db'
        patcher = patch.object(storage, 'DB_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        self.guard = lambda: True

    def begin(self, kind='summary'):
        return journal.begin(101, kind, guard=self.guard)

    def read(self, **kwargs):
        return journal.read(101, guard=self.guard, summaries=True, **kwargs)

    def test_rendered_parts_stored_as_plain_text_and_read_does_not_write(self):
        key = self.begin()
        journal.ready(101, key, ['<b>Суть</b> &lt;script&gt; &amp; 🙂', '<code>Детали</code>'], guard=self.guard)
        journal.finish(101, key, 'delivered', guard=self.guard)
        before = hashlib.sha256(self.path.read_bytes()).digest()
        listing, = self.read()
        self.assertNotIn('text', listing)
        detail, = self.read(entry_id=key)
        self.assertEqual(detail['text'], 'Суть <script> & 🙂\n\nДетали')
        self.assertEqual(detail['status'], 'delivered')
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), before)

    def test_wrong_owner_and_revoked_guard_cannot_read_or_write(self):
        key = self.begin()
        with self.assertRaises(journal.JournalDenied):
            journal.read(202, guard=self.guard)
        with self.assertRaises(journal.JournalDenied):
            journal.ready(101, key, ['private'], guard=lambda: False)
        self.assertEqual(self.read(entry_id=key)[0]['text'], '')
        storage.set_setting('owner_user_id', 202)
        with self.assertRaises(journal.JournalDenied):
            self.read()
        self.assertEqual(journal.read(202, guard=self.guard, summaries=True), [])

    def test_guard_loss_before_commit_rolls_back_insert(self):
        calls = iter([True, False])
        with self.assertRaises(journal.JournalDenied):
            journal.begin(101, 'summary', guard=lambda: next(calls))
        self.assertEqual(self.read(), [])

    def test_limit_100_and_30_days(self):
        with patch.object(journal.time, 'time', return_value=10000000):
            for _ in range(105):
                self.begin()
            self.assertEqual(len(self.read()), 100)
        with patch.object(journal.time, 'time', return_value=10000000 + journal.RETENTION + 1):
            self.assertEqual(self.read(), [])
            self.begin()
            self.assertEqual(len(self.read()), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM owner_journal').fetchone()[0], 1)

    def test_long_results_explicitly_truncated_but_preview_is_small(self):
        key = self.begin()
        journal.ready(101, key, ['🙂' * (journal.MAX_TEXT + 1)], guard=self.guard)
        detail, = self.read(entry_id=key)
        self.assertEqual(len(detail['text']), journal.MAX_TEXT)
        self.assertEqual(detail['truncated'], 1)
        self.assertEqual(len(self.read()[0]['preview']), 300)

    def test_restart_marks_only_unfinished_uncertain_without_replay(self):
        first, second, third = self.begin(), self.begin(), self.begin()
        journal.ready(101, second, ['Available result'], guard=self.guard)
        journal.ready(101, third, ['Delivered'], guard=self.guard)
        journal.finish(101, third, 'delivered', guard=self.guard)
        journal.recover(101, guard=self.guard)
        states = {item['entry_id']: item['status'] for item in self.read()}
        self.assertEqual(states, {first: 'uncertain', second: 'uncertain', third: 'delivered'})
        journal.finish(101, second, 'delivered', guard=self.guard)
        self.assertEqual(self.read(entry_id=second)[0]['status'], 'uncertain')
        self.assertEqual(self.read(entry_id=second)[0]['text'], 'Available result')

    def test_missing_database_is_not_created_by_read(self):
        missing = Path(self.temp.name) / 'missing.db'
        with patch.object(storage, 'DB_PATH', missing):
            with self.assertRaises(sqlite3.OperationalError):
                self.read()
        self.assertFalse(missing.exists())

    def test_notification_and_summary_scopes_are_separate(self):
        self.begin('edit')
        self.begin('delete')
        self.begin('important')
        self.begin('summary')
        self.assertEqual(len(self.read()), 1)
        self.assertEqual(len(journal.read(101, guard=self.guard)), 3)

    def test_notice_source_claim_survives_journal_prune_and_restart(self):
        key=journal.begin_notice(101,'connection-a:202:7',guard=self.guard)
        journal.ready(101,key,['Вымышленная просьба'],guard=self.guard)
        journal.finish(101,key,'error',guard=self.guard)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('DELETE FROM owner_journal')
        journal.recover(101,guard=self.guard)
        self.assertIsNone(journal.begin_notice(101,'connection-a:202:7',guard=self.guard))
        self.assertIsNotNone(journal.begin_notice(101,'connection-a:202:8',guard=self.guard))
        self.assertIsNotNone(journal.begin_notice(101,'connection-b:202:7',guard=self.guard))

    def test_notice_owner_loss_rolls_back_atomic_claim(self):
        calls=iter([True,False])
        with self.assertRaises(journal.JournalDenied):
            journal.begin_notice(101,'connection:peer:message',guard=lambda:next(calls))
        self.assertIsNotNone(journal.begin_notice(101,'connection:peer:message',guard=self.guard))


if __name__ == '__main__':
    unittest.main()
