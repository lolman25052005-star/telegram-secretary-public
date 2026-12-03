"""The directory stays usable offline and partial updates cannot incorrectly mark it complete."""
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
import tempfile
import unittest

from teacher_directory import Teacher, TeacherDirectory, TeacherDirectoryUnavailable
from teacher_index import TeacherIndex
from tests.test_teacher_providers import ADDRESS, DOC, PROFILE, SEARCH


class TeacherIndexTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.index = TeacherIndex(Path(self.temp.name) / 'catalog.sqlite3')
        self.teacher = Teacher('Примеров Тест Тестович', 'Кафедра примеров', ADDRESS, PROFILE)
        self.record = {**asdict(self.teacher), 'reviewed': date.today().isoformat()}

    def test_offline_full_name_surname_and_initials(self):
        other = {**self.record, 'full_name': 'Примеров Тест Второй', 'source_url': PROFILE.replace('/100/', '/101/')}
        unlisted = {**self.record, 'full_name': 'Неизвестная Инна Алексеевна'}
        self.index.import_reviewed({'teachers': [self.record, other], 'without_email':[unlisted]})
        directory = TeacherDirectory(fetch=lambda *args,**kw: self.fail('unexpected HTTP request'), index=self.index)
        self.assertEqual(directory.lookup('Примеров Т.Т.'), [self.teacher])
        self.assertEqual(directory.lookup('примеров т. т.'), [self.teacher])
        self.assertEqual(directory.lookup('Примеров Тест Тестович'), [self.teacher])
        self.assertEqual(len(directory.lookup('Примеров')), 2)
        self.assertTrue(directory.verify(self.teacher))
        self.assertEqual(directory.lookup('Неизвестная И.А.'), [])

    def test_stale_import_cannot_refresh_old_data_or_partly_publish_invalid_batch(self):
        stale = {**self.record, 'reviewed': (date.today()-timedelta(days=92)).isoformat()}
        for invalid in [stale, {**self.record,'email':'private@example.test'},
                        {**self.record,'source_url':'https://www.sechenov.ru.example.test/'}]:
            with self.assertRaises(ValueError):
                self.index.import_reviewed({'teachers': [self.record, invalid]})
            self.assertEqual(self.index.lookup('Примеров'), [])

    def test_resumable_update_skips_fresh_profiles_and_preserves_previous_on_failure(self):
        self.index.import_reviewed({'teachers':[self.record]})
        profile2 = PROFILE.replace('/100/', '/101/')
        calls = []
        def fetch(url, params=None):
            calls.append((url, params))
            if url == SEARCH and not params:
                return f'<a href="{PROFILE}">Первый</a><a href="{profile2}">Второй</a><a href="?PAGEN_1=2">Следующая</a>'
            if url == SEARCH and params == {'PAGEN_1':'2'}:
                return f'<a href="{profile2}">Второй</a>'
            if url == profile2:
                return DOC.replace('Примеров Тест Тестович','Петров Тест Первый')
            self.fail('fresh source was downloaded again')
        def fail(_url, **_kwargs):
            raise TeacherDirectoryUnavailable('university_unavailable')
        with self.assertRaises(TeacherDirectoryUnavailable):
            self.index.sync_page(fail, lambda _n: None)
        self.assertEqual(self.index.lookup('Примеров'), [self.teacher])
        r=self.index.sync_page(fetch, lambda _n: None)
        self.assertTrue(r['more_pages'])
        self.assertFalse(self.index.sync_page(fetch,lambda _n: None)['more_pages'])
        self.assertTrue(self.index.sync_page(fail, lambda _n: None)['up_to_date'])
        self.assertEqual(len(self.index.lookup('Петров')),1)
        self.assertEqual(calls.count((profile2,None)), 1)
