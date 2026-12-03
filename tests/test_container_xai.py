"""Offline mounted-xAI contract: real temporary fixtures, no Docker or provider."""
from contextlib import redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from runtime_config import read_secret


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('xai_container_checks', ROOT / 'scripts/check_container.py')
checks = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checks)


class XaiContainerTests(unittest.TestCase):
    def test_compose_uses_four_named_file_secrets_and_disabled_default(self):
        source = (ROOT / 'compose.staging.yml').read_text(encoding='utf-8')
        environment = source.split('    environment:\n', 1)[1].split('    secrets:\n', 1)[0]
        self.assertIn('      XAI_API_KEY_FILE: /run/secrets/xai_api_key\n', environment)
        self.assertIn('      SECRETARY_GROK_ENABLED: ${SECRETARY_GROK_ENABLED:-0}\n', environment)
        self.assertIn('${SECRETARY_OWNER_PAUSE_SECONDS:-900}', environment)
        self.assertNotIn('XAI_API_KEY:', environment)
        service_secrets = source.split('    secrets:\n', 1)[1].split('    volumes:\n', 1)[0]
        self.assertEqual(service_secrets.splitlines(),
                         ['      - telegram_bot_token', '      - openai_api_key', '      - xai_api_key',
                          '      - google_credentials'])
        self.assertIn('  xai_api_key:\n    file: '
                      '${STAGING_SECRETS_DIR:?Set a private directory outside the repository}/xai_api_key\n',
                      source)

    def run_synthetic_checks(self, *, fail_write=False):
        observed, temporary_paths = [], []
        output = io.StringIO()

        def run(*arguments, **kwargs):
            observed.append(arguments)
            if arguments[:2] != ('docker', 'compose'):
                return
            environment = kwargs['env']
            self.assertEqual(environment['SECRETARY_GROK_ENABLED'], '0')
            directory = Path(environment['STAGING_SECRETS_DIR'])
            temporary_paths.append(directory)
            expected = {'telegram_bot_token': b'101:offline-placeholder',
                        'openai_api_key': b'offline-placeholder', 'xai_api_key': b'offline-placeholder',
                        'google_credentials': b'{}'}
            self.assertEqual({path.name for path in directory.iterdir()}, {*expected, 'override.yml'})
            for name, value in expected.items():
                self.assertEqual((directory / name).read_bytes(), value)
                if os.name == 'posix':
                    self.assertEqual((directory / name).stat().st_mode & 0o777, 0o444)
            self.assertIn('network_mode: none', (directory / 'override.yml').read_text(encoding='utf-8'))
            if 'config' in arguments:
                self.assertEqual(arguments[-2:], ('config', '--quiet'))
            if fail_write and arguments[-1] == 'write':
                raise subprocess.CalledProcessError(1, ['synthetic-docker'])

        with patch.dict(os.environ, {'SECRETARY_GROK_ENABLED': '1'}), \
                patch.object(checks, 'run', side_effect=run), \
                patch.object(checks, 'read_command', side_effect=AssertionError('Unexpected Docker read')), \
                redirect_stdout(output):
            if fail_write:
                with self.assertRaises(subprocess.CalledProcessError):
                    checks.run_checks()
            else:
                checks.run_checks()
        self.assertTrue(temporary_paths)
        self.assertTrue(all(not path.exists() for path in temporary_paths))
        self.assertTrue(any(args[-2:] == ('down', '--volumes') for args in observed))
        self.assertNotIn('offline-placeholder', output.getvalue())
        return observed

    def test_actual_checker_creates_xai_fixture_and_never_activates_from_ambient_flag(self):
        calls = self.run_synthetic_checks()
        self.assertEqual([args[-1] for args in calls if args[-1] in {'write', 'read'}], ['write', 'read'])

    def test_failed_smoke_cleans_third_fixture_and_disposable_project(self):
        calls = self.run_synthetic_checks(fail_write=True)
        self.assertFalse(any(args[-1] == 'read' for args in calls))

    def test_runtime_secret_reader_accepts_synthetic_xai_file_without_importing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'xai_api_key'
            path.write_text('offline-placeholder\n', encoding='utf-8')
            self.assertEqual(read_secret('XAI_API_KEY', {'XAI_API_KEY_FILE': str(path)}),
                             'offline-placeholder')

    def test_missing_or_ambiguous_xai_file_error_does_not_disclose_values(self):
        for environment in ({'XAI_API_KEY_FILE': 'not-a-real-synthetic-path'},
                            {'XAI_API_KEY': 'synthetic-private-marker',
                             'XAI_API_KEY_FILE': 'not-a-real-synthetic-path'}):
            with self.subTest(keys=tuple(environment)):
                with self.assertRaises(ValueError) as error:
                    read_secret('XAI_API_KEY', environment)
                self.assertNotIn('synthetic-private-marker', str(error.exception))
                self.assertNotIn('not-a-real-synthetic-path', str(error.exception))
