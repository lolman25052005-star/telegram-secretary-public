"""Private volume snapshots using SQLite backup API and verified temporary restore.

Stop application/collector writers for a cross-database/media release snapshot.
An online invocation guarantees a consistent snapshot of each database separately,
not one transaction spanning independent databases and media files.
"""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import time

MAX_FILES = 50000
MAX_BYTES = 64 * 1024 ** 3
MAX_MANIFEST = 8 * 1024 ** 2
SQLITE_HEADER = b'SQLite format 3\x00'


def _linked(path):
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _regular(path):
    if _linked(path) or not stat.S_ISREG(path.stat(follow_symlinks=False).st_mode):
        raise ValueError('Only regular files are permitted.')


def _digest(path):
    _regular(path)
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _name(value):
    if not isinstance(value, str) or not value or len(value) > 1024 or '\\' in value or ':' in value:
        raise ValueError('Invalid relative backup path.')
    path = PurePosixPath(value)
    if path.is_absolute() or '..' in path.parts or '.' in path.parts or path.as_posix() != value:
        raise ValueError('Invalid relative backup path.')
    if any(ord(c) < 32 for c in value):
        raise ValueError('Invalid relative backup path.')
    return path


def _database(path):
    with path.open('rb') as stream:
        header = stream.read(16)
    return header == SQLITE_HEADER or path.suffix.lower() in {'.db', '.sqlite', '.sqlite3'}


def _integrity(path):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Database integrity check failed.')


def _snapshot_database(source, destination):
    deadline = time.monotonic() + 120
    def progress(status, remaining, total):
        if time.monotonic() > deadline:
            raise TimeoutError('Database snapshot deadline exceeded.')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True, timeout=5)) as origin, \
            closing(sqlite3.connect(destination, timeout=5)) as target:
        origin.backup(target, pages=256, progress=progress, sleep=0.05)
        target.execute('PRAGMA journal_mode=DELETE')
    _integrity(destination)


def _inventory(source):
    found = []
    total = 0
    for directory, folders, filenames in os.walk(source, followlinks=False):
        for folder in folders:
            if _linked(Path(directory) / folder):
                raise ValueError('Directory links are not permitted in snapshots.')
        for filename in filenames:
            path = Path(directory) / filename
            _regular(path)
            # WAL data is incorporated by sqlite3.Connection.backup(), never copied raw.
            if filename.endswith(('-wal', '-shm', '-journal')):
                base = path.with_name(filename.rsplit('-', 1)[0])
                if base.is_file() and _database(base):
                    continue
            relative = path.relative_to(source).as_posix()
            _name(relative)
            total += path.stat().st_size
            found.append((relative, path, _database(path)))
            if len(found) > MAX_FILES or total > MAX_BYTES:
                raise ValueError('Snapshot resource bound exceeded.')
    return sorted(found)


def _manifest(folder):
    path = folder / 'manifest.json'
    _regular(path)
    if path.stat().st_size > MAX_MANIFEST:
        raise ValueError('Manifest bound exceeded.')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if value['schema_version'] != 1 or not isinstance(value['files'], list):
            raise ValueError
        entries = value['files']
        if len(entries) > MAX_FILES:
            raise ValueError
        names = set()
        total = 0
        for item in entries:
            name = str(_name(item['path']))
            if name in names or item['kind'] not in {'sqlite', 'file'}:
                raise ValueError
            names.add(name)
            if type(item['size_bytes']) is not int or item['size_bytes'] < 0:
                raise ValueError
            total += item['size_bytes']
            if total > MAX_BYTES or len(item['sha256']) != 64:
                raise ValueError
            int(item['sha256'], 16)
        archive = folder / 'data.tar'
        if archive.stat().st_size != value['archive']['size_bytes'] or _digest(archive) != value['archive']['sha256']:
            raise ValueError('Archive checksum mismatch.')
        return value
    except (KeyError, TypeError, json.JSONDecodeError, OverflowError) as error:
        raise ValueError('Invalid snapshot manifest.') from error


def _restore_into(folder, destination, manifest):
    expected = {entry['path']: entry for entry in manifest['files']}
    seen = set()
    with tarfile.open(folder / 'data.tar', 'r:') as archive:
        for member in archive:
            name = str(_name(member.name))
            item = expected.get(name)
            if (item is None or name in seen or not member.isfile() or member.issym() or member.islnk()
                    or member.size != item['size_bytes']):
                raise ValueError('Unexpected archive member.')
            seen.add(name)
            target = destination.joinpath(*PurePosixPath(name).parts)
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with archive.extractfile(member) as source, target.open('xb') as output:
                shutil.copyfileobj(source, output, length=1024 * 1024)
            target.chmod(0o600)
            if target.stat().st_size != item['size_bytes'] or _digest(target) != item['sha256']:
                raise ValueError('Restored file checksum mismatch.')
            if item['kind'] == 'sqlite':
                _integrity(target)
    if seen != set(expected):
        raise ValueError('Snapshot is missing files.')


def restore_backup(folder, destination):
    """Restore to a NEW directory only; never replace a live volume or existing file."""
    raw_folder, raw_destination = Path(folder), Path(destination)
    if _linked(raw_folder) or _linked(raw_destination):
        raise ValueError('Links are not permitted.')
    folder, destination = raw_folder.resolve(), raw_destination.resolve()
    if destination.exists():
        raise FileExistsError('Restore destination must be new.')
    if destination.is_relative_to(folder) or folder.is_relative_to(destination):
        raise ValueError('Backup and restore directories must be separate.')
    manifest = _manifest(folder)  # Reject corruption before even creating output.
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.secretary-restore-', dir=destination.parent) as temp:
        stage = Path(temp) / 'volume'
        stage.mkdir(mode=0o700)
        _restore_into(folder, stage, manifest)
        os.rename(stage, destination)
    return manifest


def verify_backup(folder):
    if _linked(Path(folder)):
        raise ValueError('Links are not permitted.')
    folder = Path(folder).resolve()
    manifest = _manifest(folder)
    with tempfile.TemporaryDirectory(prefix='.secretary-backup-check-', dir=folder.parent) as temp:
        _restore_into(folder, Path(temp), manifest)
    return manifest


def create_backup(source, destination):
    raw_source, raw_destination = Path(source), Path(destination)
    if _linked(raw_source) or _linked(raw_destination):
        raise ValueError('Links are not permitted.')
    source, destination = raw_source.resolve(), raw_destination.resolve()
    if not source.is_dir() or source == destination or destination.is_relative_to(source):
        raise ValueError('Destination must be outside the data volume.')
    if destination.exists():
        raise FileExistsError('Backup destination must be new.')
    inventory = _inventory(source)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.secretary-backup-', dir=destination.parent) as temp:
        stage = Path(temp) / 'bundle'
        stage.mkdir(mode=0o700)
        snapshots = Path(temp) / 'snapshots'
        snapshots.mkdir(mode=0o700)
        entries = []
        with tarfile.open(stage / 'data.tar', 'w:', format=tarfile.PAX_FORMAT) as archive:
            for index, (relative, original, is_database) in enumerate(inventory):
                _regular(original)
                before = original.stat()
                copied = snapshots / str(index)
                if is_database:
                    _snapshot_database(original, copied)
                else:
                    shutil.copyfile(original, copied, follow_symlinks=False)
                    after = original.stat()
                    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                        raise ValueError('A data file changed during backup; stop writers and retry.')
                entries.append({'path': relative, 'kind': 'sqlite' if is_database else 'file',
                                'size_bytes': copied.stat().st_size, 'sha256': _digest(copied)})
                info = archive.gettarinfo(str(copied), arcname=relative)
                info.uid = info.gid = 0
                info.uname = info.gname = ''
                info.mode = 0o600
                with copied.open('rb') as stream:
                    archive.addfile(info, stream)
                copied.unlink()
        archive = stage / 'data.tar'
        archive.chmod(0o600)
        manifest = {'schema_version': 1, 'created_at': datetime.now(timezone.utc).isoformat(),
                    'consistency': 'per_database_snapshot; stop all writers for cross-file release consistency',
                    'files': entries, 'archive': {'size_bytes': archive.stat().st_size, 'sha256': _digest(archive)},
                    'restore_verified': False}
        target = stage / 'manifest.json'
        target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        target.chmod(0o600)
        verify_backup(stage)
        manifest['restore_verified'] = True
        target.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.rename(stage, destination)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    create = sub.add_parser('create')
    create.add_argument('--source', required=True, type=Path)
    create.add_argument('--destination', required=True, type=Path)
    verify = sub.add_parser('verify')
    verify.add_argument('--backup', required=True, type=Path)
    restore = sub.add_parser('restore')
    restore.add_argument('--backup', required=True, type=Path)
    restore.add_argument('--destination', required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == 'create':
        result = create_backup(args.source, args.destination)
    elif args.command == 'verify':
        result = verify_backup(args.backup)
    else:
        result = restore_backup(args.backup, args.destination)
    print(json.dumps({'ok': True, 'files': len(result['files']), 'archive_sha256': result['archive']['sha256']}))


if __name__ == '__main__':
    main()
