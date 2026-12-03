"""Independent ledger regression checks with synthetic identities and no services."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from abuse_limits import AbuseLimits, AbuseRejected, RequestScope, PRICE_VALID_UNTIL


class AbuseLedgerReviewTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / 'synthetic.db'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
            db.execute('INSERT INTO settings VALUES(?,?)', ('owner_user_id', '101'))
        self.now = PRICE_VALID_UNTIL - 3600
        self.limits = AbuseLimits(self.path, clock=lambda: self.now)
        self.base = RequestScope(101, 'synthetic-connection', 202, 'message-one')

    def video(self, request='message-one'):
        scope = replace(self.base, request_id=request)
        video_id = self.limits.begin_video(scope)
        return replace(scope, video_ids=(video_id,))

    def reserved(self):
        with closing(sqlite3.connect(self.path)) as db:
            return dict(db.execute('SELECT video_id,reserved_micro_usd FROM abuse_videos'))

    def permit(self, scope, fingerprint, *, runtime=None):
        return (runtime or self.limits).admit_provider('dialog', 'gpt-5.6-sol',
                                                      fingerprint, scope=scope)

    def test_restart_preserves_reservations_and_duplicate_attempts(self):
        scope = self.video()
        self.limits.reserve(self.permit(scope, 'first'), 150_000)
        restarted = AbuseLimits(self.path, clock=lambda: self.now)
        with self.assertRaises(AbuseRejected):
            restarted.begin_video(self.base)
        with self.assertRaises(AbuseRejected):
            self.permit(scope, 'first', runtime=restarted)
        second = self.permit(scope, 'second', runtime=restarted)
        with self.assertRaises(AbuseRejected):
            restarted.reserve(second, 60_000)
        self.assertEqual(self.reserved()[scope.video_ids[0]], 150_000)

    def test_multi_video_failure_is_atomic_and_does_not_charge_other_video(self):
        first, second = self.video(), self.video('message-two')
        self.limits.reserve(self.permit(second, 'earlier'), 150_000)
        combined = replace(first, request_id='combined', video_ids=first.video_ids + second.video_ids)
        permit = self.permit(combined, 'combined')
        with self.assertRaises(AbuseRejected):
            self.limits.reserve(permit, 60_000)
        self.assertEqual(self.reserved(), {first.video_ids[0]: 0, second.video_ids[0]: 150_000})
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT reserved FROM abuse_events WHERE event_id=?',
                                       (permit.attempt_id,)).fetchone()[0], 0)

    def test_concurrent_reservations_cannot_exceed_video_cap(self):
        scope = self.video()
        other = AbuseLimits(self.path, clock=lambda: self.now)
        permits = (self.permit(scope, 'one'), self.permit(scope, 'two', runtime=other))
        gate = threading.Barrier(2)

        def reserve(runtime, permit):
            gate.wait(timeout=5)
            try:
                runtime.reserve(permit, 150_000)
                return True
            except AbuseRejected:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve, runtime, permit)
                       for runtime, permit in zip((self.limits, other), permits)]
            self.assertEqual(sorted(future.result(timeout=5) for future in futures), [False, True])
        self.assertEqual(self.reserved()[scope.video_ids[0]], 150_000)

    def test_peer_and_owner_revalidation_reject_cross_identity_usage(self):
        scope = self.video()
        for wrong in (replace(scope, chat_id=303), replace(scope, connection_id='other-connection'),
                      replace(scope, owner_id=999)):
            with self.assertRaises(AbuseRejected):
                self.permit(wrong, 'wrong-peer')
        permit = self.permit(scope, 'before-owner-change')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE settings SET value='999' WHERE key='owner_user_id'")
        with self.assertRaises(AbuseRejected):
            self.limits.reserve(permit, 1000)
        self.assertEqual(self.reserved()[scope.video_ids[0]], 0)

    def test_clock_rollback_cannot_revive_expired_pricing(self):
        scope = self.video()
        permit = self.permit(scope, 'before-expiry')
        self.now = PRICE_VALID_UNTIL + 1
        self.limits.admit_work('document', replace(self.base, request_id='advance-clock'))
        self.now = PRICE_VALID_UNTIL - 1
        restarted = AbuseLimits(self.path, clock=lambda: self.now)
        with self.assertRaises(AbuseRejected):
            self.permit(scope, 'after-expiry-rollback', runtime=restarted)
        with self.assertRaises(AbuseRejected):
            self.limits.reserve(permit, 1000)
        self.assertEqual(self.reserved()[scope.video_ids[0]], 0)


if __name__ == '__main__':
    unittest.main()
