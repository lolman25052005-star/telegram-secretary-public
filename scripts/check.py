"""Local/CI checks. Exports only publishable files; never loads .env."""
import argparse
import ast
import os
import re
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(['git', '-C', str(ROOT), *args])


def forbidden(name):
    path = PurePosixPath(name)
    parts = set(path.parts)
    leaf = path.name.lower()
    return (
        path.is_absolute() or '..' in parts
        or bool(parts & {'.git', '.venv', 'venv', '.tools', 'data', 'logs', 'secrets', '__pycache__'})
        or (leaf.startswith('.env') and leaf != '.env.example')
        or leaf == 'env' or leaf.startswith(('id_rsa', 'id_ed25519'))
        or leaf.endswith(('.pem', '.key', '.db', '.sqlite', '.sqlite3', '.log', '.dump', '.sql', '.zip', '.tar', '.gz'))
        or '.session' in leaf or '.db-' in leaf or '.sqlite-' in leaf
    )


def files(staged):
    args = ['ls-files', '-z', '--cached']
    if not staged:
        args += ['--others', '--exclude-standard']
    names = sorted(set(n.decode('utf-8') for n in git(*args).split(b'\0') if n))
    if not names:
        raise RuntimeError('No files selected for inspection.')
    for name in names:
        if forbidden(name):
            raise RuntimeError(f'Forbidden publish path: {name}')
        path = ROOT / name
        if path.is_symlink():
            raise RuntimeError(f'Links are not publishable: {name}')
        if staged:
            meta = git('ls-files', '--stage', '--', name).decode('utf-8')
            if not meta.startswith(('100644 ', '100755 ')):
                raise RuntimeError(f'Unsupported staged file type: {name}')
            data = git('show', f':{name}')
        else:
            if not path.exists():
                continue
            if ROOT not in path.resolve().parents:
                raise RuntimeError(f'Path outside repository: {name}')
            data = path.read_bytes()
        if len(data) > 2_000_000:
            raise RuntimeError(f'Large file requires review: {name}')
        if name.endswith('.py'):
            ast.parse(data.decode('utf-8-sig'), filename=name)
        yield name, data


def security(staged=False, history=False, trusted_revision=None):
    binary = ROOT / '.tools' / ('gitleaks.exe' if sys.platform == 'win32' else 'gitleaks')
    if not binary.is_file():
        raise RuntimeError('Run python scripts/install_gitleaks.py first.')
    selected = list(files(staged))
    trusted_revision = trusted_revision or os.getenv('SECRETARY_TRUSTED_SECURITY_REVISION')
    trusted_policy = None
    if trusted_revision:
        if not re.fullmatch('[0-9a-f]{40}',trusted_revision):
            raise RuntimeError('Trusted security policy requires an immutable full commit SHA.')
        trusted_policy = git('show',trusted_revision+':.gitleaks.toml')
        if not trusted_policy or len(trusted_policy)>128000:
            raise RuntimeError('Trusted security policy is absent or exceeds the bound.')
    with tempfile.TemporaryDirectory(prefix='secretary-publish-check-') as temp:
        for name, data in selected:
            target = Path(temp) / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        # Candidate policy can add detection, but cannot replace the independently
        # pinned policy when CI supplies an approved immutable revision.
        command = [str(binary), 'dir', temp, '--redact=100', '--no-banner', '--no-color',
                   '--config', str(Path(temp) / '.gitleaks.toml')]
        subprocess.run(command, check=True, cwd=ROOT)
        if trusted_policy is not None:
            with tempfile.TemporaryDirectory(prefix='secretary-trusted-security-') as trusted_temp:
                config=Path(trusted_temp)/'policy.toml';config.write_bytes(trusted_policy)
                # Candidate inline allow comments and ignore files do not suppress
                # the trusted scan. Its working directory is outside the checkout.
                empty_ignore=Path(trusted_temp)/'empty-ignore';empty_ignore.write_text('')
                common=['--redact=100','--no-banner','--no-color','--ignore-gitleaks-allow',
                        '--gitleaks-ignore-path',str(empty_ignore),'--config',str(config)]
                subprocess.run([str(binary),'dir',temp,*common],check=True,cwd=trusted_temp)
                if history:
                    subprocess.run([str(binary),'git',str(ROOT),'--log-opts=--all',*common],
                                   check=True,cwd=trusted_temp)
    if history:
        subprocess.run([str(binary), 'git', str(ROOT), '--log-opts=--all',
                        '--redact=100', '--no-banner', '--no-color',
                        '--config', str(ROOT / '.gitleaks.toml')], check=True, cwd=ROOT)
    print(f'Publish checks passed: {len(selected)} files; syntax, paths and secret scan.')


def validate_shard(shard_index, shard_count):
    if shard_count < 1 or not 1 <= shard_index <= shard_count:
        raise ValueError('Require 1 <= --shard-index <= --shard-count.')


def shard_suite(suite, shard_index=1, shard_count=1):
    """Partition discovery's ordered module suites, retaining every occurrence.

    unittest discovery sorts paths. Keep each top-level module suite whole so
    setUpModule/tearDownModule and imported/duplicate cases remain unchanged.
    Do not flatten, deduplicate IDs, or select test methods independently.
    """
    validate_shard(shard_index, shard_count)
    if shard_count == 1:
        return suite
    return unittest.TestSuite(
        module_suite for offset, module_suite in enumerate(suite)
        if offset % shard_count == shard_index - 1
    )


def tests(shard_index=1, shard_count=1):
    validate_shard(shard_index, shard_count)
    subprocess.run([sys.executable, '-m', 'pip', 'check'], check=True, cwd=ROOT)
    sys.path.insert(0, str(ROOT))
    sys.path.insert(0, str(ROOT / 'tests'))
    import http_loopback_fixture
    def blocked(*args, **kwargs):
        raise AssertionError('Network calls are forbidden in offline tests')
    original_pair = socket.socketpair
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_create_connection = socket.create_connection
    def bounded_connect(sock, address, *args, **kwargs):
        if not http_loopback_fixture.permits(address):
            return blocked()
        return original_connect(sock, address, *args, **kwargs)
    def bounded_connect_ex(sock, address, *args, **kwargs):
        if not http_loopback_fixture.permits(address):
            return blocked()
        return original_connect_ex(sock, address, *args, **kwargs)
    def bounded_create_connection(address, *args, **kwargs):
        if not http_loopback_fixture.permits(address):
            return blocked()
        return original_create_connection(address, *args, **kwargs)
    def internal_pair(*args, **kwargs):
        # Windows asyncio uses a local socketpair for its own wake-up pipe.
        # Restore connect only while the standard-library socketpair is built.
        with patch.object(socket.socket, 'connect', original_connect):
            return original_pair(*args, **kwargs)
    with patch.object(socket.socket, 'connect', bounded_connect), \
         patch.object(socket.socket, 'connect_ex', bounded_connect_ex), \
         patch.object(socket, 'create_connection', bounded_create_connection), \
         patch.object(socket, 'socketpair', internal_pair):
        suite = unittest.defaultTestLoader.discover(str(ROOT / 'tests'))
        if suite.countTestCases() == 0:
            raise RuntimeError('No tests discovered.')
        total = suite.countTestCases()
        suite = shard_suite(suite, shard_index, shard_count)
        if suite.countTestCases() == 0:
            raise RuntimeError('No tests selected for this shard.')
        print(f'Offline shard {shard_index}/{shard_count}: '
              f'{suite.countTestCases()} of {total} discovered cases.', flush=True)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
    if not result.wasSuccessful():
        raise RuntimeError('Tests failed.')


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--security-only', action='store_true')
    group.add_argument('--tests-only', action='store_true')
    parser.add_argument('--staged', action='store_true')
    parser.add_argument('--history', action='store_true')
    parser.add_argument('--trusted-security-revision',
                        help='Independent reviewed immutable commit containing the minimum secret policy.')
    parser.add_argument('--shard-index', type=int, default=1,
                        help='One-based offline-test shard; defaults to the full suite.')
    parser.add_argument('--shard-count', type=int, default=1,
                        help='Number of module-suite partitions (default: 1).')
    args = parser.parse_args()
    try:
        validate_shard(args.shard_index, args.shard_count)
    except ValueError as exc:
        parser.error(str(exc))
    if args.security_only and (args.shard_index, args.shard_count) != (1, 1):
        parser.error('Test sharding cannot be used with --security-only.')
    try:
        if not args.tests_only:
            security(args.staged, args.history,args.trusted_security_revision)
        if not args.security_only:
            tests(args.shard_index, args.shard_count)
    except SyntaxError as exc:
        print(f'Syntax error: {exc.filename}:{exc.lineno}', file=sys.stderr)
        return 1
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
