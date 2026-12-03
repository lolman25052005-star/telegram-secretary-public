"""C17/N10 exact wheel lock and the upstream reference-leak regression."""
import gc
from pathlib import Path
import re
import sys
import unittest
from scripts.lock_dependencies import pins


class DependencyLockTests(unittest.TestCase):
    def test_hash_locked_install_is_a_yaml_block_scalar(self):
        source=(Path(__file__).resolve().parents[1]/'.github/workflows/checks.yml').read_text()
        # A plain run scalar containing ':all: ' is invalid YAML (colon + space).
        self.assertRegex(source, r'(?m)^\s+run: \|\r?\n\s+python -m pip install '
                         r'--require-hashes --only-binary=:all: -r requirements\.lock$')

    def test_every_reviewed_pin_has_binary_hashes_and_installers_enforce_them(self):
        root=Path(__file__).resolve().parents[1]
        expected=pins((root/'requirements.txt').read_text())
        text=(root/'requirements.lock').read_text()
        self.assertEqual(re.findall(r'^([A-Za-z0-9_.-]+)==([^\s]+)',text,re.M),expected)
        for block in text.split('\n\n'):
            if '==' in block:self.assertRegex(block,r'--hash=sha256:[a-f0-9]{64}')
        for filename in ('Dockerfile','.github/workflows/checks.yml'):
            source=(root/filename).read_text()
            self.assertIn('--require-hashes --only-binary=:all: -r requirements.lock',source)

    def test_multidict_items_operations_do_not_retain_operand_references(self):
        from multidict import CIMultiDict
        item=object();mapping=CIMultiDict(seed='x');operand=[(str(i),item) for i in range(100)]
        for operation in (lambda:operand|mapping.items(),lambda:mapping.items()-operand,
                          lambda:mapping.items()&operand):
            gc.collect();before=sys.getrefcount(item)
            operation();gc.collect()
            self.assertEqual(sys.getrefcount(item),before)
