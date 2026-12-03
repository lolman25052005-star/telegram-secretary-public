"""Credential failures must not disclose credentials or pick an unintended bot."""
from pathlib import Path
import tempfile
import unittest

from runtime_config import read_secret, validate_environment


class RuntimeConfigTests(unittest.TestCase):
    def test_environment_and_secret_file(self):
        self.assertEqual(read_secret('SAMPLE', {'SAMPLE': 'example-value'}), 'example-value')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample'
            path.write_text('example-value\n', encoding='utf-8')
            self.assertEqual(read_secret('SAMPLE', {'SAMPLE_FILE': str(path)}), 'example-value')

    def test_ambiguous_missing_and_invalid_values_fail_without_disclosure(self):
        for env in [{}, {'SAMPLE': 'private sample'}, {'SAMPLE': 'x' * 4097},
                    {'SAMPLE': 'private-value', 'SAMPLE_FILE': 'missing'},
                    {'SAMPLE_FILE': 'missing'}]:
            with self.subTest(env_keys=list(env)):
                with self.assertRaises(ValueError) as error:
                    read_secret('SAMPLE', env)
                self.assertNotIn('private', str(error.exception))

    def test_invalid_secret_file_is_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'sample'
            path.write_bytes(b'\xffprivate-value')
            with self.assertRaisesRegex(ValueError, '^Cannot read SAMPLE_FILE$'):
                read_secret('SAMPLE', {'SAMPLE_FILE': str(path)})

    def test_server_requires_matching_bot_identity(self):
        for mode in ['staging', 'production']:
            env = {'SECRETARY_ENV': mode, 'EXPECTED_BOT_ID': '101'}
            validate_environment('101:example', env)
            for token in ['202:example', '101', '']:
                with self.assertRaises(ValueError):
                    validate_environment(token, env)
            for expected in ['', '0', '-1', 'invalid']:
                with self.assertRaises(ValueError):
                    validate_environment('101:example', {**env, 'EXPECTED_BOT_ID': expected})

    def test_local_default_and_unknown_environment(self):
        validate_environment('offline-placeholder', {})
        with self.assertRaises(ValueError):
            validate_environment('offline-placeholder', {'SECRETARY_ENV': 'unknown'})
