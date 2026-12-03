"""Independent synthetic boundary cases; no real export or provider access."""
from html import escape
from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import unittest

from academic_knowledge import (AcademicError, POLICY_VERSION, Record, SOURCES,
                                build_index, query_kind, retrieve, review_entry,
                                sanitize_text)
from test_academic_knowledge import message


class AcademicPrivacyRegressionTests(unittest.TestCase):
    def test_general_question_does_not_retrieve_individual_academic_records(self):
        private_records = (
            'Пересдача у Петрова назначена на пятницу, он снова отсутствовал на занятиях.',
            'Я завалил экзамен по анатомии, поэтому записался на пересдачу в пятницу.',
            'Марине разрешили индивидуальную пересдачу из-за семейных обстоятельств.',
            'John Smith пропускает занятия в октябре, он оформляет пересдачу экзамена.',
            'марина петрова записана на пересдачу экзамена после неудачной попытки.',
            'john smith записан на пересдачу экзамена после двух неудачных попыток.',
            'петрова лишили допуска к занятиям после плохой аттестации.',
        )
        general = 'График пересдач опубликован на стенде деканата; уточняйте там актуальное расписание.'
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'exports'
            folder = root / SOURCES['council'][0]
            folder.mkdir(parents=True)
            private = Path(temporary) / 'private'
            private.mkdir()
            index = private / 'academic.sqlite'
            body = ''.join(message(number, text) for number, text in enumerate(private_records, 1))
            body += message(100, general)
            (folder / 'messages.html').write_text(
                '<html><body><div class="page_header"><div class="content">'
                + escape(SOURCES['council'][1]) + '</div></div><div class="history">'
                + body + '</div></body></html>', encoding='utf-8')
            arguments = dict(owner_id=101, private_guard=lambda path: path == private,
                             sources=('council',))
            with self.assertRaisesRegex(AcademicError, 'academic_review_required'):
                build_index(root, index, **arguments)
            self.assertFalse(index.exists())
            # This fixture approves only the reviewed generic announcement.
            # New records, even those regex filtering accepts, gain no approval.
            record = Record(100, '2026-10-01T12:30:00+03:00', general)
            manifest = {'policy_version': POLICY_VERSION, 'owner_id': 101,
                        'entries': [review_entry('council', record, sanitize_text(general))]}
            result = build_index(root, index, **arguments, reviewed_manifest=manifest)
            self.assertEqual(result['messages'], 1,
                             'Automatic common evidence must exclude individual academic records')
            rows = retrieve(index, 'Когда пересдача?', owner_id=101, owner_guard=lambda: True)
            self.assertEqual([row['message_id'] for row in rows], [100])
            # Emulate an old reviewed DB: the matching chunk is clean, another
            # chunk of that same source message contains the grade-table heading.
            with closing(sqlite3.connect(index)) as db, db:
                db.execute('UPDATE academic_chunks SET partial=1')
                db.execute("""INSERT INTO academic_chunks
                    SELECT NULL,owner_id,source_key,message_id,1,source_file,sent_at,source_hash,
                        'Ведомость по биохимии. Лунин — неуд',1 FROM academic_chunks WHERE chunk_index=0""")
                db.execute("INSERT INTO academic_fts(academic_fts) VALUES('rebuild')")
            self.assertEqual(retrieve(index, 'Когда пересдача?', owner_id=101, owner_guard=lambda: True), ())

    def test_personal_academic_questions_do_not_receive_common_group_evidence(self):
        for query in ('Кто пересдает экзамен?', 'Расскажи об экзамене Марины'):
            with self.subTest(query=query):
                self.assertEqual(query_kind(query), 'unsupported')


if __name__ == '__main__':
    unittest.main()
