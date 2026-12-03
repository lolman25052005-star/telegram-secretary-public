"""Offline regression tests for the HTTPS namespace restart failure.

Fixtures contain no live addresses or credentials. These tests validate the
prepared network topology and bounded migration inputs, not live TLS/Compose.
"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_https_bridge', ROOT / 'scripts/prepare_https_bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def previous():
    return {'services': {
        'bot': {'environment': {'SECRETARY_MINIAPP_ENABLED': '1',
                              'SECRETARY_MINIAPP_ORIGIN': 'https://secretary.example.org',
                              'SECRETARY_MINIAPP_URL': 'https://secretary.example.org/miniapp/',
                              'SECRETARY_VOICE_ENABLED': '1'},
                'ports': [{'host_ip': '127.0.0.1', 'protocol': 'tcp', 'published': '8443', 'target': 8443}]},
        'miniapp_https': {'image': 'sha256:' + 'a' * 64, 'pull_policy': 'never',
                         'network_mode': 'service:bot'}},
        'volumes': {'miniapp_caddy_data': {'external': True, 'name': 'secretary-staging_miniapp_caddy_data'}}}


REMOTE = '/home/secretary-staging/releases/tested-https-bridge'


class HttpsBridgeTests(unittest.TestCase):
    def test_replacing_bot_cannot_leave_proxy_joined_to_an_old_container_namespace(self):
        source = previous()
        before = copy.deepcopy(source)
        prepared, caddy = bridge.prepare(source, REMOTE)
        self.assertEqual(source, before)
        services = prepared['services']
        self.assertNotIn('network_mode', services['bot'])
        self.assertNotIn('network_mode', services['miniapp_https'])
        self.assertEqual(services['bot']['networks'], ['miniapp_backend'])
        self.assertEqual(services['miniapp_https']['networks'], ['miniapp_backend'])
        self.assertEqual(prepared['networks'], {'miniapp_backend': {'driver': 'bridge'}})
        self.assertEqual(caddy.count('reverse_proxy bot:8080'), 3)
        self.assertNotIn('reverse_proxy 127.0.0.1', caddy)
        self.assertNotIn('container:', json.dumps(prepared))
        self.assertEqual(services['bot']['environment']['SECRETARY_MINIAPP_BIND'], '0.0.0.0')

    def test_only_proxy_exposes_loopback_tls_and_neither_service_exposes_http(self):
        prepared, _ = bridge.prepare(previous(), REMOTE)
        self.assertNotIn('ports', prepared['services']['bot'])
        ports = prepared['services']['miniapp_https']['ports']
        self.assertEqual(ports, [dict(host_ip='127.0.0.1', published='8443', target=8443, protocol='tcp')])
        self.assertNotIn('8080', json.dumps(ports))
        for service in prepared['services'].values():
            self.assertNotIn('privileged', service)
            self.assertNotIn('pid', service)
            self.assertNotIn('/var/run/docker.sock', json.dumps(service))

    def test_certificate_volume_and_image_preserved_with_strict_container_permissions(self):
        source = previous()
        prepared, _ = bridge.prepare(source, REMOTE)
        proxy = prepared['services']['miniapp_https']
        self.assertEqual(proxy['image'], source['services']['miniapp_https']['image'])
        self.assertEqual(prepared['volumes'], source['volumes'])
        self.assertEqual(proxy['user'], '10001:10001')
        self.assertTrue(proxy['read_only'])
        self.assertEqual(proxy['cap_drop'], ['ALL'])
        self.assertEqual(proxy['security_opt'], ['no-new-privileges:true'])
        self.assertEqual(proxy['volumes'][0]['source'], REMOTE + '/Caddyfile')
        self.assertTrue(proxy['volumes'][0]['read_only'])
        self.assertFalse(proxy['volumes'][0]['bind']['create_host_path'])
        self.assertEqual(prepared['services']['bot']['environment']['SECRETARY_VOICE_ENABLED'], '1')

    def test_large_upload_exceptions_are_only_exact_post_paths(self):
        _, caddy = bridge.prepare(previous(), REMOTE)
        self.assertIn('method POST\n        path /api/v1/archive/import', caddy)
        self.assertIn('method POST\n        path /api/v1/voice/transcribe', caddy)
        self.assertEqual(caddy.count('max_size 17825792'), 1)
        self.assertEqual(caddy.count('max_size 6291456'), 1)
        self.assertEqual(caddy.count('max_size 16384'), 1)
        self.assertIn('strict_sni_host on', caddy)
        self.assertIn('disable_http_challenge', caddy)
        self.assertIn('admin off', caddy)
        self.assertNotIn('__HOSTNAME__', caddy)

    def test_rejects_expanded_configuration_arbitrary_ports_and_mutable_images(self):
        changes = [lambda x: x['services']['bot'].update(user='0'),
                   lambda x: x['services']['bot']['ports'][0].update(host_ip='0.0.0.0'),
                   lambda x: x['services']['miniapp_https'].update(image='caddy:latest'),
                   lambda x: x['services']['miniapp_https'].update(network_mode='host'),
                   lambda x: x['volumes']['miniapp_caddy_data'].update(external=False),
                   lambda x: x['services']['bot']['environment'].update(SECRETARY_API_KEY='synthetic'),
                   lambda x: x['services'].update(unexpected={})]
        for change in changes:
            with self.subTest(change=change):
                source = previous(); change(source)
                with self.assertRaises(ValueError):
                    bridge.prepare(source, REMOTE)

    def test_rejects_host_and_remote_path_injection(self):
        for origin in ['http://example.org', 'https://example.org/path', 'https://a:b@example.org',
                       'https://example.org:8443', 'https://example.org\n{', 'https://a..b.org']:
            with self.subTest(origin=origin):
                source = previous(); source['services']['bot']['environment']['SECRETARY_MINIAPP_ORIGIN'] = origin
                with self.assertRaises(ValueError): bridge.prepare(source, REMOTE)
        for path in ['/root/secretary', '/home/secretary-staging/../other',
                     '/home/secretary-staging/x\nother', '/tmp/test', 'relative', '/home/secretary-staging2/test']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                bridge.prepare(previous(), path)

    def test_new_preparation_is_hashed_and_never_overwrites_existing_output(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'old.json'
            source.write_text(json.dumps(previous()), encoding='utf-8')
            target = root / 'new'
            manifest = bridge.write_prepared(source, target, REMOTE)
            self.assertEqual(manifest['previous_override_sha256'], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(set(p.name for p in target.iterdir()), {'Caddyfile', 'compose.miniapp-https.json', 'PREPARATION.json'})
            for name, info in manifest['files'].items():
                data = (target / name).read_bytes()
                self.assertEqual(info['size_bytes'], len(data))
                self.assertEqual(info['sha256'], hashlib.sha256(data).hexdigest())
            with self.assertRaises(FileExistsError): bridge.write_prepared(source, target, REMOTE)

    def test_already_bridged_config_can_prepare_new_version_without_namespace_regression(self):
        first, _ = bridge.prepare(previous(), REMOTE)
        second, _ = bridge.prepare(first, REMOTE + '-next')
        self.assertEqual(second['services']['bot']['networks'], ['miniapp_backend'])
        self.assertNotIn('network_mode', second['services']['miniapp_https'])


if __name__ == '__main__':
    unittest.main()
