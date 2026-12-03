"""Real filesystem alias/link regressions; all files are disposable synthetic data."""
import ctypes
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import media_archive
import voice_runtime
from audio_validation import VoiceRejected
from voice_pipeline import VoiceDescriptor


class VoicePathTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='secretary voice path regression ')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.media = self.root / 'archive media directory'
        self.media.mkdir()
        self.target = self.media / 'synthetic voice recording.ogg'
        self.target.write_bytes(b'synthetic')
        self.voice = VoiceDescriptor('synthetic', 202, 1, 'file', 'unique', 9, 1, 'audio/ogg')

    def read(self, target, *, base=None):
        row = {'business_connection_id': 'synthetic', 'deleted': 0, 'media_type': 'voice',
               'media_path': str(target)}
        with patch.object(media_archive, 'MEDIA_DIR', self.media if base is None else base), \
             patch.object(voice_runtime, 'get_message', return_value=row):
            return voice_runtime._read_archive(self.voice, 1024)

    def short_path(self, path):
        from ctypes import wintypes
        call = ctypes.WinDLL('kernel32', use_last_error=True).GetShortPathNameW
        call.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        call.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        length = call(str(path), buffer, len(buffer))
        if not 0 < length < len(buffer):
            self.skipTest('Win32 short names unavailable for this test filesystem')
        result = Path(buffer.value)
        if result == path.resolve() or '~' not in str(result):
            self.skipTest('8.3 names disabled for this test filesystem')
        self.assertTrue(result.samefile(path))
        return result

    def junction(self, target, name='redirected archive'):
        import _winapi
        link = self.media / name
        # Both link and target remain in this one disposable test directory.
        self.assertTrue(link.parent.resolve().is_relative_to(self.root))
        self.assertTrue(target.resolve().is_relative_to(self.root))
        _winapi.CreateJunction(str(target), str(link))
        self.assertTrue(link.is_junction())
        self.addCleanup(link.rmdir)
        return link

    @unittest.skipUnless(os.name == 'nt', 'Windows 8.3 alias regression')
    def test_genuine_windows_short_alias_to_archive_file_is_accepted(self):
        short = self.short_path(self.target)
        self.assertFalse(short.is_relative_to(self.media.resolve()))
        self.assertTrue(short.resolve().is_relative_to(self.media.resolve()))
        self.assertEqual(self.read(short), b'synthetic')

    @unittest.skipUnless(os.name == 'nt', 'Windows 8.3 base alias regression')
    def test_long_file_with_short_alias_archive_base_is_accepted(self):
        self.assertEqual(self.read(self.target, base=self.short_path(self.media)), b'synthetic')

    @unittest.skipUnless(os.name == 'nt', 'Windows junction regression')
    def test_junction_inside_archive_to_outside_is_refused(self):
        outside = self.root / 'outside archive directory'
        outside.mkdir()
        target = outside / 'synthetic.ogg'
        target.write_bytes(b'synthetic')
        link = self.junction(outside)
        with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
            self.read(link / target.name)

    @unittest.skipUnless(os.name == 'nt', 'Windows junction regression')
    def test_junction_inside_archive_to_inside_is_still_refused(self):
        inside = self.media / 'nested real directory'
        inside.mkdir()
        target = inside / 'synthetic.ogg'
        target.write_bytes(b'synthetic')
        link = self.junction(inside)
        self.assertTrue((link / target.name).resolve().is_relative_to(self.media))
        with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
            self.read(link / target.name)

    def test_dotdot_path_is_refused_even_when_final_file_is_inside(self):
        inside = self.media / 'ordinary directory'
        inside.mkdir()
        path = inside / '..' / self.target.name
        self.assertTrue(path.resolve().samefile(self.target))
        with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
            self.read(path)

    def test_plain_inside_file_passes_and_outside_file_is_refused(self):
        self.assertEqual(self.read(self.target), b'synthetic')
        outside = self.root / 'outside.ogg'
        outside.write_bytes(b'synthetic')
        with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
            self.read(outside)

    def test_foreign_anchor_is_refused_before_any_path_metadata_probe(self):
        foreign = Path(r'\\example.invalid\share\synthetic.ogg' if os.name == 'nt'
                       else '//foreign-anchor/synthetic.ogg')
        with patch.object(Path, 'lstat', side_effect=AssertionError('Outside path was probed')) as metadata:
            with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
                self.read(foreign)
        metadata.assert_not_called()

    def test_symlink_to_inside_archive_is_still_refused(self):
        link = self.media / 'linked.ogg'
        try:
            link.symlink_to(self.target)
        except (OSError, NotImplementedError):
            self.skipTest('File symlink creation is unavailable for this account')
        self.addCleanup(link.unlink)
        self.assertTrue(link.resolve().is_relative_to(self.media))
        with self.assertRaisesRegex(VoiceRejected, 'path_refused'):
            self.read(link)
