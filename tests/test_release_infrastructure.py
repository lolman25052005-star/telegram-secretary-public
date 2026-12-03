"""Offline release parser, HTTPS and scanner failure regression cases."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from scripts.ci_log_summary import summary_lines, release_proofs
from scripts import check_https, scan_image


class ReleaseInfrastructureTests(unittest.TestCase):
    def test_plain_ok_skips_and_failures_are_preserved_without_substring_false_positives(self):
        text = ('2026-10-11T12:00:00.000Z Ran 20 tests in 2.45s\n'
                '2026-10-11T12:00:00.000Z OK\nOK (skipped=3)\nFAILED (errors=1)\n'
                'test_NOT_OK ... ok\nNOT OK\n# tests 194\n# fail 0\n')
        self.assertEqual(summary_lines(text), ['Ran 20 tests in 2.45s','OK','OK (skipped=3)',
                         'FAILED (errors=1)','# tests 194','# fail 0'])

    def test_provenance_ignores_unit_test_fixtures_and_requires_same_image(self):
        sha = 'a'*40; image='sha256:'+'b'*64; reference='ghcr.io/example/secretary@sha256:'+'c'*64
        log=f'Exported tested runtime image {image}; commit {sha}.\n'
        log+=f'Published and downloaded tested image {reference}; image {image}; commit {sha}.\n'
        log+='Exported tested runtime image sha256:'+'d'*64+'; commit '+'e'*40+'.\n'
        self.assertEqual(release_proofs(log, sha), {'tested_runtime_image_id':image,
            'registry_image_reference':reference,'registry_download_verified':True})
        with self.assertRaises(ValueError):
            release_proofs(log+f'Exported tested runtime image sha256:{"f"*64}; commit {sha}.',sha)

    def test_https_probe_rejects_plaintext_credentials_redirects_and_wrong_content(self):
        for url in ['http://example.org/miniapp/', 'https://u:p@example.org/miniapp/',
                    'https://example.org/miniapp/?token=x', 'https://example.org/']:
            with self.assertRaises(ValueError):check_https.check(url)
        response=MagicMock();response.status=200;response.headers={'Content-Type':'text/html'}
        response.read.return_value=b'<script src="app.mjs"></script>'
        response.__enter__.return_value=response
        with patch.object(check_https.urllib.request,'build_opener') as opener:
            opener.return_value.open.return_value=response
            self.assertTrue(check_https.check('https://example.org/miniapp/'))
            response.read.return_value=b'<html>502</html>'
            with self.assertRaises(ValueError):check_https.check('https://example.org/miniapp/')
        self.assertIsNone(check_https.NoRedirect().redirect_request(None,None,302,'',{},'https://other.org'))

    def test_scan_records_unfixed_findings_but_blocks_fixable_high(self):
        def match(severity, state):
            return {'vulnerability': {'id':'CVE-synthetic', 'severity':severity,
                     'fix':{'state':state,'versions':['next']}},
                    'artifact':{'name':'synthetic','version':'1'}}
        report={'descriptor':{'version':'synthetic'}, 'matches':[match('High','not-fixed'),match('Low','fixed')]}
        rows,blocked=scan_image.findings(report)
        self.assertEqual(len(rows),2);self.assertEqual(blocked,[])
        report['matches'].append(match('Critical','fixed'))
        self.assertEqual(len(scan_image.findings(report)[1]),1)
        with tempfile.TemporaryDirectory() as td:
            path=Path(td)/'report.json'
            def fake_scan(command, **kwargs):
                self.assertTrue(command[1].startswith('docker:sha256:'))
                self.assertIn('--config', command)
                Path(command[command.index('--file')+1]).write_text(json.dumps(report))
            with patch.object(scan_image.subprocess,'run',side_effect=fake_scan):
                with self.assertRaisesRegex(ValueError,'publication blocked'):
                    scan_image.scan('sha256:'+'a'*64,Path(td)/'grype',path)

    def test_os_snapshot_and_ci_image_scan_are_required(self):
        root=Path(__file__).resolve().parents[1]
        sources=(root/'deploy/debian.sources').read_text()
        self.assertEqual(sources.count('20261029T000000Z'),2)
        self.assertEqual(sources.count('Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg'),2)
        self.assertIn('COPY deploy/debian.sources',(root/'Dockerfile').read_text())
        workflow=(root/'.github/workflows/checks.yml').read_text()
        self.assertEqual(workflow.count('--scanner .tools/grype'),2)

    def test_security_base_updates_preinstalled_packages_before_installing_ffmpeg(self):
        root=Path(__file__).resolve().parents[1]
        dockerfile=(root/'Dockerfile').read_text()
        self.assertTrue(dockerfile.startswith(
            'FROM python:3.14.10-slim-bookworm@sha256:'
            '516b51cb9db2ef061e465c803e50f64361b82cefd91e525b889b967b83e83527 AS base\n'))
        apt_line=dockerfile[dockerfile.index('RUN apt-get update'):dockerfile.index('COPY requirements.txt')]
        self.assertLess(apt_line.index('apt-get upgrade -y --no-install-recommends'),
                        apt_line.index('apt-get install -y --no-install-recommends ffmpeg'))
        self.assertIn('rm -rf /var/lib/apt/lists/*',apt_line)
        for forbidden in ('--allow-unauthenticated','AllowInsecureRepositories','trusted=yes'):
            self.assertNotIn(forbidden,dockerfile+(root/'deploy/debian.sources').read_text())

    def test_security_runtime_modules_and_native_worker_are_in_runtime_image(self):
        root=Path(__file__).resolve().parents[1]
        base=(root/'Dockerfile').read_text().split('FROM base AS test')[0]
        copied={name for line in base.splitlines() if line.startswith('COPY ')
                for name in line.split()[1:-1]}
        allowed=set((root/'.dockerignore').read_text().splitlines())
        for name in ('reply_safety.py','file_request_review.py','public_file_format.py',
                     'source_context.py','video_decode_limits.py','video_decoder_worker.py'):
            self.assertIn(name,copied)
            self.assertIn('!'+name,allowed)
            self.assertTrue((root/name).is_file())


if __name__ == '__main__':unittest.main()
