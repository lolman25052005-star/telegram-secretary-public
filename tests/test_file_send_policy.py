"""No external services: owner policy and provenance classification."""
import unittest

from file_send_policy import is_google_drive_url, requires_confirmation


class FileSendPolicyTests(unittest.TestCase):
    def test_known_server_adapters_allow_direct_sends(self):
        for item in ({'source': 'telegram'}, {'source': 'gmail'},
                     {'source': 'public', 'url': 'https://example.com/a.pdf',
                      'origin_chain': ('https://example.com/a.pdf',)}):
            self.assertFalse(requires_confirmation(item))

    def test_drive_and_unknown_adapters_fail_closed(self):
        for item in ({}, None, {'source': 'drive'}, {'source': 'local'},
                     {'source': 'public'}, {'source': 'gmail', 'drive_origin': True},
                     {'source': 'public', 'origin_chain': ()},
                     {'source': 'public', 'origin_chain': 'https://example.com/a'},
                     {'source': 'public', 'url': 'not a URL'}):
            self.assertTrue(requires_confirmation(item))

    def test_drive_provenance_survives_public_final_origin(self):
        for url in ('https://drive.google.com/file/d/123/view',
                    'https://docs.google.com/document/d/123/export',
                    'https://drive.usercontent.google.com/download',
                    'https://doc-00.googleusercontent.com/docs/file',
                    'https://lh3.googleusercontent.com/file',
                    'https://googledrive.com/host/123',
                    'https://www.googleapis.com/drive/v3/files/123',
                    'https://www.googleapis.com/download/drive/v3/files/123',
                    'https://www.googleapis.com/%64rive/v3/files/123',
                    'https://content.googleapis.com/drive/v2/files/123',
                    'https://drive.googleapis.com/v3/files/123'):
            with self.subTest(url=url):
                self.assertTrue(is_google_drive_url(url))
                for field in ('url', 'source_url', 'original_url', 'final_url'):
                    self.assertTrue(requires_confirmation({'source': 'public', field: url}))
                self.assertTrue(requires_confirmation({'source': 'public',
                    'url': 'https://example.com/final.pdf',
                    'origin_chain': ('https://example.com/start', url, 'https://example.com/final.pdf')}))

    def test_hostname_boundaries_do_not_use_substring_matching(self):
        for url in ('https://drive.google.com.evil.example/file',
                    'https://example.com/drive.google.com',
                    'https://notgoogleusercontent.com/file',
                    'https://www.googleapis.com/calendar/v3/a'):
            self.assertFalse(is_google_drive_url(url))


if __name__ == '__main__':
    unittest.main()
