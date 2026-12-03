"""Synthetic scoped image derivatives in TXT, reports and archival retrieval."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import storage
from archive_history import HumanChatMapping, archived_context
from image_pipeline import ImageLedger, ImageDescriptor, ImageAnalysis, ImageRejected
from report_documents import build_summary_report, ReportRejected
from text_archive import build_dialog_export, TextArchiveRejected


class ImageArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.root.chmod(0o700)
        self.path = self.root / 'synthetic.db'
        active = patch.object(storage, 'DB_PATH', self.path)
        active.start(); self.addCleanup(active.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.mapping = HumanChatMapping(101, 202, 'synthetic', True)
        self.snapshot = SimpleNamespace(key=SimpleNamespace(owner_id=101, connection_id='synthetic', chat_id=202),
            revision=1, global_revision=1, label='Synthetic', summary='', initial=(), recent=())

    def add(self, number=1, *, owner=101, connection='synthetic', chat=202, sender=202,
            text='[Изображение: автоматическое описание]\nРасписание <семинар> & текст', status='recognized'):
        storage.save_message(connection, chat, number, sender, 'Synthetic', None, 'Подпись', 'photo', None)
        with closing(self.connect()) as db, db:
            ImageLedger.initialize(db)
            db.execute('INSERT INTO image_attempts VALUES(?,?,?,?,?,?,?,?)',
                (owner, connection, chat, number, '2026-10-07', status, text, '2026-10-07T10:00:00+00:00'))

    def exported(self):
        result = build_dialog_export(self.snapshot, data_dir=self.root, connect=self.connect, owner_guard=lambda: True)
        with result.open_verified() as source:
            return source.read().decode('utf-8')

    def context(self):
        return archived_context(mapping=self.mapping, query='Расписание', connect=self.connect, owner_guard=lambda: True)

    def test_full_txt_html_and_bounded_retrieval_preserve_photo_text(self):
        self.add()
        self.assertIn('Расписание <семинар> & текст', self.exported())
        body = build_summary_report(storage.get_unsummarized_messages(), owner_id=101).content.decode()
        self.assertIn('Расписание &lt;семинар&gt; &amp; текст', body)
        self.assertNotIn('<семинар>', body)
        self.assertIn('Расписание', self.context())
        self.assertIn('фотография, автоматическое описание', self.context())

    def test_exact_owner_connection_chat_and_sender_scope(self):
        self.add()
        self.add(2, owner=999, text='FOREIGN OWNER')
        self.add(3, sender=777, text='FOREIGN SENDER')
        self.add(4, connection='other', text='FOREIGN CONNECTION')
        self.add(5, chat=303, sender=303, text='FOREIGN CHAT')
        self.assertNotIn('FOREIGN', self.exported())
        self.assertNotIn('FOREIGN', self.context())
        rows = storage.get_unsummarized_messages()
        self.assertIsNone(rows[1]['image_text'])
        self.assertIsNone(rows[2]['image_text'])
        storage.set_setting('owner_user_id', 999)
        self.assertNotIn('Расписание', self.exported())

    def test_deletion_and_edit_remove_derivative_and_keep_attempt_tombstone(self):
        self.add()
        self.add(2)
        storage.mark_deleted(202, 1)
        storage.update_message_text(202, 2, 'Изменённая фотография')
        self.assertNotIn('Расписание', self.exported())
        self.assertNotIn('Расписание', self.context())
        self.assertNotIn('Расписание', build_summary_report(storage.get_unsummarized_messages(), owner_id=101).content.decode())
        with closing(self.connect()) as db:
            rows = db.execute('SELECT status,derived_text,recognized_at FROM image_attempts').fetchall()
        self.assertEqual(rows, [('revoked', None, None), ('revoked', None, None)])
        with patch.dict(ImageLedger.save.__globals__, {'storage': storage}):
            for number in (1, 2):
                image = ImageDescriptor(101, 'synthetic', 202, number, 'file', 'unique', 20)
                with self.assertRaises(ImageRejected):
                    ImageLedger().save(image, ImageAnalysis('STALE RESULT'), guard=lambda stage: True)
            self.assertFalse(ImageLedger().reserve(ImageDescriptor(101, 'synthetic', 202, 2,
                'file', 'unique', 20), guard=lambda stage: True))
        self.assertNotIn('STALE RESULT', self.exported())

    def test_late_image_result_is_not_acknowledged_before_inclusion_in_report(self):
        self.add(text=None, status='reserved')
        before = storage.get_unsummarized_messages()
        with closing(self.connect()) as db, db:
            db.execute("UPDATE image_attempts SET status='recognized',derived_text='Late photo'")
        self.assertEqual(storage.complete_summary_report(101, before, '2026-10-07T12:00:00+00:00'), 0)
        after = storage.get_unsummarized_messages()
        self.assertEqual(after[0]['image_text'], 'Late photo')
        self.assertEqual(storage.complete_summary_report(101, after, '2026-10-07T12:01:00+00:00'), 1)

    def test_memory_clear_fence_does_not_restore_photo_from_full_archive(self):
        self.add()
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE memory_archive_fences(owner_id,connection_id,chat_id,live_rowid,ledger_rowid)')
            db.execute('INSERT INTO memory_archive_fences VALUES(101,?,?,1,0)', ('synthetic', 202))
        self.assertNotIn('Расписание', self.context())
        self.assertIn('Расписание', self.exported())  # Explicit archive still belongs to owner.

    def test_corrupted_oversized_derivative_rejected_without_large_fetch(self):
        self.add(text='x' * 20000)
        rows = storage.get_unsummarized_messages()
        self.assertEqual(len(rows[0]['image_text']), 3501)
        with self.assertRaises(TextArchiveRejected):
            self.exported()
        with self.assertRaises(ReportRejected):
            build_summary_report(rows, owner_id=101)


if __name__ == '__main__':
    unittest.main()
