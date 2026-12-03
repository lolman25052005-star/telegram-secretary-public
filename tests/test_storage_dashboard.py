import os
from pathlib import Path
import tempfile
import unittest

from storage_dashboard import FileSelection, StorageDashboard, StorageRefused


class StorageDashboardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'media').mkdir()
        self.file = self.root / 'media' / '123_456.ogg'
        self.file.write_bytes(b'audio')
        os.utime(self.file, (100, 100))
        (self.root / 'secretary.db').write_bytes(b'protected database')
        self.dashboard = StorageDashboard(self.root, clock=lambda: 1000000)

    def test_only_selected_old_file_deleted(self):
        result = self.dashboard.snapshot()
        self.assertEqual(len(result['items']), 1)
        self.assertTrue(result['items'][0]['can_delete'])
        self.dashboard.delete(result['items'][0]['selection'])
        self.assertFalse(self.file.exists())
        self.assertTrue((self.root / 'secretary.db').exists())

    def test_replacement_since_confirmation_refused(self):
        selected = self.dashboard.snapshot()['items'][0]['selection']
        self.file.write_bytes(b'different content')
        with self.assertRaises(StorageRefused):
            self.dashboard.delete(selected)

    def test_traversal_and_recent_file_refused(self):
        for bad in ('../secretary.db', '/etc/passwd', 'token', 'secretary.db'):
            with self.assertRaises(StorageRefused):
                self.dashboard.delete(FileSelection('media', bad, ()))
        self.dashboard.clock = lambda: 101
        item = self.dashboard.snapshot()['items'][0]
        self.assertFalse(item['can_delete'])
        with self.assertRaises(StorageRefused):
            self.dashboard.delete(item['selection'])

    def test_links_never_offered(self):
        other = self.root / 'media' / '123_457.ogg'
        try:
            os.link(self.file, other)
        except OSError:
            self.skipTest('hardlink capability unavailable')
        self.assertEqual(self.dashboard.snapshot()['items'], [])
