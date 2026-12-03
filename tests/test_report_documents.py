"""Offline reports: full bodies, escaping, ownership and delivery watermark CAS."""
from datetime import datetime, timezone
from html.parser import HTMLParser
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import storage
from report_documents import build_summary_report, ReportRejected


class Visible(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.tags = []

    def handle_data(self, data):
        self.text.append(data)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


class ReportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / 'synthetic.db'
        changed = patch.object(storage, 'DB_PATH', self.database)
        changed.start()
        self.addCleanup(changed.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        storage.set_setting('notification_chat_id', 101)

    def add(self, number=1, *, sender=202, text='Текст', kind=None, transcript=None):
        storage.save_message('synthetic-connection', sender, number, sender, 'Имя <&>', 'example', text, kind, None)
        if transcript:
            self.assertTrue(storage.save_voice_transcript('synthetic-connection', sender, number, transcript, 1))

    def test_complete_report_grouped_without_losing_long_transcripts(self):
        malicious = '<script src="https://secret.example/x">x</script>🙂&'
        transcript = 'Полная расшифровка &🙂\n' * 400
        self.add(text=malicious)
        self.add(2, text='Продолжение')
        self.add(3, sender=303, text='', kind='video_note', transcript=transcript)
        rows = storage.get_unsummarized_messages()
        report = build_summary_report(rows, owner_id=101,
            now=datetime(2026, 10, 6, 12, tzinfo=timezone.utc))
        parser = Visible()
        parser.feed(report.content.decode('utf-8'))
        visible = ''.join(parser.text)
        self.assertIn(malicious, visible)
        self.assertIn(transcript.strip(), visible)
        self.assertIn('Видеокружок · расшифровка', visible)
        self.assertEqual(sum(tag == 'section' for tag, _ in parser.tags), 2)
        self.assertFalse(any(tag in ('script', 'iframe', 'img', 'form') for tag, _ in parser.tags))
        self.assertTrue(all(not value.startswith(('http:', 'https:')) for _, attrs in parser.tags
                            for key, value in attrs.items() if key in ('src', 'href')))
        self.assertEqual(report.filename, 'secretary-report-20261006-120000.html')
        self.assertEqual(len(storage.get_unsummarized_messages()), 3)  # rendering never marks

    def test_invalid_ai_partition_does_not_mix_people_or_hide_source(self):
        self.add(text='Первый источник')
        self.add(2, sender=303, text='Второй источник')
        topic = SimpleNamespace(source_ids=(1, 2), subject='WRONG', summary='INVALID')
        html = build_summary_report(storage.get_unsummarized_messages(), owner_id=101, topics=(topic,)).content.decode()
        self.assertNotIn('INVALID', html)
        self.assertIn('Первый источник', html)
        self.assertIn('Второй источник', html)

    def test_deleted_edited_text_and_missing_voice_are_explicit(self):
        self.add(text='Раньше')
        storage.update_message_text(202, 1, 'Теперь')
        storage.mark_deleted(202, 1)
        self.add(2, text='', kind='voice')
        html = build_summary_report(storage.get_unsummarized_messages(), owner_id=101).content.decode()
        for value in ('Раньше', 'Теперь', 'удалено в Telegram', 'Расшифровка пока отсутствует'):
            self.assertIn(value, html)

    def test_complete_receipt_does_not_mark_new_edited_or_new_transcript_rows(self):
        self.add(text='Captured')
        self.add(2, text='', kind='voice')
        self.add(3, text='Unchanged')
        rows = storage.get_unsummarized_messages()
        report = build_summary_report(rows, owner_id=101)
        storage.update_message_text(202, 1, 'Edited while sending')
        storage.save_voice_transcript('synthetic-connection', 202, 2, 'Late transcript', 1)
        self.add(4, text='New message while sending')
        self.assertEqual(storage.complete_summary_report(101, rows, report.created_at), 1)
        self.assertEqual([r['message_id'] for r in storage.get_unsummarized_messages()], [1, 2, 4])
        self.assertEqual(storage.last_report_at(101), report.created_at)

    def test_late_asr_after_successful_receipt_enters_next_report(self):
        self.add(text='', kind='voice')
        rows = storage.get_unsummarized_messages()
        report = build_summary_report(rows, owner_id=101)
        storage.complete_summary_report(101, rows, report.created_at)
        self.assertEqual(storage.get_unsummarized_messages(), [])
        storage.save_voice_transcript('synthetic-connection', 202, 1, 'Later complete transcript', 1)
        rows = storage.get_unsummarized_messages()
        self.assertEqual(rows[0]['transcript'], 'Later complete transcript')

    def test_receipt_refuses_reassigned_owner_or_recipient(self):
        self.add()
        rows = storage.get_unsummarized_messages()
        report = build_summary_report(rows, owner_id=101)
        storage.set_setting('notification_chat_id', 303)
        with self.assertRaisesRegex(ValueError, 'owner_changed'):
            storage.complete_summary_report(101, rows, report.created_at)
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        self.assertIsNone(storage.last_report_at(101))

    def test_size_failure_never_truncates_or_changes_pending_state(self):
        self.add(text='Very long text' * 1000)
        with patch('report_documents.MAX_REPORT_BYTES', 6000):
            with self.assertRaises(ReportRejected):
                build_summary_report(storage.get_unsummarized_messages(), owner_id=101)
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    def test_empty_and_duplicate_sources_are_rejected(self):
        with self.assertRaises(ReportRejected):
            build_summary_report([], owner_id=101)
        self.add()
        rows = storage.get_unsummarized_messages()
        with self.assertRaises(ReportRejected):
            build_summary_report(rows + rows, owner_id=101)
