"""Release export regression checks using synthetic files and mocked Docker/Git."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('secretary_container_checks', ROOT / 'scripts/check_container.py')
container_checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(container_checks)


class ArtifactExportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.repo = self.directory / 'repo'
        self.repo.mkdir()
        self.compose = b'name: secretary-staging\nservices: {}\n'
        (self.repo / 'compose.staging.yml').write_bytes(self.compose)
        root_patch = patch.object(container_checks, 'ROOT', self.repo)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        self.image_id = 'sha256:' + 'a' * 64
        self.metadata = dict(repository='example/secretary', commit_sha='b' * 40,
                             event='push', run_id='123', run_attempt='1')
        self.destination = self.directory / 'release'

    def write_archive(self, *args, **kwargs):
        self.assertEqual(args[:3], ('docker', 'image', 'save'))
        self.assertEqual(args[-1], self.image_id)
        Path(args[4]).write_bytes(b'synthetic saved image archive')

    def test_exports_exact_image_and_compose_with_matching_manifest_hashes(self):
        with patch.object(container_checks, 'github_metadata', return_value=self.metadata), \
             patch.object(container_checks, 'read_command', return_value=self.image_id + ' linux/amd64'), \
             patch.object(container_checks, 'run', side_effect=self.write_archive) as save:
            container_checks.export_tested_image(self.image_id, self.destination, self.compose)
        self.assertEqual(save.call_count, 1)
        self.assertEqual({p.name for p in self.destination.iterdir()},
                         {'runtime-image.tar', 'compose.staging.yml', 'manifest.json'})
        manifest = json.loads((self.destination / 'manifest.json').read_text())
        self.assertEqual(manifest['image_id'], self.image_id)
        self.assertEqual(manifest['platform'], 'linux/amd64')
        for key, value in self.metadata.items():
            self.assertEqual(manifest[key], value)
        for field in ['archive', 'compose']:
            data = (self.destination / manifest[field]['name']).read_bytes()
            self.assertEqual(hashlib.sha256(data).hexdigest(), manifest[field]['sha256'])
            self.assertEqual(len(data), manifest[field]['size_bytes'])
        self.assertEqual((self.destination / 'compose.staging.yml').read_bytes(), self.compose)

    def test_failed_save_leaves_no_publishable_or_temporary_bundle(self):
        def fail_save(*args, **kwargs):
            self.write_archive(*args, **kwargs)
            raise subprocess.CalledProcessError(1, args)
        with patch.object(container_checks, 'github_metadata', return_value=self.metadata), \
             patch.object(container_checks, 'read_command', return_value=self.image_id + ' linux/amd64'), \
             patch.object(container_checks, 'run', side_effect=fail_save):
            with self.assertRaises(subprocess.CalledProcessError):
                container_checks.export_tested_image(self.image_id, self.destination, self.compose)
        self.assertEqual(list(self.directory.iterdir()), [self.repo])

    def test_refuses_existing_destination_and_repository_build_context(self):
        self.destination.mkdir()
        existing = self.destination / 'keep.txt'
        existing.write_text('keep')
        with patch.object(container_checks, 'github_metadata') as metadata:
            with self.assertRaises(FileExistsError):
                container_checks.export_tested_image(self.image_id, self.destination, self.compose)
            with self.assertRaises(ValueError):
                container_checks.export_tested_image(self.image_id, self.repo / 'output', self.compose)
            metadata.assert_not_called()
        self.assertEqual(existing.read_text(), 'keep')

    def test_refuses_compose_changed_after_checks_started(self):
        (self.repo / 'compose.staging.yml').write_bytes(b'changed')
        with patch.object(container_checks, 'github_metadata', return_value=self.metadata), \
             patch.object(container_checks, 'run') as save:
            with self.assertRaises(ValueError):
                container_checks.export_tested_image(self.image_id, self.destination, self.compose)
            save.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_refuses_wrong_platform_or_malformed_image_id(self):
        for image in [self.image_id + ' linux/arm64', 'mutable:tag linux/amd64', '']:
            with self.subTest(image=image), \
                 patch.object(container_checks, 'github_metadata', return_value=self.metadata), \
                 patch.object(container_checks, 'read_command', return_value=image), \
                 patch.object(container_checks, 'run') as save:
                with self.assertRaises(ValueError):
                    container_checks.export_tested_image(self.image_id, self.destination, self.compose)
                save.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_smoke_failure_or_cleanup_failure_never_exports(self):
        for phase in ['write', 'read', '--volumes']:
            calls = []
            def fail(*args, **kwargs):
                calls.append(args)
                if args[-1] == phase:
                    raise subprocess.CalledProcessError(1, args)
            with self.subTest(phase=phase), \
                 patch.object(container_checks, 'read_command', return_value=self.image_id), \
                 patch.object(container_checks, 'run', side_effect=fail), \
                 patch.object(container_checks, 'export_tested_image') as export:
                with self.assertRaises(subprocess.CalledProcessError):
                    container_checks.run_checks(self.destination)
                export.assert_not_called()
                self.assertTrue(any(args[-2:] == ('down', '--volumes') for args in calls))

    def test_smoke_and_export_use_same_id_without_another_build(self):
        calls = []
        def record(*args, **kwargs):
            calls.append(args)
            if args[-1] in ['write', 'read']:
                self.assertEqual(kwargs['env']['SECRETARY_IMAGE'], self.image_id)
        with patch.object(container_checks, 'read_command', return_value=self.image_id), \
             patch.object(container_checks, 'run', side_effect=record), \
             patch.object(container_checks, 'export_tested_image') as export:
            container_checks.run_checks(self.destination)
            export.assert_called_once_with(self.image_id, self.destination, self.compose)
        builds = [args for args in calls if args[:2] == ('docker', 'build')]
        self.assertEqual([args[3] for args in builds], ['test', 'runtime'])

    def test_without_export_flag_preserves_check_only_behavior(self):
        with patch.object(container_checks, 'run'), \
             patch.object(container_checks, 'read_command') as read, \
             patch.object(container_checks, 'export_tested_image') as export:
            container_checks.run_checks()
            read.assert_not_called()
            export.assert_not_called()

    def test_metadata_requires_matching_commit_and_allowed_event(self):
        environment = {'GITHUB_SHA': self.metadata['commit_sha'],
                       'GITHUB_REPOSITORY': self.metadata['repository'],
                       'GITHUB_EVENT_NAME': 'push', 'GITHUB_RUN_ID': '123',
                       'GITHUB_RUN_ATTEMPT': '1'}
        with patch.dict(os.environ, environment), \
             patch.object(container_checks, 'read_command', return_value=self.metadata['commit_sha']), \
             patch.object(container_checks, 'run') as clean_check:
            self.assertEqual(container_checks.github_metadata(), self.metadata)
            clean_check.assert_called_once_with('git', 'diff', '--quiet', 'HEAD', '--')
            for key, value in [('GITHUB_SHA', 'c' * 40), ('GITHUB_EVENT_NAME', 'pull_request'),
                               ('GITHUB_RUN_ID', '0'), ('GITHUB_RUN_ATTEMPT', ''),
                               ('GITHUB_REPOSITORY', 'invalid')]:
                with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                    with self.assertRaises(ValueError):
                        container_checks.github_metadata()

    def test_metadata_refuses_tracked_changes(self):
        with patch.dict(os.environ, {'GITHUB_SHA': self.metadata['commit_sha']}), \
             patch.object(container_checks, 'read_command', return_value=self.metadata['commit_sha']), \
             patch.object(container_checks, 'run', side_effect=subprocess.CalledProcessError(1, ['git', 'diff'])):
            with self.assertRaises(subprocess.CalledProcessError):
                container_checks.github_metadata()


if __name__ == '__main__':
    unittest.main()
