"""Run every Mini App test on both shells without shell-specific glob expansion."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    files = sorted(str(path.relative_to(ROOT)) for path in (ROOT / 'miniapp').glob('test_*.mjs'))
    if not files:
        raise SystemExit('No frontend tests found.')
    raise SystemExit(subprocess.run(['node', '--test', *files], cwd=ROOT).returncode)
