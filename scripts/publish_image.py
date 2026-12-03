"""Publish only a previously tested image to the private repository's GHCR package.

No rebuild, Actions artifact upload, old-artifact deletion or server deployment.
The Actions job's short-lived token is used only for GitHub/GHCR authentication.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, build_opener, HTTPRedirectHandler


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a GitHub credential to another URL.


def release_allowed(event, ref):
    return event == 'workflow_dispatch' or (event == 'push' and ref.startswith('refs/heads/release/'))


def _command(*args, secret_input=None):
    result = subprocess.run(args,input=secret_input,text=True,encoding='utf-8',
                            stdout=subprocess.PIPE,stderr=subprocess.PIPE,check=False)
    if result.returncode:
        # Provider output can include credential-bearing URLs; never echo it.
        raise RuntimeError('Container registry command failed.')
    return result.stdout.strip()


def _github(path, token, *, absent=False):
    request = Request('https://api.github.com' + path, headers={
        'Authorization':'Bearer '+token, 'Accept':'application/vnd.github+json',
        'User-Agent':'secretary-tested-image-publication', 'X-GitHub-Api-Version':'2022-11-28'})
    try:
        with build_opener(_NoRedirect).open(request,timeout=30) as response:
            raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError('Registry metadata response bound exceeded.')
        return json.loads(raw)
    except HTTPError as error:
        if absent and error.code == 404:
            return None
        raise RuntimeError('Cannot verify private package permissions.') from None


def _manifest(folder):
    path = folder / 'manifest.json'
    if path.is_symlink() or path.stat().st_size > 16384:
        raise ValueError('Invalid release manifest.')
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if manifest.get('schema_version') != 1 or manifest.get('platform') != 'linux/amd64':
        raise ValueError('Invalid release manifest.')
    for key,filename in (('archive','runtime-image.tar'),('compose','compose.staging.yml')):
        item = folder / filename
        if item.is_symlink() or not item.is_file() or manifest[key]['name'] != filename:
            raise ValueError('Invalid release file.')
        with item.open('rb') as stream:
            checksum = hashlib.file_digest(stream,'sha256').hexdigest()
        if item.stat().st_size != manifest[key]['size_bytes'] or checksum != manifest[key]['sha256']:
            raise ValueError('Release checksum mismatch.')
    return manifest


def publish(folder):
    env = os.environ
    event, ref = env.get('GITHUB_EVENT_NAME',''), env.get('GITHUB_REF','')
    if not release_allowed(event,ref):
        raise ValueError('Publication requires an explicit dispatch or release branch.')
    folder = Path(folder).resolve()
    manifest = _manifest(folder)
    repository = env.get('GITHUB_REPOSITORY','')
    sha = env.get('GITHUB_SHA','')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+',repository) or not re.fullmatch(r'[a-f0-9]{40}',sha):
        raise ValueError('Invalid CI identity.')
    for field,key in (('commit_sha','GITHUB_SHA'),('repository','GITHUB_REPOSITORY'),
                      ('run_id','GITHUB_RUN_ID'),('run_attempt','GITHUB_RUN_ATTEMPT'),('event','GITHUB_EVENT_NAME')):
        if manifest[field] != env.get(key):
            raise ValueError('Release belongs to another CI run.')
    image_id = manifest['image_id']
    if not re.fullmatch(r'sha256:[a-f0-9]{64}',image_id):
        raise ValueError('Invalid tested image ID.')
    token, actor = env.get('GITHUB_TOKEN',''), env.get('GITHUB_ACTOR','')
    if not token or not re.fullmatch(r'[A-Za-z0-9-]+',actor):
        raise ValueError('Missing bounded CI registry credentials.')
    repo = _github('/repos/'+repository,token)
    if repo.get('private') is not True or repo.get('full_name','').casefold() != repository.casefold():
        raise ValueError('Publication requires the expected private repository.')
    namespace, name = repository.lower().split('/')
    owner_type = repo.get('owner',{}).get('type')
    if owner_type not in {'User','Organization'}:
        raise ValueError('Unknown package namespace.')
    route = ('/orgs/' if owner_type == 'Organization' else '/users/')+namespace+'/packages/container/'+quote(name,safe='')
    package = _github(route,token,absent=True)
    if package is not None and package.get('visibility') != 'private':
        raise ValueError('Existing package is not private; nothing published.')
    inspected = _command('docker','image','inspect','--format','{{.Id}} {{.Os}}/{{.Architecture}}',image_id)
    if inspected != image_id+' linux/amd64':
        raise ValueError('Local image differs from tested manifest.')
    reference = 'ghcr.io/'+repository.lower()
    tag = reference+':'+sha+'-'+manifest['run_id']+'-'+manifest['run_attempt']
    logged_in = False
    try:
        _command('docker','login','ghcr.io','--username',actor,'--password-stdin',secret_input=token)
        logged_in = True
        _command('docker','image','tag',image_id,tag)
        _command('docker','image','push',tag)
        digests = json.loads(_command('docker','image','inspect','--format','{{json .RepoDigests}}',tag))
        matching = [value for value in digests if re.fullmatch(re.escape(reference)+r'@sha256:[a-f0-9]{64}',value)]
        if len(set(matching)) != 1:
            raise ValueError('Ambiguous registry digest.')
        immutable = matching[0]
        _command('docker','image','pull',immutable)
        pulled = _command('docker','image','inspect','--format','{{.Id}} {{.Os}}/{{.Architecture}}',immutable)
        if pulled != inspected:
            raise ValueError('Downloaded digest does not match the tested image.')
        if _github(route,token).get('visibility') != 'private':
            raise ValueError('Private registry visibility not confirmed.')
    finally:
        if logged_in:
            _command('docker','logout','ghcr.io')
    proof = {'schema_version':1, 'repository':repository, 'commit_sha':sha,
             'run_id':manifest['run_id'], 'run_attempt':manifest['run_attempt'],
             'image_id':image_id, 'registry_reference':immutable, 'platform':'linux/amd64',
             'private':True, 'download_verified':True, 'compose':manifest['compose']}
    (folder/'registry-proof.json').write_text(json.dumps(proof,indent=2)+'\n',encoding='utf-8')
    print('Published and downloaded tested image '+immutable+'; image '+image_id+'; commit '+sha+'.')
    summary = env.get('GITHUB_STEP_SUMMARY')
    if summary:
        with Path(summary).open('a',encoding='utf-8') as stream:
            stream.write('\nPrivate tested release image\n\n```json\n'+json.dumps(proof,indent=2)+'\n```\n')
    return proof


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--release-directory',required=True,type=Path)
    args=parser.parse_args(argv)
    publish(args.release_directory)


if __name__ == '__main__':
    main()
