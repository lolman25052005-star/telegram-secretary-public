"""Bound old delivery tombstones without accepting replayed old messages."""
from contextlib import closing
import inspect
import sqlite3
import time
import unittest
import test_business_storage as fixture
storage=fixture.storage
class EventRetentionTests(unittest.TestCase):
    setUp=fixture.BusinessStorageTests.setUp
    def test_old_claims_are_pruned_and_recent_duplicate_preserved(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            db.execute('INSERT INTO business_events VALUES(?,?)',('old','2000-01-01T00:00:00'))
        self.assertTrue(storage.claim_business_event('fresh'))
        self.assertFalse(storage.claim_business_event('fresh'))
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM business_events WHERE event_key='old'").fetchone())
    def test_old_source_cannot_reenter_after_tombstone_prune(self):
        kwargs={'source_time':time.time()-31*86400} if 'source_time' in inspect.signature(storage.claim_business_event).parameters else {}
        self.assertFalse(storage.claim_business_event('old-replay',**kwargs))
if __name__=='__main__':unittest.main()
