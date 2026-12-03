"""Read-only screen snapshots must not write policy or learning state."""
from contextlib import closing
import sqlite3
import unittest
import test_personalization as fixture
storage=fixture.storage

class PersonalizationReadTests(unittest.TestCase):
    setUp=fixture.PersonalizationTests.setUp
    enable=fixture.PersonalizationTests.enable
    def dump(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            return '\n'.join(db.iterdump())
    def test_reads_do_not_expire_policy_or_insert_learning_state(self):
        self.enable(style='flirt',manual_activation=True,expires_at=self.now+1)
        if hasattr(self.store,'initialize'):self.store.initialize(101)
        self.now+=2
        before=self.dump()
        view=getattr(self.store,'read_only',lambda:self.store)()
        self.assertEqual(view.snapshot(self.one).special_state,'stopped_context')
        view.adaptation_view(self.one)
        view.global_settings(101);view.global_reply_timing(101);view.reply_timing_view(101,self.one)
        view.pending_drafts(101);view.examples(self.one,style='friendly');view.calibration_prompt(self.one)
        self.assertEqual(before,self.dump())
    def test_read_view_cannot_mutate_policy(self):
        self.enable()
        if hasattr(self.store,'initialize'):self.store.initialize(101)
        view=getattr(self.store,'read_only',lambda:self.store)()
        before=self.dump()
        with self.assertRaises(Exception):
            view.configure(self.one,expected_revision=view.snapshot(self.one).revision,style='business')
        self.assertEqual(before,self.dump())
if __name__=='__main__':unittest.main()
