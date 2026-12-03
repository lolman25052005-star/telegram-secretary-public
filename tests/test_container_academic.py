"""The default bot and separate read-only collector have explicit packaging."""
import ast
from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]


class AcademicContainerTests(unittest.TestCase):
    def test_runtime_context_and_copy_include_all_academic_dependencies(self):
        dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        base = dockerfile.split('FROM base AS test', 1)[0]
        copies = {name for line in base.splitlines() if line.startswith('COPY ')
                  for name in line.split()[1:-1]}
        rules = (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines()
        self.assertEqual(rules[0], '**')
        # Follow actual local imports, including imports inside functions, from
        # every academic entry point so a newly added module cannot be omitted.
        pending = ['academic_integration', 'academic_collector', 'academic_service', 'owner_academic']
        visited = set()
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            filename = name + '.py'
            path = ROOT / filename
            self.assertIn(filename, copies, filename)
            self.assertIn('!' + filename, rules, filename)
            for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
                dependencies = [node.module] if isinstance(node, ast.ImportFrom) else [a.name for a in node.names] if isinstance(node, ast.Import) else []
                pending.extend(d.split('.')[0] for d in dependencies if d
                               and (ROOT / (d.split('.')[0] + '.py')).is_file())
        self.assertIn('academic_category', visited)
        self.assertNotIn('requirements-collector.txt', copies)

    def test_collector_is_separate_nonroot_default_read_only_target(self):
        text = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        collector = text.split('FROM base AS collector\n', 1)[1].split('FROM base AS runtime', 1)[0]
        self.assertIn('--no-build-isolation', collector)
        self.assertEqual(collector.count('--require-hashes'), 2)
        self.assertIn('USER 10001:10001', collector)
        self.assertIn('HEALTHCHECK NONE', collector)
        self.assertIn('"--read-only"', collector)
        self.assertIn('/run/collector/config.json', collector)
        self.assertTrue(text.rsplit('FROM ', 1)[1].startswith('base AS runtime'))
        for filename in ('requirements-collector.txt', 'requirements-collector-build.lock'):
            self.assertIn('!' + filename, (ROOT / '.dockerignore').read_text(encoding='utf-8').splitlines())
            self.assertTrue((ROOT / filename).is_file())
