"""Actual provider boundary, including returned invalid usage, errors and cancellation."""
import ast
import asyncio
from contextlib import closing
from datetime import datetime, timezone, timedelta
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as S
import unittest
from unittest.mock import patch
import storage
import usage_meter as meter


class CompleteUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.sqlite'
        p=patch.object(storage,'DB_PATH',self.path);p.start();self.addCleanup(p.stop)
        storage.initialize_storage()

    async def test_returned_usage_distinct_functions_and_no_payload_storage(self):
        response=S(usage=S(input_tokens=20,output_tokens=10,input_tokens_details=S(cached_tokens=5)),
                   output_text='THIS CONTENT MUST NOT BE STORED')
        async def call():return response
        for kind in ('dialog','document','mail','summary','owner_task'):
            self.assertIs(await meter.measured_async(call,model='gpt-5.6-luna',kind=kind),response)
        report=meter.call_summary()
        self.assertEqual(report['calls'],5)
        self.assertEqual(sum(r['input_tokens'] for r in report['kinds']),100)
        self.assertEqual(meter.usage_summary()['calls'],5)
        self.assertNotIn(b'THIS CONTENT',self.path.read_bytes())

    async def test_error_cancellation_missing_usage_remain_unknown_and_never_retry(self):
        calls=0
        async def fail():
            nonlocal calls
            calls+=1
            raise TimeoutError('private request information')
        with self.assertRaises(TimeoutError):
            await meter.measured_async(fail,model='gpt-5.6-sol',kind='dialog')
        async def cancel():raise asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await meter.measured_async(cancel,model='gpt-5.6-sol',kind='dialog')
        async def unknown():return S()
        await meter.measured_async(unknown,model='gpt-4o-mini-transcribe-2025-12-15',kind='transcription')
        report=meter.call_summary()
        self.assertEqual(calls,1);self.assertEqual(report['calls'],3)
        self.assertEqual(sum(r['usage_known'] for r in report['kinds']),0)
        self.assertFalse(next(r for r in report['kinds'] if r['kind']=='transcription')['price_known'])
        self.assertNotIn(b'private request',self.path.read_bytes())

    async def test_completion_idempotent_and_crash_visible_after_reopen(self):
        key=meter._begin('gpt-5.6-luna','image')
        meter._complete(key,'returned',S(input_tokens=5,output_tokens=2))
        meter._complete(key,'returned',S(input_tokens=500,output_tokens=200))
        meter._begin('gpt-5.6-luna','video')
        report=meter.call_summary()
        self.assertEqual(report['calls'],2)
        self.assertEqual(sum(r['input_tokens'] for r in report['kinds']),5)
        self.assertEqual(meter.usage_summary()['calls'],1)
        self.assertEqual(next(r for r in report['kinds'] if r['kind']=='video')['state'],'started')

    async def test_storage_failure_cannot_suppress_provider_result(self):
        async def call():return 'done'
        with patch.object(storage,'DB_PATH',self.path/'missing'):
            self.assertEqual(await meter.measured_async(call,model='gpt-5.6-luna',kind='dialog'),'done')

    def test_midnight_completion_uses_same_admission_day_in_both_views(self):
        now=datetime(2026,10,11,23,59,59,tzinfo=timezone.utc)
        with patch.object(meter,'datetime',S(now=lambda _tz:now)):
            key=meter._begin('gpt-5.6-luna','dialog')
            now=datetime(2026,10,12,0,0,2,tzinfo=timezone.utc)
            meter._complete(key,'returned',S(input_tokens=20,output_tokens=10))
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT day FROM ai_call_metrics').fetchone()[0],'2026-10-11')
            self.assertEqual(db.execute('SELECT day FROM ai_usage_daily').fetchone()[0],'2026-10-11')

    def connect(self):
        return sqlite3.connect(self.path)

    def test_retention_prunes_daily_totals_even_after_unknown_usage(self):
        now=datetime(2026,10,11,tzinfo=timezone.utc)
        old=(now-timedelta(days=91)).date().isoformat()
        boundary=(now-timedelta(days=90)).date().isoformat()
        with closing(self.connect()) as db,db:
            meter._schema(db);meter._metrics_schema(db)
            db.executemany('INSERT INTO ai_usage_daily VALUES(?,?,?,?,?,?,?)',
                [(day,'gpt-5.6-luna','dialog',1,20,0,10) for day in (old,boundary)])
            db.executemany('INSERT INTO ai_call_metrics VALUES(?,?,?,?,?,?,?,?,?)',
                [(day,day,'gpt-5.6-luna','dialog','returned',1,20,0,10) for day in (old,boundary)])
        with patch.object(meter,'datetime',S(now=lambda _tz:now)):
            key=meter._begin('gpt-5.6-luna','dialog')
            meter._complete(key,'error_or_uncertain')
        with closing(self.connect()) as db:
            self.assertEqual([r[0] for r in db.execute('SELECT day FROM ai_usage_daily')],[boundary])
            self.assertNotIn(old,[r[0] for r in db.execute('SELECT day FROM ai_call_metrics')])
        self.assertEqual(meter.usage_summary()['calls'],1)
        self.assertEqual(meter.call_summary()['calls'],2)

    def test_all_current_paid_provider_boundaries_are_metered(self):
        root=Path(__file__).resolve().parents[1]
        found=0
        for name in ('ai.py','xai_runtime.py','voice_pipeline.py','owner_tasks.py','miniapp_service.py','mail_summary.py','summary_synthesis.py','file_service.py'):
            tree=ast.parse((root/name).read_text(encoding='utf-8'))
            parents={child:node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
            for node in ast.walk(tree):
                if not isinstance(node,ast.Call):continue
                source=ast.unparse(node.func)
                if not source.endswith(('.responses.create','.responses.parse','.audio.transcriptions.create')):continue
                found+=1
                self.assertIsInstance(parents[node],ast.Lambda,name)
                self.assertIn(ast.unparse(parents[parents[node]].func),{'measured_async','measured_sync'},name)
        self.assertEqual(found,12)
