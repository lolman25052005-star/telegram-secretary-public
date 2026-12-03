"""Exercise the real revocation bridge, including its empty-query preflight."""
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import Mock, patch

import academic_integration as bridge
from dialog_memory import DialogKey


class AcademicContextGuardTests(unittest.TestCase):
    def setUp(self):
        self.key = DialogKey(101, 'synthetic-business', 202)
        self.snapshot = SimpleNamespace(key=self.key)
        self.store = Mock()
        self.store.category_access.return_value = {}
        self.store.pending_memory.return_value = None
        self.store.status.return_value = {'epoch': 7}
        self.store.policy_for.return_value = {
            'source_ids': [-100123456789], 'groups': ['701-151'], 'courses': ['3']}

    def test_empty_preflight_with_grant_does_not_retrieve_and_still_detects_revocation(self):
        with patch.object(bridge, 'configured_store', return_value=self.store), \
                patch.object(bridge, 'retrieve_organisational') as live, \
                patch.object(bridge, 'retrieve') as historical:
            context = bridge.build_academic_context(self.snapshot, '', Mock(), lambda: True)
        self.assertEqual(context.rendered, '')
        self.assertTrue(context.current())
        live.assert_not_called()
        historical.assert_not_called()
        self.store.status.return_value = {'epoch': 8}
        self.assertTrue(context.current())  # Unrelated source traffic is not revocation.
        self.store.pending_memory.return_value = 8
        self.store.policy_for.return_value = {**self.store.policy_for.return_value,'access_revision':1}
        self.assertFalse(context.current())

    def test_unconfigured_and_missing_historical_index_allow_ordinary_reply(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(bridge, 'configured_store', return_value=None), \
                patch.object(bridge.storage, 'DB_PATH', str(Path(tmp) / 'messages.sqlite')):
            context = bridge.build_academic_context(self.snapshot, 'Когда семинар?', Mock(), lambda: True)
            self.assertEqual(context.rendered, '')
            self.assertTrue(context.current())
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_granted_live_evidence_survives_missing_optional_historical_index(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(bridge, 'configured_store', return_value=self.store), \
                patch.object(bridge, 'retrieve_organisational', return_value={'rendered': 'Разрешённое объявление'}) as live, \
                patch.object(bridge.storage, 'DB_PATH', str(Path(tmp) / 'messages.sqlite')):
            context = bridge.build_academic_context(self.snapshot, 'Когда семинар?', Mock(), lambda: True)
            self.assertEqual(context.rendered, 'Разрешённое объявление')
            self.assertTrue(context.current())
            self.assertEqual(live.call_args.args[1], 'Когда семинар?')


if __name__ == '__main__':
    unittest.main()
