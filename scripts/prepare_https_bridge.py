"""Prepare a NEW nonsecret HTTPS override; never call Docker or change a server.

Input is the previously reviewed JSON HTTPS override, not compose.env or any
expanded Compose output. Generated files replace that override; never stack
old and new overrides. The existing baseline Compose remains byte-identical.
"""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
PIN = re.compile(r'(?:sha256:[a-f0-9]{64}|[a-zA-Z0-9./:_-]+@sha256:[a-f0-9]{64})\Z')


def require(condition, message):
    if not condition:
        raise ValueError(message)


def prepare(previous, remote_directory):
    """Return a fixed network design, preserving image/cert volume/origin pins."""
    require(isinstance(previous, dict), 'Expected a JSON Compose object.')
    services = previous.get('services', {})
    require(set(services) == {'bot', 'miniapp_https'}, 'Unexpected services in HTTPS override.')
    bot, https = services['bot'], services['miniapp_https']
    require(set(bot) <= {'environment', 'ports', 'networks'}, 'Unexpected bot override fields.')
    environment = bot.get('environment', {})
    require(isinstance(environment, dict) and all(
        isinstance(key, str) and re.fullmatch(r'SECRETARY_[A-Z0-9_]+', key)
        and isinstance(value, str) for key, value in environment.items()),
        'Expected only nonsecret secretary settings.')
    require(not any(any(word in key for word in ('TOKEN', 'KEY', 'PASSWORD', 'SECRET'))
                    for key in (name.removeprefix('SECRETARY_') for name in environment)),
            'Do not supply credentials to this preparation tool.')
    origin = environment.get('SECRETARY_MINIAPP_ORIGIN', '')
    parts = urlsplit(origin)
    require(parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password
            and not parts.port and not parts.path and not parts.query and not parts.fragment,
            'Expected an HTTPS origin without path, port or credentials.')
    require(re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?', parts.hostname)
            and '.' in parts.hostname and '..' not in parts.hostname,
            'Unsupported hostname.')
    require(origin == 'https://' + parts.hostname, 'Origin must be canonical lowercase HTTPS.')
    require(environment.get('SECRETARY_MINIAPP_URL') == origin + '/miniapp/', 'Unexpected miniapp URL.')
    require(PIN.fullmatch(https.get('image', '')), 'Caddy must have an immutable image pin.')
    require(https.get('pull_policy') == 'never', 'Unexpected Caddy pull policy.')
    require(https.get('network_mode') in {'service:bot', None}
            or re.fullmatch(r'container:[a-f0-9]{12,64}', https.get('network_mode', '')),
            'Unexpected previous network mode.')
    old_ports = bot.get('ports', [])
    require(not old_ports or old_ports == [dict(host_ip='127.0.0.1', protocol='tcp', published='8443', target=8443)],
            'Unexpected bot port publishing; inspect before migration.')
    volume = previous.get('volumes', {}).get('miniapp_caddy_data', {})
    require(volume.get('external') is True and re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}', volume.get('name', '')),
            'Expected the existing external Caddy certificate volume.')
    remote = PurePosixPath(remote_directory)
    require(str(remote).startswith('/home/secretary-staging/') and '..' not in remote.parts
            and re.fullmatch(r'/[A-Za-z0-9_./-]+', str(remote)),
            'Target must be an absolute, safe path owned by secretary-staging.')
    template = json.loads((ROOT / 'deploy/compose.miniapp-https-bridge.json.template').read_text(encoding='utf-8'))
    target = template['services']
    target['bot']['environment'] = {**environment, 'SECRETARY_MINIAPP_ENABLED': '1', 'SECRETARY_MINIAPP_BIND': '0.0.0.0'}
    target['miniapp_https']['image'] = https['image']
    target['miniapp_https']['volumes'][0]['source'] = str(remote / 'Caddyfile')
    template['volumes']['miniapp_caddy_data']['name'] = volume['name']
    caddyfile = (ROOT / 'deploy/Caddyfile.bridge.template').read_text(encoding='utf-8').replace('__HOSTNAME__', parts.hostname)
    return template, caddyfile


def write_prepared(previous_path, output_dir, remote_directory):
    source = Path(previous_path).read_bytes()
    require(len(source) <= 65536, 'HTTPS override is unexpectedly large.')
    config, caddy = prepare(json.loads(source), remote_directory)
    destination = Path(output_dir)
    destination.mkdir(mode=0o700, parents=False, exist_ok=False)
    (destination / 'compose.miniapp-https.json').write_text(json.dumps(config, indent=2) + '\n', encoding='utf-8')
    (destination / 'Caddyfile').write_text(caddy, encoding='utf-8')
    files = {}
    for name in ('compose.miniapp-https.json', 'Caddyfile'):
        data = (destination / name).read_bytes()
        files[name] = {'size_bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    metadata = {'schema': 1, 'purpose': 'rootless-https-bridge',
                'previous_override_sha256': hashlib.sha256(source).hexdigest(), 'files': files}
    (destination / 'PREPARATION.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--current-override', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--remote-directory', required=True)
    options = parser.parse_args()
    write_prepared(options.current_override, options.output_dir, options.remote_directory)
    print('Prepared new HTTPS bridge files; no server or Docker changes made.')


if __name__ == '__main__':
    main()
