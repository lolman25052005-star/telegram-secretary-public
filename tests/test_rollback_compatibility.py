"""C19 target-specific, owner-preserving rollback controls on synthetic data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from scripts.prepare_rollback import prepare, restore

DEPLOYED = '5699c8ab0fbb0300e6355f62c9f0559c3e189ba7'
ADAPTIVE = '951a972ce6586b514f5d8cd10f4b6842f4eebcdb'


class RollbackCompatibilityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.database = Path(temp.name) / 'synthetic.sqlite'
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('CREATE TABLE personalization_policy(owner_id,connection_id,chat_id,revision,context_epoch,config)')
            db.execute('CREATE TABLE style_adaptation_state(owner_id,connection_id,chat_id,enabled,version)')
            for chat, adaptation, override in ((1,0,True),(2,1,True),(3,0,None),(4,0,False)):
                db.execute('INSERT INTO personalization_policy VALUES(101,?,?,5,7,?)',
                           ('synthetic',chat,json.dumps({'enabled':override,'style':'friendly'})))
                db.execute('INSERT INTO style_adaptation_state VALUES(101,?,?,?,1)',('synthetic',chat,adaptation))
            db.commit()

    def policies(self):
        with closing(sqlite3.connect(self.database)) as db:
            return [(chat, revision, json.loads(raw)) for chat,revision,raw in
                    db.execute('SELECT chat_id,revision,config FROM personalization_policy ORDER BY chat_id')]

    def test_actual_deployed_version_has_no_collector_and_keeps_all_flags(self):
        before = self.database.read_bytes()
        value = prepare(self.database,DEPLOYED,apply=True)
        self.assertFalse(value['target_has_collector'])
        self.assertEqual(value['affected_dialogues'],0)
        self.assertEqual(self.database.read_bytes(),before)

    def test_older_collector_uses_legacy_enabled_field_only_for_adaptation_off(self):
        before = self.database.read_bytes()
        self.assertEqual(prepare(self.database,ADAPTIVE)['affected_dialogues'],2)
        self.assertEqual(self.database.read_bytes(),before)
        prepare(self.database,ADAPTIVE,apply=True)
        rows = self.policies()
        self.assertEqual([r[2]['enabled'] for r in rows],[False,True,False,False])
        self.assertEqual([r[1] for r in rows],[6,5,6,5])
        self.assertEqual(prepare(self.database,ADAPTIVE,apply=True)['affected_dialogues'],0)
        self.assertEqual(restore(self.database,apply=True)['restored_dialogues'],2)
        self.assertEqual([r[2]['enabled'] for r in self.policies()],[True,True,None,False])

    def test_new_owner_edit_is_not_overwritten_by_restore(self):
        prepare(self.database,ADAPTIVE,apply=True)
        with closing(sqlite3.connect(self.database)) as db:
            db.execute('UPDATE personalization_policy SET revision=revision+1 WHERE chat_id=1')
            db.commit()
        self.assertEqual(restore(self.database,apply=True),{'restored_dialogues':1,'conflicts':1,'applied':True})
        self.assertFalse(self.policies()[0][2]['enabled'])

    def test_unknown_target_is_rejected_without_mutation(self):
        before = self.database.read_bytes()
        with self.assertRaises(ValueError):
            prepare(self.database,'unknown',apply=True)
        self.assertEqual(self.database.read_bytes(),before)
