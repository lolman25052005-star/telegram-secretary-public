"""Standalone coordinator lifecycle tests; no application/config/network imports."""
import asyncio
from contextlib import redirect_stdout
import io
import unittest
from unittest.mock import AsyncMock, Mock, patch

from summary_runtime import SummaryRuntime


class SummaryRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_slot_no_queue_and_new_trigger_after_completion(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(context, *, expected_owner, owner_guard):
            self.assertTrue(owner_guard())
            entered.set()
            await release.wait()
        sender = AsyncMock(side_effect=send)
        runtime = SummaryRuntime(sender)
        self.addAsyncCleanup(runtime.close)
        self.assertEqual(runtime.submit(object(), expected_owner=101), 'accepted')
        task = runtime.task
        await asyncio.wait_for(entered.wait(), 5)
        for _ in range(128):
            self.assertEqual(runtime.submit(object(), expected_owner=101), 'busy')
        self.assertIs(runtime.task, task)
        sender.assert_awaited_once()
        release.set()
        await task
        await asyncio.sleep(0)
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)
        self.assertEqual(runtime.submit(object(), expected_owner=101), 'accepted')
        await runtime.task
        self.assertEqual(sender.await_count, 2)

    async def test_cancel_before_first_step_releases_slot_and_close_refuses_future_trigger(self):
        sender = AsyncMock()
        runtime = SummaryRuntime(sender)
        self.assertEqual(runtime.submit(object(), expected_owner=101), 'accepted')
        await runtime.close()
        sender.assert_not_awaited()
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)
        self.assertEqual(runtime.submit(object(), expected_owner=101), 'closing')
        await runtime.close()

    async def test_create_task_failure_closes_coroutine_and_releases_reservation(self):
        sender = AsyncMock()
        runtime = SummaryRuntime(sender)
        self.addAsyncCleanup(runtime.close)
        captured = []
        def broken(coroutine, **kwargs):
            captured.append(coroutine)
            raise RuntimeError('SYNTHETIC_PRIVATE_ERROR')
        output = io.StringIO()
        with patch('summary_runtime.asyncio.create_task', side_effect=broken), redirect_stdout(output):
            self.assertEqual(runtime.submit(object(), expected_owner=101), 'unavailable')
        self.assertIsNone(captured[0].cr_frame)
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)
        self.assertNotIn('SYNTHETIC_PRIVATE', output.getvalue())
        self.assertEqual(runtime.submit(object(), expected_owner=101), 'accepted')
        await runtime.task
        sender.assert_awaited_once()

    async def test_transport_failure_is_fixed_safe_and_not_retried(self):
        sender = AsyncMock(side_effect=RuntimeError('SYNTHETIC_PRIVATE_ERROR'))
        runtime = SummaryRuntime(sender)
        self.addAsyncCleanup(runtime.close)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(runtime.submit(object(), expected_owner=101), 'accepted')
            await runtime.task
            await asyncio.sleep(0)
        sender.assert_awaited_once()
        self.assertFalse(runtime.active)
        self.assertNotIn('SYNTHETIC_PRIVATE', output.getvalue())
        self.assertIn('no automatic retry', output.getvalue())

    async def test_close_waits_for_cancellation_cleanup_without_releasing_slot_early(self):
        entered, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        async def send(context, *, expected_owner, owner_guard):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                self.assertFalse(owner_guard())
                await release.wait()
                raise
        runtime = SummaryRuntime(send)
        runtime.submit(object(), expected_owner=101)
        await asyncio.wait_for(entered.wait(), 5)
        closing = asyncio.create_task(runtime.close())
        try:
            await asyncio.wait_for(cancelled.wait(), 5)
            self.assertTrue(runtime.active)
            self.assertFalse(closing.done())
            self.assertEqual(runtime.submit(object(), expected_owner=101), 'closing')
        finally:
            release.set()
            await asyncio.wait_for(closing, 5)
        self.assertFalse(runtime.active)
        self.assertIsNone(runtime.task)

    async def test_invalid_owner_never_constructs_task_and_old_callback_cannot_release_new(self):
        sender = AsyncMock()
        runtime = SummaryRuntime(sender)
        with patch('summary_runtime.asyncio.create_task') as create:
            for owner in (None, True, 0, -1, '101', 2**63):
                self.assertEqual(runtime.submit(object(), expected_owner=owner), 'unauthorized')
        create.assert_not_called()
        replacement = object()
        runtime.task, runtime.active = replacement, True
        done = Mock()
        runtime._finished(done)
        self.assertIs(runtime.task, replacement)
        self.assertTrue(runtime.active)
        done.result.assert_called_once()


if __name__ == '__main__':
    unittest.main()
