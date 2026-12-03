"""New runtime modules and static assets must survive the deny-by-default Docker context."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODULES = ('mail_summary', 'miniapp_auth', 'miniapp_state', 'miniapp_service', 'miniapp_server',
           'owner_journal', 'miniapp_voice', 'speech_output', 'speech_budget',
           'business_speech','business_speech_store','speech_telegram')
ASSETS = ('index.html', 'style.css', 'app.mjs', 'api.mjs', 'voice.mjs', 'speech.mjs')


class MiniAppPackagingTests(unittest.TestCase):
    def test_every_base_copy_source_survives_the_explicit_context(self):
        # Docker cannot build even the test target when a base COPY source was
        # omitted from this deny-by-default context. Check the full source list,
        # so adding a future runtime dependency needs no separate test allowlist.
        rules = [line.strip() for line in (ROOT/'.dockerignore').read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith('#')]
        self.assertEqual(rules[0], '**')
        self.assertTrue(all(rule.startswith('!') for rule in rules[1:]))
        base = (ROOT/'Dockerfile').read_text().split('FROM base AS test', 1)[0]
        copied = {name for line in base.splitlines() if line.startswith('COPY ')
                  for name in line.split()[1:-1]}
        self.assertTrue(copied)
        for source in sorted(copied):
            with self.subTest(source=source):
                self.assertTrue((ROOT/source).is_file())
                self.assertIn('!'+source, rules)
                for parent in Path(source).parents:
                    if parent != Path('.'):
                        self.assertIn('!'+parent.as_posix()+'/', rules)

    def test_all_runtime_dependencies_are_explicitly_copied_and_allowed(self):
        base = (ROOT/'Dockerfile').read_text().split('FROM base AS test')[0]
        copied = {name for line in base.splitlines() if line.startswith('COPY ')
                  for name in line.split()[1:-1]}
        allowed = set((ROOT/'.dockerignore').read_text().splitlines())
        for path in (*[module+'.py' for module in MODULES], *['miniapp/'+name for name in ASSETS]):
            self.assertIn(path, copied)
            self.assertIn('!'+path, allowed)
            self.assertTrue((ROOT/path).is_file())
        self.assertNotIn('miniapp/demo.mjs', copied)
        self.assertNotIn('miniapp/demo_server.py', copied)
        self.assertNotIn('!miniapp/*', allowed)
        self.assertIn('USER 10001:10001', base)

    def test_miniapp_is_not_publicly_enabled_by_baseline_compose(self):
        compose = (ROOT/'compose.staging.yml').read_text()
        self.assertNotIn('ports:', compose)
        self.assertNotIn('SECRETARY_MINIAPP_ENABLED: 1', compose)
        self.assertNotIn('SECRETARY_MINIAPP_ENABLED: "1"', compose)


if __name__ == '__main__': unittest.main()
