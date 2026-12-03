"""Scan the exact tested image; report every finding and reject fixable high/critical CVEs."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def findings(report):
    matches = report.get('matches')
    if not isinstance(matches, list) or not isinstance(report.get('descriptor'), dict):
        raise ValueError('Incomplete Grype report.')
    rows = []
    for match in matches:
        vulnerability = match['vulnerability']
        artifact = match['artifact']
        fix = vulnerability.get('fix', {})
        rows.append({'id': vulnerability['id'], 'package': artifact['name'],
                     'version': artifact['version'], 'severity': vulnerability['severity'],
                     'fix_state': fix.get('state', 'unknown'), 'fix_versions': fix.get('versions', [])})
    blocked = [row for row in rows if row['severity'].lower() in {'high', 'critical'}
               and row['fix_state'] == 'fixed']
    return rows, blocked


def scan(image_id, executable, report_path):
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', image_id):
        raise ValueError('Scanner requires an immutable Docker image ID.')
    report_path = Path(report_path).resolve()
    report_path.parent.mkdir(parents=True, exist_ok=True)
    # Do not pick up a candidate .grype.yaml or environment ignore rules.
    env = {k: v for k, v in os.environ.items() if not k.startswith(('GRYPE_', 'SYFT_'))}
    with tempfile.TemporaryDirectory(prefix='secretary-grype-') as directory:
        config = Path(directory) / 'config.yaml'
        config.write_text('ignore: []\ncheck-for-app-update: false\ndb:\n  validate-age: true\n', encoding='utf-8')
        subprocess.run([str(Path(executable).resolve()), 'docker:' + image_id, '--config', str(config),
                        '-o', 'json', '--file', str(report_path)], cwd=directory, env=env,
                       check=True, timeout=600)
    raw = report_path.read_bytes()
    if len(raw) > 40_000_000:
        raise ValueError('Grype report exceeds review bound.')
    report = json.loads(raw)
    rows, blocked = findings(report)
    proof = {'image_id': image_id, 'scanner': report['descriptor'].get('version'),
             'report_sha256': hashlib.sha256(raw).hexdigest(), 'findings': rows,
             'blocking_fixed_high_or_critical': len(blocked)}
    # CI logs preserve the small, complete CVE list even when artifact quota is exhausted.
    print('IMAGE_SCAN_RESULT ' + json.dumps(proof, sort_keys=True))
    if summary_path := os.getenv('GITHUB_STEP_SUMMARY'):
        with open(summary_path, 'a', encoding='utf-8') as summary:
            summary.write(f'\nImage CVE scan: {image_id}\n\nFindings: {len(rows)}; '
                          f'fixable high/critical: {len(blocked)}. Report SHA-256: {proof["report_sha256"]}.\n')
    if blocked:
        raise ValueError('Image contains fixable high/critical vulnerabilities; publication blocked.')
    return proof
