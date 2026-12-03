"""Durable reservation and archived-file boundaries using temporary synthetic data."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
import media_archive
from audio_validation import VoiceRejected
from voice_pipeline import VoiceDescriptor, VoicePolicy
from voice_runtime import _read_archive


class VoiceStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        patcher = patch.object(storage, 'DB_PATH', self.base / 'synthetic.db')
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()
        self.now = 1789142400

    def reserve(self, message_id=1, duration=.2, now=None, limit=2):
        return storage.reserve_voice_attempt('synthetic', 202, message_id, duration,
                                             limit_seconds=limit, now=self.now if now is None else now)

    def message(self, message_id=1, text=None, path=None):
        storage.save_message('synthetic', 202, message_id, 202, 'Synthetic', None,
                             text, 'voice', str(path) if path else None)

    def test_concurrent_reservations_share_transactional_daily_limit(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(self.reserve, range(1, 7)))
        self.assertEqual(sum(results), 2)
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT SUM(reserved_seconds) FROM voice_attempts').fetchone()[0], 2)

    def test_duplicate_reservation_is_unique_across_concurrent_callers_and_restart(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.reserve(limit=600), range(4)))
        self.assertEqual(sum(results), 1)
        storage.initialize_storage()
        self.assertFalse(self.reserve(now=self.now + 86400, limit=600))
        self.assertTrue(self.reserve(2, now=self.now + 86400, limit=1))

    def test_rounding_uses_encoded_seconds_and_utc_day_boundary(self):
        self.assertTrue(self.reserve(duration=1.01))
        self.assertFalse(self.reserve(2))
        self.assertTrue(self.reserve(2, now=self.now + 86400))

    def test_transcript_preserves_caption_and_only_matches_existing_live_identity(self):
        self.message(text='Synthetic caption')
        self.reserve()
        self.assertFalse(storage.save_voice_transcript('foreign', 202, 1, 'Wrong connection', .2))
        self.assertTrue(storage.save_voice_transcript('synthetic', 202, 1, 'Recognized text', .2))
        self.assertFalse(storage.save_voice_transcript('synthetic', 202, 1, 'Replacement', .2))
        row = storage.get_message(202, 1)
        self.assertEqual(row['original_text'], 'Synthetic caption')
        self.assertEqual(row['current_text'], 'Synthetic caption')
        self.assertEqual(row['summary'], 'Recognized text')
        self.message(2)
        storage.mark_deleted(202, 2)
        self.assertFalse(storage.save_voice_transcript('synthetic', 202, 2, 'Deleted input', .2))

    def test_invalid_budget_and_duration_fail_closed(self):
        for duration in (float('nan'), float('inf'), True, 0, -1, 999999):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                self.reserve(duration=duration)
        for limit in (0, 3601, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                self.reserve(limit=limit)

    def test_feature_defaults_disabled_and_configuration_bounded(self):
        with patch.dict('os.environ', {}, clear=True):
            self.assertFalse(VoicePolicy.from_environment().enabled)
        for values in ({'SECRETARY_VOICE_ENABLED': 'yes'}, {'SECRETARY_VOICE_DAILY_SECONDS': '0'},
                       {'SECRETARY_VOICE_DAILY_SECONDS': '3601'}):
            with patch.dict('os.environ', values, clear=True), self.assertRaises(VoiceRejected):
                VoicePolicy.from_environment()

    def test_archive_reader_enforces_base_path_size_and_connection(self):
        media = self.base / 'media'
        media.mkdir()
        target = media / 'voice.ogg'
        target.write_bytes(b'synthetic')
        self.message(path=target)
        voice = VoiceDescriptor('synthetic', 202, 1, 'file', 'unique', 9, 1, 'audio/ogg')
        with patch.object(media_archive, 'MEDIA_DIR', media):
            self.assertEqual(_read_archive(voice, 1024), b'synthetic')
            target.write_bytes(b'synthetic' * 200)
            with self.assertRaises(VoiceRejected):
                _read_archive(voice, 1024)
            outside = self.base / 'outside.ogg'
            outside.write_bytes(b'synthetic')
            storage.attach_message_media(202, 1, 'voice', str(outside))
            with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
                _read_archive(voice, 1024)
