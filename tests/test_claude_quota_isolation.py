"""Prepared before remaining production patches; all fixtures are synthetic."""
from contextlib import closing
from dataclasses import replace
import time
import sys
import json
from contextlib import closing
import sqlite3
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

import abuse_limits as limits
import test_abuse_limits as abuse_fixture
import test_public_file_source as public_fixture
from public_file_source import PublicFileSource, PublicFileError, _public_ip
from public_file_runtime import requested_public_url
import test_video_frames as video_fixture
import test_public_file_runtime as runtime_fixture
from video_frames import extract_video_frames, VideoFramesRejected


class ParentQuotaTests(unittest.TestCase):
    setUp = abuse_fixture.DurableLimitsTests.setUp

    def test_C4_exhausted_peer_daily_quota_cannot_disable_owner(self):
        with self.limits.transaction(self.scope) as (db,now,peer):
            for index in range(300):
                db.execute('''INSERT INTO abuse_events(event_id,owner_id,peer,category,kind,fingerprint,at)
                    VALUES(?,?,?,?,?,?,?)''',(f'peer-{index}',7,peer,'paid','dialog',str(index),now))
        try:
            self.limits.admit_provider('owner','gpt-5.6-luna','synthetic owner request',
                scope=limits.RequestScope(7,request_id='owner-request'))
        except limits.AbuseRejected:
            self.fail('Peer aggregate quota denied an authenticated owner request')

    def test_C4_peer_media_work_does_not_spend_owner_work_pool(self):
        with self.limits.transaction(self.scope) as (db,now,peer):
            for index in range(100):
                db.execute('INSERT INTO abuse_events(event_id,owner_id,peer,category,kind,fingerprint,at,bytes) VALUES(?,?,?,?,?,?,?,?)',
                    (f'work-{index}',7,peer,'work','document',str(index),now,2*1024*1024))
        self.limits.admit_work('document',limits.RequestScope(7,request_id='owner-work'),size=1024)

    def test_C4_new_dialogue_burst_bounded_but_existing_peer_and_owner_remain_available(self):
        for index in range(30):
            self.limits.admit_provider('dialog','gpt-5.6-luna',str(index),scope=replace(self.scope,chat_id=index+1,request_id=str(index)))
        with self.assertRaises(limits.AbuseRejected):
            self.limits.admit_provider('dialog','gpt-5.6-luna','extra',scope=replace(self.scope,chat_id=777,request_id='extra'))
        self.limits.admit_provider('dialog','gpt-5.6-luna','existing',scope=replace(self.scope,chat_id=1,request_id='existing'))
        self.limits.admit_provider('owner','gpt-5.6-luna','owner',scope=limits.RequestScope(7,request_id='owner'))

    def test_C4_spending_notice_is_business_only_and_never_an_admission_cutoff(self):
        import usage_meter
        import storage
        with patch.object(storage,'DB_PATH',self.path):
            usage=NS(input_tokens=300000,output_tokens=1,input_tokens_details=NS(cached_tokens=0))
            with limits.bind_scope(limits.RequestScope(7,request_id='owner')):
                usage_meter.measured_sync(lambda:NS(usage=usage),model='gpt-5.6-sol',kind='owner_task')
            self.assertFalse(usage_meter.business_spending_alert()['exceeded'])
            with limits.bind_scope(self.scope):
                usage_meter.measured_sync(lambda:NS(usage=usage),model='gpt-5.6-sol',kind='dialog')
            alert=usage_meter.business_spending_alert()
            self.assertTrue(alert['exceeded']); self.assertFalse(alert['hard_limit'])
            self.assertAlmostEqual(alert['today_estimated_usd'],1.20002)
            self.limits.admit_provider('dialog','gpt-5.6-luna','after-alert',scope=self.scope)

