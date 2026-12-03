"""Sharding keeps the complete discovered test multiset and module fixtures."""
from collections import Counter
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('secretary_offline_checks', ROOT / 'scripts/check.py')
checks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checks)


def case_ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from case_ids(item)
        else:
            yield item.id()


class CheckShardingTests(unittest.TestCase):
    def test_default_keeps_original_full_suite(self):
        suite = unittest.TestSuite()
        self.assertIs(checks.shard_suite(suite), suite)

    def test_whole_modules_and_repeated_ids_are_preserved(self):
        # Repeated imported cases must not be collapsed to a set of IDs.
        modules = [unittest.TestSuite([unittest.FunctionTestCase(lambda: None)] * 2)
                   for _ in range(9)]
        suite = unittest.TestSuite(modules)
        partitions = [checks.shard_suite(suite, index, 4) for index in range(1, 5)]
        self.assertEqual([list(part) for part in partitions],
                         [modules[index::4] for index in range(4)])
        combined = Counter(value for part in partitions for value in case_ids(part))
        self.assertEqual(combined, Counter(case_ids(suite)))
        self.assertEqual(sum(combined.values()), 18)
        self.assertTrue(any(count > 1 for count in combined.values()))

    def test_actual_discovery_multiset_matches_all_four_shards(self):
        # Discovery only creates instances: this does not recursively run tests.
        suite = unittest.TestLoader().discover(str(ROOT / 'tests'))
        full = Counter(case_ids(suite))
        self.assertGreater(sum(full.values()), 0)
        self.assertTrue(any(count > 1 for count in full.values()),
                        'Existing imported cases should exercise duplicate IDs.')
        partitions = [checks.shard_suite(suite, index, 4) for index in range(1, 5)]
        self.assertTrue(all(part.countTestCases() for part in partitions))
        combined = Counter(value for part in partitions for value in case_ids(part))
        self.assertEqual(combined, full)
        self.assertEqual([list(part) for part in partitions],
                         [list(suite)[index::4] for index in range(4)])

    def test_invalid_shard_values_are_rejected(self):
        for index, count in [(0, 4), (-1, 4), (5, 4), (1, 0), (1, -1)]:
            with self.subTest(index=index, count=count), self.assertRaises(ValueError):
                checks.shard_suite(unittest.TestSuite(), index, count)

    def test_cli_rejects_invalid_shards_before_checks(self):
        for flags in [('--shard-index', '0'), ('--shard-count', '0'),
                      ('--shard-index', '5', '--shard-count', '4'),
                      ('--security-only', '--shard-count', '4')]:
            with self.subTest(flags=flags):
                result = subprocess.run([sys.executable, str(ROOT / 'scripts/check.py'), *flags],
                                        cwd=ROOT, text=True, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('error:', result.stderr)
                self.assertNotIn('No broken requirements found', result.stdout)


if __name__ == '__main__':
    unittest.main()
