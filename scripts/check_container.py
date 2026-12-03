"""Offline container checks, with optional export of the exact tested runtime image."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]


def run(*args, env=None):
    subprocess.run(args, cwd=ROOT, env=env, check=True)


def read_command(*args):
    return subprocess.run(args, cwd=ROOT, check=True, stdout=subprocess.PIPE,
                          text=True, encoding='utf-8').stdout.strip()


def github_metadata():
    """Use an exact clean checkout and explicit CI identity, never a branch/tag alone."""
    commit = read_command('git', 'rev-parse', 'HEAD')
    if not re.fullmatch(r'[0-9a-f]{40}', commit) or os.getenv('GITHUB_SHA') != commit:
        raise ValueError('Export requires GITHUB_SHA to match the checked-out commit.')
    run('git', 'diff', '--quiet', 'HEAD', '--')
    repository = os.getenv('GITHUB_REPOSITORY', '')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository):
        raise ValueError('Export requires a valid GITHUB_REPOSITORY.')
    event = os.getenv('GITHUB_EVENT_NAME', '')
    if event not in {'push', 'workflow_dispatch'}:
        raise ValueError('Release artifacts are exported only for push or workflow_dispatch.')
    values = {}
    for field, variable in [('run_id', 'GITHUB_RUN_ID'), ('run_attempt', 'GITHUB_RUN_ATTEMPT')]:
        value = os.getenv(variable, '')
        if not re.fullmatch(r'[1-9][0-9]*', value):
            raise ValueError(f'Export requires a valid {variable}.')
        values[field] = value
    return dict(repository=repository, commit_sha=commit, event=event, **values)


def file_metadata(path):
    with path.open('rb') as source:
        digest = hashlib.file_digest(source, 'sha256').hexdigest()
    return {'name': path.name, 'size_bytes': path.stat().st_size, 'sha256': digest}


def export_tested_image(runtime_image, export_dir, tested_compose):
    """Called only after every check and CI resource cleanup succeeds.

    Build the bundle privately, then expose the complete directory in one rename.
    It contains a docker-save archive, not a container filesystem export/commit.
    """
    destination = Path(export_dir).expanduser().resolve()
    if destination.is_relative_to(ROOT.resolve()):
        raise ValueError('Export directory must be outside the repository/build context.')
    if destination.exists():
        raise FileExistsError('Export destination must not already exist.')
    metadata = github_metadata()
    current_compose = (ROOT / 'compose.staging.yml').read_bytes()
    if current_compose != tested_compose:
        raise ValueError('Compose changed after the container checks started.')
    image = read_command('docker', 'image', 'inspect', '--format',
                         '{{.Id}} {{.Os}}/{{.Architecture}}', runtime_image).split()
    if len(image) != 2 or not re.fullmatch(r'sha256:[0-9a-f]{64}', image[0]):
        raise ValueError('Docker did not return a valid immutable image ID.')
    image_id, platform = image
    if platform != 'linux/amd64':
        raise ValueError('The staging bundle must contain the tested linux/amd64 image.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.secretary-export-', dir=destination.parent) as temporary:
        bundle = Path(temporary)
        archive = bundle / 'runtime-image.tar'
        # Save by the ID just inspected, so even retagging cannot select another image.
        run('docker', 'image', 'save', '--output', str(archive), image_id)
        if not archive.is_file() or archive.stat().st_size == 0:
            raise ValueError('Docker did not create a nonempty image archive.')
        compose = bundle / 'compose.staging.yml'
        compose.write_bytes(tested_compose)
        manifest = {
            'schema_version': 1,
            **metadata,
            'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'image_id': image_id,
            'platform': platform,
            'archive': file_metadata(archive),
            'compose': file_metadata(compose),
        }
        (bundle / 'manifest.json').write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')
        os.rename(bundle, destination)
    print(f'Exported tested runtime image {image_id}; commit {metadata["commit_sha"]}.')


def run_checks(export_dir=None, scanner=None, scan_report=None):
    identity = uuid.uuid4().hex
    test_image = f'secretary-offline-test:{identity}'
    runtime_image = f'secretary-offline-runtime:{identity}'
    project = f'secretary-ci-{identity}'
    tested_compose = (ROOT / 'compose.staging.yml').read_bytes() if export_dir is not None else None
    with tempfile.TemporaryDirectory(prefix='secretary-container-') as directory:
        temp = Path(directory)
        temp.chmod(0o700)
        for name, value in [('telegram_bot_token', '101:offline-placeholder'),
                            ('openai_api_key', 'offline-placeholder'),
                            ('xai_api_key', 'offline-placeholder'),
                            ('google_credentials', '{}')]:
            path = temp / name
            path.write_text(value, encoding='utf-8')
            path.chmod(0o444)
        # A separate project and override isolate CI's throwaway data/network.
        override = temp / 'override.yml'
        override.write_text('services:\n  bot:\n    network_mode: none\n'
                            '    volumes:\n      - type: bind\n'
                            f'        source: {ROOT / "scripts/container_smoke.py"}\n'
                            '        target: /container_smoke.py\n'
                            '        read_only: true\n', encoding='utf-8')
        env = dict(os.environ, SECRETARY_IMAGE=runtime_image, STAGING_BOT_ID='101',
                   STAGING_SECRETS_DIR=str(temp), SECRETARY_GROK_ENABLED='0',
                   SECRETARY_GOOGLE_ENABLED='0')
        compose = ['docker', 'compose', '--env-file', '/dev/null', '-p', project,
                   '-f', str(ROOT / 'compose.staging.yml'), '-f', str(override)]
        run(*compose, 'config', '--quiet', env=env)
        run('docker', 'build', '--target', 'test', '-t', test_image, '.')
        run('docker', 'run', '--rm', '--network', 'none', '--read-only',
            '--tmpfs', '/tmp:rw,noexec,nosuid,size=32m,mode=1777',
            '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', test_image)
        run('docker', 'build', '--target', 'runtime', '-t', runtime_image, '.')
        runtime_reference = runtime_image
        if export_dir is not None or scanner is not None:
            runtime_reference = read_command('docker', 'image', 'inspect', '--format', '{{.Id}}', runtime_image)
            if not re.fullmatch(r'sha256:[0-9a-f]{64}', runtime_reference):
                raise ValueError('Cannot select the runtime image by immutable ID for testing.')
            env['SECRETARY_IMAGE'] = runtime_reference
        try:
            for phase in ['write', 'read']:
                run(*compose, 'run', '--rm', '--no-deps', 'bot',
                    'python', '/container_smoke.py', phase, env=env)
        finally:
            # Only this UUID-named CI project, never a real staging volume.
            run(*compose, 'down', '--volumes', env=env)
        run('docker', 'image', 'inspect', '--format', '{{.Id}}', runtime_reference)
        if scanner is not None:
            sys.path.insert(0, str(ROOT / 'scripts'))
            from scan_image import scan
            scan(runtime_reference, scanner, scan_report or temp / 'image-scan.json')
    if export_dir is not None:
        export_tested_image(runtime_reference, export_dir, tested_compose)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export-dir', type=Path,
                        help='After all checks, export a release bundle to a NEW directory outside the repo.')
    parser.add_argument('--scanner', type=Path, help='Verified Grype executable (required in CI).')
    parser.add_argument('--scan-report', type=Path, help='Where to save the complete Grype JSON report.')
    args = parser.parse_args(argv)
    if os.name != 'posix':
        raise SystemExit('Run this container check on a Linux CI runner.')
    run_checks(args.export_dir, args.scanner, args.scan_report)


if __name__ == '__main__':
    main()
