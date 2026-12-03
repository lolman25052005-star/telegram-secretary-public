"""Upload only the designated owner's prepared timetable, verifying remote acceptance."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from datetime import datetime, timezone

LIMIT = 3 * 1024 * 1024


def save_status(path, digest, status):
    updated = {'sha256': digest, 'status': status,
               'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(updated), encoding='ascii')
    tmp.replace(path)


def sync(source, config, status):
    if source.is_symlink() or not source.is_file():
        return 0
    with source.open('rb') as stream:
        payload = stream.read(LIMIT + 1)
    if len(payload) > LIMIT:
        raise ValueError('file exceeds 3 MiB')
    digest = hashlib.sha256(payload).hexdigest()
    if status.is_file():
        try:
            saved = json.loads(status.read_text(encoding='ascii'))
        except (ValueError, OSError):
            saved = {}
        if saved.get('sha256') == digest and saved.get('status') == 'accepted':
            return 0
    result = subprocess.run(
        ['ssh', '-F', str(config), '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
         '-o', 'ConnectTimeout=8', 'secretary-target-140', 'docker', 'exec', '-i',
         'secretary-staging-bot-1', 'python', '-B', '-m', 'group_schedule_install', digest],
        input=payload, capture_output=True, timeout=45, check=False)
    accepted = result.returncode == 0 and (
        result.stdout.startswith(b'installed ') or result.stdout.strip() == b'already installed')
    save_status(status, digest, 'accepted' if accepted else 'pending')
    return 0 if accepted else 1


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    for arg in ('source', 'ssh_config', 'status'):
        ap.add_argument(arg, type=Path)
    args = ap.parse_args()
    try:
        sys.exit(sync(args.source, args.ssh_config, args.status))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        sys.exit(1)
