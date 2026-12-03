"""Synthetic managed health failures; no live Telegram, provider or deployment."""
import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import runtime_health as health


class ComponentHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.marker = self.root / 'health'
        self.db = self.root / 'synthetic.db'
        sqlite3.connect(self.db).close()
        env = patch.dict(os.environ, {'SECRETARY_HEALTH_FILE': str(self.marker),
                                     'SECRETARY_MINIAPP_ENABLED': '1'})
        env.start()
        self.addCleanup(env.stop)
        self.application = SimpleNamespace(bot_data={'miniapp_status': 'ready'})

    async def record(self):
        with patch('storage.DB_PATH', self.db):
            await health.record_component_health(self.application, health.QueueHealth())

    async def test_poll_alone_cannot_mask_failed_miniapp(self):
        health.record_successful_poll()
        self.assertFalse(health.runtime_is_healthy())
        self.application.bot_data['miniapp_status'] = 'unavailable'
        await self.record()
        self.assertTrue(health.polling_is_healthy())
        self.assertFalse(health.runtime_is_healthy())
        self.application.bot_data['miniapp_status'] = 'ready'
        await self.record()
        self.assertTrue(health.runtime_is_healthy())

    async def test_committed_db_write_is_required_and_missing_database_not_created(self):
        health.record_successful_poll()
        await self.record()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM runtime_health_state').fetchone()[0], 1)
        self.db.unlink()
        await self.record()
        self.assertFalse(self.db.exists())
        self.assertFalse(health.runtime_is_healthy())

    async def test_database_write_failure_not_hidden_by_successful_poll(self):
        health.record_successful_poll()
        with patch.object(health, 'probe_database', side_effect=sqlite3.OperationalError('synthetic')):
            await self.record()
        self.assertFalse(health.runtime_is_healthy())

    async def test_stale_component_and_mismatched_process_rejected(self):
        health.record_successful_poll()
        await self.record()
        path = self.marker.with_suffix('.components')
        good = json.loads(path.read_text())
        for change in [{'pid': os.getpid()+1}, {'pid': True}, {'monotonic': time.monotonic()-121},
                       {'queues': False}, {'database': 1}, {'monotonic': float('nan')}]:
            path.write_text(json.dumps(dict(good, **change)))
            self.assertFalse(health.runtime_is_healthy())

    def test_business_queue_honours_wait_but_detects_stall_and_progress(self):
        state = SimpleNamespace(pending={1: object()}, version=1, worker=object())
        runtime = SimpleNamespace(conversations={'synthetic': state}, _reply_deadline=lambda _: 1200)
        self.application.bot_data['business_runtime'] = runtime
        observer = health.QueueHealth()
        self.assertTrue(observer.check(self.application, 0))
        self.assertTrue(observer.check(self.application, 1201))
        self.assertFalse(observer.check(self.application, 1501))
        state.pending.pop(1)
        self.assertTrue(observer.check(self.application, 1502))

    def test_owner_progress_and_abandoned_summary(self):
        queue = SimpleNamespace(workers={object()}, jobs=asyncio.Queue(), starting=0,
            health_progress_at=0, policy=SimpleNamespace(request_timeout=45, delivery_timeout=10))
        self.application.bot_data['owner_runtime'] = SimpleNamespace(queue=queue)
        observer = health.QueueHealth()
        self.assertTrue(observer.check(self.application, 0))
        self.assertFalse(observer.check(self.application, 116))
        queue.health_progress_at = 117
        self.assertTrue(observer.check(self.application, 117))
        self.application.bot_data['summary_runtime'] = SimpleNamespace(active=True, task=None)
        self.assertFalse(observer.check(self.application, 118))

    async def test_monitor_lifecycle_has_no_extra_provider_requests(self):
        with patch('storage.DB_PATH', self.db):
            await health.start_health_monitor(self.application)
            task = self.application.bot_data['health_monitor']
            await health.start_health_monitor(self.application)
            self.assertIs(task, self.application.bot_data['health_monitor'])
            await health.stop_health_monitor(self.application)
        self.assertNotIn('health_monitor', self.application.bot_data)
        self.assertTrue(task.done())
        self.assertFalse(health.runtime_is_healthy())


if __name__ == '__main__':
    unittest.main()
