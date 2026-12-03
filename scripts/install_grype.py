"""Install a checksum-pinned official Linux Grype binary for the CI image scan."""
from io import BytesIO
import hashlib
from pathlib import Path
import platform
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
VERSION = '0.120.1'
SHA256 = '0a9ee97ef5ae2ee953b0a80098105052e846cdbe319a57d808b519c33cd1343d'


def install():
    if platform.system() != 'Linux' or platform.machine().lower() not in {'amd64', 'x86_64'}:
        raise SystemExit('Grype installer is pinned for Linux x64 CI only.')
    url = f'https://github.com/anchore/grype/releases/download/v{VERSION}/grype_{VERSION}_linux_amd64.tar.gz'
    with urllib.request.urlopen(url, timeout=60) as response:
        archive = response.read(80_000_001)
    if len(archive) > 80_000_000 or hashlib.sha256(archive).hexdigest() != SHA256:
        raise SystemExit('Grype archive checksum mismatch; nothing executed.')
    folder = ROOT / '.tools'
    if folder.is_symlink():
        raise SystemExit('Refusing .tools symlink.')
    folder.mkdir(exist_ok=True)
    target = folder / 'grype'
    if target.is_symlink():
        raise SystemExit('Refusing binary symlink.')
    with tarfile.open(fileobj=BytesIO(archive), mode='r:gz') as package:
        member = package.getmember('grype')
        if not member.isfile() or member.size > 250_000_000:
            raise SystemExit('Invalid Grype executable entry.')
        binary = package.extractfile(member).read()
    target.write_bytes(binary)
    target.chmod(0o755)
    print(f'Grype {VERSION} installed; official archive SHA-256 verified.')


if __name__ == '__main__':
    install()
