"""Generate a wheel-only hash lock for the already fully pinned requirements.

This deliberately does not resolve upgrades. Reviewed pins stay in requirements.txt;
each allowed binary artifact digest comes from that exact release's PyPI metadata.
pip --require-hashes verifies downloaded wheel bytes during installation.
"""
import argparse
import json
from pathlib import Path
import re
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


def pins(text):
    values=[]
    for line in text.splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        if not re.fullmatch(r'[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+',line.strip()):
            raise ValueError('Every dependency must have one exact reviewed version.')
        values.append(tuple(line.strip().split('==')))
    if len({name.lower().replace('_','-') for name,_ in values}) != len(values):
        raise ValueError('Duplicate dependency.')
    return values


def generate(source, destination):
    entries=['# Generated with: python scripts/lock_dependencies.py --generate-hashes',
             '# Binary wheels only. Versions are reviewed in requirements.txt.','']
    for name,version in pins(source.read_text(encoding='utf-8')):
        request=Request(f'https://pypi.org/pypi/{name}/{version}/json',headers={'User-Agent':'secretary-hash-lock'})
        with urlopen(request,timeout=30) as response:
            raw=response.read(4*1024*1024+1)
        if len(raw)>4*1024*1024:
            raise ValueError('Package metadata bound exceeded.')
        data=json.loads(raw)
        hashes=sorted({item['digests']['sha256'] for item in data['urls']
                       if item['packagetype']=='bdist_wheel' and not item['yanked']})
        if not hashes or any(not re.fullmatch('[0-9a-f]{64}',value) for value in hashes):
            raise ValueError('No verified wheel hashes for a required dependency.')
        entries.append(name+'=='+version+' \\')
        entries.extend('    --hash=sha256:'+value+(' \\' if index<len(hashes)-1 else '')
                       for index,value in enumerate(hashes))
        entries.append('')
    destination.write_text('\n'.join(entries).replace('\\\\','\\'),encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--generate-hashes',action='store_true',required=True)
    args=parser.parse_args()
    generate(ROOT/'requirements.txt',ROOT/'requirements.lock')
