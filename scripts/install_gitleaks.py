"""Install a checksum-pinned official Gitleaks binary into ignored .tools/."""
from io import BytesIO
import hashlib
from pathlib import Path
import platform
import tarfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
VERSION = '8.30.1'
ASSETS = {
    'Windows': ('windows_x64.zip', 'd29144deff3a68aa93ced33dddf84b7fdc26070add4aa0f4513094c8332afc4e'),
    'Linux': ('linux_x64.tar.gz', '551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb'),
}


def install():
    if platform.machine().lower() not in ('amd64', 'x86_64'):
        raise SystemExit('Only x64 is configured for this project.')
    suffix, expected = ASSETS[platform.system()]
    url = f'https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}/gitleaks_{VERSION}_{suffix}'
    with urllib.request.urlopen(url, timeout=60) as response:
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != expected:
        raise SystemExit('Gitleaks checksum mismatch; nothing executed.')
    folder = ROOT / '.tools'
    if folder.is_symlink():
        raise SystemExit('Refusing .tools symlink.')
    folder.mkdir(exist_ok=True)
    name = 'gitleaks.exe' if platform.system() == 'Windows' else 'gitleaks'
    target = folder / name
    if target.is_symlink():
        raise SystemExit('Refusing binary symlink.')
    if name.endswith('.exe'):
        with zipfile.ZipFile(BytesIO(archive)) as package:
            binary = package.read(name)
    else:
        with tarfile.open(fileobj=BytesIO(archive), mode='r:gz') as package:
            binary = package.extractfile(name).read()
    target.write_bytes(binary)
    target.chmod(0o755)
    print(f'Gitleaks {VERSION} installed; official archive SHA-256 verified.')


if __name__ == '__main__':
    install()
