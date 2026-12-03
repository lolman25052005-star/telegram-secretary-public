"""Synthetic SQLite tests for exact owner-job ownership through task lifecycle."""
import asyncio
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import owner_tasks
from owner_attempts import OwnerAttemptLedger
from owner_tasks import OwnerPolicy, OwnerRequest, OwnerTaskQueue


class OwnerQueueLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'synthetic.sqlite'
        self.connect = lambda: sqlite3.connect(self.path, timeout=1)
        self.ledger = OwnerAttemptLedger(self.connect)
        self.ledger.initialize()
        self.owner = 101
        self.generate = AsyncMock(return_value='Synthetic answer')
        self.deliver = AsyncMock()
        self.reports = []
        self.policy = OwnerPolicy(enabled=True, request_timeout=10, delivery_timeout=2)
        self.queue = self.make_queue()
        self.factory = asyncio.create_task
        self.failed_coroutines = []
        self.addCleanup(self.close_failed_coroutines)

    def close_failed_coroutines(self):
        # Also keeps the intentionally failing baseline reproduction warning-free.
        for coroutine in self.failed_coroutines:
            coroutine.close()

    def fail_worker(self, coroutine, *args, **kwargs):
        if kwargs.get('name') == 'secretary-owner-task':
            self.failed_coroutines.append(coroutine)
            raise RuntimeError('synthetic-private-task-factory-detail')
        return self.factory(coroutine, *args, **kwargs)

    def make_queue(self, **changes):
        queue = OwnerTaskQueue(registered_owner=lambda: self.owner, ledger=self.ledger,
            generate=self.generate, deliver=self.deliver, report=self.reports.append,
            policy=replace(self.policy, **changes))
        self.addAsyncCleanup(queue.close)
        return queue

    def request(self, number):
        return OwnerRequest(999, 101, 101, number, f'Synthetic task {number}')

    def submit(self, number, queue=None):
        return (queue or self.queue).submit(self.request(number), check_owner_passed=True)

    def statuses(self):
        with closing(self.connect()) as db:
            return dict(db.execute('SELECT message_id,status FROM owner_task_attempts'))

    async def settled(self, queue=None):
        queue = queue or self.queue
        await asyncio.wait_for(queue.join(), 5)
        await asyncio.sleep(0)
        self.assertFalse(queue.workers)
        self.assertEqual(queue.jobs.qsize(), 0)
        self.assertEqual(queue.jobs._unfinished_tasks, 0)
        self.assertEqual(queue.starting, 0)

    async def test_creation_failure_closes_coroutine_and_releases_assigned_job(self):
        error = None
        with patch.object(owner_tasks.asyncio, 'create_task', self.fail_worker):
            try:
                result = self.submit(1)
            except Exception as caught:
                error = type(caught).__name__
        self.assertIsNone(error, 'An admitted job must fail closed without escaping scheduling errors')
        self.assertEqual(result, 'accepted')
        self.assertEqual(len(self.failed_coroutines), 1)
        self.assertIsNone(self.failed_coroutines[0].cr_frame)
        await self.settled()
        self.assertEqual(self.statuses(), {1: 'storage_failed'})
        self.generate.assert_not_awaited()
        self.deliver.assert_not_awaited()
        self.assertEqual(len(self.reports), 1)
        self.assertTrue(self.reports[0].ledger_recorded)
        self.assertNotIn('private', repr(self.reports))

    async def test_failed_job_never_runs_with_next_fresh_request_or_after_restart(self):
        with patch.object(owner_tasks.asyncio, 'create_task', self.fail_worker):
            try:
                self.submit(1)
            except RuntimeError:
                pass  # Baseline leaves the job queued here, which the assertion catches.
        self.assertEqual(self.submit(2), 'accepted')
        await asyncio.wait_for(self.queue.join(), 5)
        self.assertEqual([call.args[1] for call in self.generate.await_args_list],
                         ['Synthetic task 2'])
        self.assertEqual(self.statuses(), {1: 'storage_failed', 2: 'delivered'})
        await self.queue.close()
        self.ledger = OwnerAttemptLedger(self.connect)
        self.ledger.initialize()
        reopened = self.make_queue()
        self.assertEqual(self.submit(1, reopened), 'duplicate')
        self.assertEqual(self.submit(2, reopened), 'duplicate')
        await self.settled(reopened)
        self.generate.assert_awaited_once()

    async def test_cancel_before_first_step_consumes_job_and_balances_join(self):
        self.assertEqual(self.submit(1), 'accepted')
        task, = self.queue.workers
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertEqual(self.queue.jobs.qsize(), 0)
        self.assertEqual(self.statuses(), {1: 'cancelled'})
        await self.settled()
        self.generate.assert_not_awaited()
        self.assertEqual(self.submit(1), 'duplicate')
        self.assertEqual(self.submit(2), 'accepted')
        await self.settled()
        self.assertEqual([c.args[1] for c in self.generate.await_args_list], ['Synthetic task 2'])

    async def test_cancelled_starter_preserves_other_accepted_fifo_job(self):
        self.assertEqual(self.submit(1), 'accepted')
        self.assertEqual(self.submit(2), 'accepted')
        self.assertEqual(self.submit(3), 'busy')  # Startup still consumes waiting capacity.
        task, = self.queue.workers
        task.cancel()
        await self.settled()
        self.assertEqual(self.statuses(), {1: 'cancelled', 2: 'delivered'})
        self.assertEqual([c.args[1] for c in self.generate.await_args_list], ['Synthetic task 2'])
        self.assertEqual(len(self.reports), 2)

    async def test_close_before_first_step_cancels_assigned_and_waiting_jobs(self):
        self.submit(1)
        self.submit(2)
        await self.queue.close()
        await self.settled()
        self.assertEqual(self.statuses(), {1: 'cancelled', 2: 'cancelled'})
        self.assertEqual(self.submit(3), 'closed')
        self.generate.assert_not_awaited()

    async def test_spawn_failure_does_not_cancel_or_repeat_other_live_worker(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def generate(selection, text):
            if text == 'Synthetic task 1':
                entered.set()
                await release.wait()
            return 'Synthetic answer'
        self.generate.side_effect = generate
        queue = self.make_queue(max_in_flight=2)
        self.submit(1, queue)
        await asyncio.wait_for(entered.wait(), 5)
        original, = queue.workers
        with patch.object(owner_tasks.asyncio, 'create_task', self.fail_worker):
            self.assertEqual(self.submit(2, queue), 'accepted')
        self.assertIn(original, queue.workers)
        self.assertFalse(original.done())
        self.assertEqual(self.submit(3, queue), 'accepted')
        self.assertEqual(self.submit(4, queue), 'accepted')
        release.set()
        await self.settled(queue)
        self.assertCountEqual([c.args[1] for c in self.generate.await_args_list],
                              ['Synthetic task 1', 'Synthetic task 3', 'Synthetic task 4'])
        self.assertEqual(self.statuses(), {1: 'delivered', 2: 'storage_failed',
                                          3: 'delivered', 4: 'delivered'})

    async def test_persistent_factory_failure_handles_each_waiting_job_once(self):
        entered = asyncio.Event()
        async def blocked(*args):
            entered.set()
            await asyncio.Event().wait()
        self.generate.side_effect = blocked
        self.submit(1)
        await asyncio.wait_for(entered.wait(), 5)
        self.submit(2)
        self.submit(3)
        task, = self.queue.workers
        with patch.object(owner_tasks.asyncio, 'create_task', self.fail_worker):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.sleep(0)
        await self.settled()
        self.assertEqual(len(self.failed_coroutines), 2)
        self.assertTrue(all(c.cr_frame is None for c in self.failed_coroutines))
        self.assertEqual(self.statuses(), {1: 'cancelled', 2: 'storage_failed', 3: 'storage_failed'})
        self.assertEqual([r.key[-1] for r in self.reports], [1, 2, 3])
        self.generate.assert_awaited_once()

    async def test_transient_replacement_failure_preserves_later_fifo_job(self):
        entered = asyncio.Event()
        async def generate(selection, text):
            if text == 'Synthetic task 1':
                entered.set()
                await asyncio.Event().wait()
            return 'Synthetic answer'
        self.generate.side_effect = generate
        self.submit(1)
        await asyncio.wait_for(entered.wait(), 5)
        self.submit(2)
        self.submit(3)
        attempted = []
        def fail_once(coroutine, *args, **kwargs):
            if kwargs.get('name') == 'secretary-owner-task':
                attempted.append(True)
                if len(attempted) == 1:
                    return self.fail_worker(coroutine, *args, **kwargs)
            return self.factory(coroutine, *args, **kwargs)
        task, = self.queue.workers
        with patch.object(owner_tasks.asyncio, 'create_task', fail_once):
            task.cancel()
            await self.settled()
        self.assertEqual(len(attempted), 2)
        self.assertEqual(self.statuses(), {1: 'cancelled', 2: 'storage_failed', 3: 'delivered'})
        self.assertEqual([c.args[1] for c in self.generate.await_args_list],
                         ['Synthetic task 1', 'Synthetic task 3'])

    async def test_running_cancellation_keeps_slot_until_provider_acknowledges(self):
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def generate(selection, text):
            if text == 'Synthetic task 1':
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await release.wait()
                    raise
            return 'Synthetic answer'
        self.generate.side_effect = generate
        self.submit(1)
        await asyncio.wait_for(entered.wait(), 5)
        self.submit(2)
        task, = self.queue.workers
        task.cancel()
        await asyncio.wait_for(cancelled.wait(), 5)
        self.assertEqual(self.queue.workers, {task})
        self.assertEqual(self.queue.jobs.qsize(), 1)
        self.generate.assert_awaited_once()
        release.set()
        await self.settled()
        self.assertEqual(self.statuses(), {1: 'cancelled', 2: 'delivered'})

    async def test_uncertain_finish_cannot_replay_failed_reservation(self):
        with patch.object(self.ledger, 'finish', side_effect=RuntimeError('synthetic-private-db')):
            with patch.object(owner_tasks.asyncio, 'create_task', self.fail_worker):
                self.submit(1)
        await self.settled()
        self.assertEqual(self.statuses(), {1: 'queued'})
        self.assertFalse(self.reports[0].ledger_recorded)
        self.assertEqual(self.submit(1), 'duplicate')
        self.assertEqual(self.submit(2), 'accepted')
        await self.settled()
        self.assertEqual([c.args[1] for c in self.generate.await_args_list], ['Synthetic task 2'])

    async def test_shutdown_keeps_existing_paid_worker_and_drops_only_waiting(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def generate(*args):
            entered.set()
            await release.wait()
            return 'Must not be delivered after close'
        self.generate.side_effect = generate
        self.submit(1)
        await asyncio.wait_for(entered.wait(), 5)
        self.submit(2)
        closing = asyncio.create_task(self.queue.close())
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        self.assertEqual(len(self.queue.workers), 1)
        release.set()
        await asyncio.wait_for(closing, 5)
        await self.settled()
        self.generate.assert_awaited_once()
        self.deliver.assert_not_awaited()
        self.assertEqual(self.statuses(), {1: 'stale', 2: 'cancelled'})


if __name__ == '__main__':
    unittest.main()
