"""Synthetic durable budget tests; no credentials, network or user history."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import abuse_limits as a


class DurableLimitsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)/'test.db'
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','7')")
        self.now = 1791360000.0
        self.limits = a.AbuseLimits(self.path, clock=lambda: self.now)
        self.scope = a.RequestScope(7,'connection',42,'event')

    def video(self, *, number='event', chat=42):
        scope = replace(self.scope,request_id=number,chat_id=chat)
        video = self.limits.begin_video(scope, 'file-'+number)
        return replace(scope,video_ids=(video,))

    def permit(self, scope, kind='dialog', model='gpt-5.6-sol', fingerprint='payload'):
        return self.limits.admit_provider(kind,model,fingerprint,scope=scope)

    def used(self, video):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT reserved_micro_usd FROM abuse_videos WHERE video_id=?',(video,)).fetchone()[0]

    def test_cap_includes_asr_frames_reply_and_auto_upgrade(self):
        scope=self.video()
        a.reserve_asr(self.permit(scope,'transcription','gpt-4o-mini-transcribe-2025-12-15'))
        a.reserve_cost(self.permit(scope,'video'),2000,700)  # 24,000
        a.reserve_cost(self.permit(scope,'dialog','gpt-5.6-luna'),4000,1024)  # 2,229
        a.reserve_cost(self.permit(scope,'dialog'),5000,1024)  # 45,480
        self.assertEqual(self.used(scope.video_ids[0]),101709)
        with self.assertRaisesRegex(a.AbuseRejected,'video_budget_exceeded'):
            a.reserve_cost(self.permit(scope,'extra'),16000,1100)
        self.assertEqual(self.used(scope.video_ids[0]),101709)

    def test_exact_20_cent_boundary(self):
        scope=self.video()
        permit=self.permit(scope)
        a.reserve_cost(permit,23616,4096)
        self.assertEqual(self.used(scope.video_ids[0]),200000)
        with self.assertRaisesRegex(a.AbuseRejected,'video_budget_exceeded'):
            a.reserve_cost(self.permit(scope,'image'),1,1)

    def test_reservations_survive_restart_and_are_not_refunded(self):
        scope=self.video()
        a.reserve_cost(self.permit(scope),20000,4096)
        self.limits=a.AbuseLimits(self.path,clock=lambda:self.now)
        with self.assertRaisesRegex(a.AbuseRejected,'video_budget_exceeded'):
            a.reserve_asr(self.permit(scope,'transcription','gpt-4o-mini-transcribe-2025-12-15'))

    def test_dedup_survives_restart(self):
        self.permit(self.scope)
        self.limits=a.AbuseLimits(self.path,clock=lambda:self.now)
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_duplicate'):
            self.permit(replace(self.scope,request_id='resend'))

    def test_new_message_ids_do_not_reset_peer_minute_quota(self):
        for n in range(6):
            self.permit(replace(self.scope,request_id=str(n)),fingerprint=str(n))
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):
            self.permit(replace(self.scope,request_id='7'),fingerprint='7')

    def test_rolling_daily_quota_survives_utc_midnight(self):
        for n in range(60):
            self.now+=121
            self.permit(replace(self.scope,request_id=str(n)),fingerprint=str(n))
        self.now+=3601
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):
            self.permit(replace(self.scope,request_id='61'),fingerprint='61')

    def test_video_duplicate_file_across_new_message_ids(self):
        self.limits.begin_video(self.scope,'same-file')
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_duplicate'):
            self.limits.begin_video(replace(self.scope,request_id='new'),'same-file')

    def test_video_and_work_attempts_are_consumed_before_decode(self):
        for n in range(3): self.limits.begin_video(replace(self.scope,request_id=str(n)),str(n))
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):
            self.limits.begin_video(replace(self.scope,request_id='4'),'4')
        for n in range(8): self.limits.admit_work('image',replace(self.scope,request_id=str(n)),str(n),1024)
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):
            self.limits.admit_work('document',replace(self.scope,request_id='9'),'9',1024)

    def test_counters_do_not_store_raw_content(self):
        self.permit(self.scope,fingerprint='VERY PRIVATE CONTENT')
        self.assertNotIn(b'VERY PRIVATE CONTENT',self.path.read_bytes())

    def test_wrong_owner_or_cross_chat_video_is_denied(self):
        with self.assertRaises(a.AbuseRejected): self.permit(replace(self.scope,owner_id=8))
        scope=self.video()
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_scope_invalid'):
            self.permit(replace(scope,chat_id=43))

    def test_unknown_or_expired_video_price_fails_closed(self):
        scope=self.video()
        with self.assertRaisesRegex(a.AbuseRejected,'video_cost_unavailable'):
            self.permit(scope,model='grok-unpriced')
        self.now=a.PRICE_VALID_UNTIL
        with self.assertRaisesRegex(a.AbuseRejected,'video_cost_unavailable'):
            self.permit(scope)
        # Non-video requests remain guarded by counts without a made-up price.
        self.permit(self.scope,model='other-configured-model')

    def test_failed_or_invalid_exact_count_cannot_reserve(self):
        scope=self.video()
        for count in (None,True,-1,0,272001):
            with self.assertRaisesRegex(a.AbuseRejected,'video_cost_unavailable'):
                a.reserve_cost(self.permit(scope,kind='test',fingerprint=str(count)),count,1024)
        self.assertEqual(self.used(scope.video_ids[0]),0)

    def test_two_videos_each_pay_full_shared_reply_atomically(self):
        one=self.video(number='one');two=self.video(number='two')
        a.reserve_cost(self.permit(one,'old'),20000,4096)
        combined=replace(one,video_ids=one.video_ids+two.video_ids)
        with self.assertRaisesRegex(a.AbuseRejected,'video_budget_exceeded'):
            a.reserve_cost(self.permit(combined),4000,1024)
        self.assertEqual(self.used(two.video_ids[0]),0)

    def test_concurrent_reservations_cannot_exceed_cap(self):
        scope=self.video()
        permits=[self.permit(scope,kind='test',fingerprint=str(i)) for i in range(3)]
        def reserve(p):
            try: a.reserve_cost(p,10000,1024);return True
            except a.AbuseRejected:return False
        with ThreadPoolExecutor(max_workers=3) as pool: self.assertEqual(sum(pool.map(reserve,permits)),2)
        self.assertEqual(self.used(scope.video_ids[0]),140960)

    def test_same_permit_cannot_be_reused(self):
        scope=self.video();permit=self.permit(scope)
        a.reserve_cost(permit,100,256)
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_duplicate'):a.reserve_cost(permit,100,256)

    def test_context_is_reset_on_failure(self):
        scope=self.video()
        with self.assertRaises(ValueError):
            with a.bind_scope(scope):
                self.assertTrue(a.has_video_budget())
                raise ValueError()
        self.assertFalse(a.has_video_budget())

    def test_missing_production_initialization_fails_closed(self):
        with patch.object(a,'_runtime',None),patch.dict('os.environ',{'SECRETARY_ENV':'staging'}):
            with self.assertRaisesRegex(a.AbuseRejected,'abuse_limits_unavailable'):a.admit_provider('dialog','gpt-5.6-sol')

    def test_clock_rollback_does_not_reset_counts(self):
        for n in range(6):self.permit(replace(self.scope,request_id=str(n)),fingerprint=str(n))
        self.now-=3600
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):self.permit(replace(self.scope,request_id='7'),fingerprint='7')

    def test_token_count_has_separate_bounded_allowance(self):
        for _ in range(60):self.permit(self.scope,kind='token_count')
        self.permit(self.scope)
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_rate_limit'):self.permit(self.scope,kind='token_count')

    def test_database_failure_never_becomes_unlimited(self):
        self.path.write_bytes(b'not-a-database')
        with self.assertRaisesRegex(a.AbuseRejected,'abuse_limits_unavailable'):self.permit(self.scope)
