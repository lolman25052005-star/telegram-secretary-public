"""Actual Business/PTB ingress with async barriers, synthetic SQLite and no network."""
import asyncio
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_business_runtime as fixture
from test_business_runtime import ObservedSemaphore, analysis, main, storage, runtime_module


class BusinessDeadlineTests(unittest.IsolatedAsyncioTestCase):
    # Reuse fixture operations, not the inherited synchronous test cases.
    event=fixture.BusinessDispatchTests.event
    deleted_event=fixture.BusinessDispatchTests.deleted_event
    emit=fixture.BusinessDispatchTests.emit
    settle=fixture.BusinessDispatchTests.settle
    replies=fixture.BusinessDispatchTests.replies
    notices=fixture.BusinessDispatchTests.notices
    cleanup_runtime=fixture.BusinessDispatchTests.cleanup_runtime
    wait_thread_signal=fixture.BusinessDispatchTests.wait_thread_signal

    async def asyncSetUp(self):
        for name in ('socket.create_connection','socket.socket.connect','socket.getaddrinfo'):
            guard=patch(name,side_effect=AssertionError('Network disabled in offline tests'))
            guard.start(); self.addCleanup(guard.stop)
        await fixture.BusinessDispatchTests.asyncSetUp(self)

    def new_runtime(self):
        self.async_analyze=AsyncMock(return_value=analysis())
        self.close_analyze=AsyncMock()
        return runtime_module.BusinessRuntime(analyze_async=self.async_analyze,close_analyze=self.close_analyze,
            archive=self.archive,notify=main.notify_important_message,
            edited=main.process_edited_business_message,deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=0,owner_pause_seconds=60,max_ai_in_flight=1),
            clock=lambda:self.now)

    async def test_cancelled_reply_worker_holds_slot_through_repeated_cancel_until_provider_outcome(self):
        entered,release=asyncio.Event(),asyncio.Event()
        cancelled=[]
        async def provider(text):
            if 'First' in text:
                entered.set()
                try: await release.wait()
                except asyncio.CancelledError: cancelled.append(True); raise
            return analysis()
        self.async_analyze.side_effect=provider
        semaphore=ObservedSemaphore(1); self.runtime.ai_slots=semaphore
        await self.emit(self.event(text='First question?')); await asyncio.wait_for(entered.wait(),5)
        worker=self.runtime.conversations[('connection-a',202)].worker
        worker.cancel(); await asyncio.sleep(0); worker.cancel()
        await self.emit(self.event(2,'Second chat question?',chat_id=303))
        await asyncio.wait_for(semaphore.blocked.wait(),5)
        self.assertEqual(self.async_analyze.await_count,1); self.assertFalse(worker.done())
        self.assertFalse(cancelled); self.assertFalse(self.replies())
        release.set(); await self.settle()
        self.assertEqual([r['chat_id'] for r in self.replies()],[303])
        self.assertEqual(self.async_analyze.await_count,2); self.assertFalse(cancelled)

    async def test_owner_takeover_after_start_keeps_slot_and_suppresses_completed_reply(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def provider(text):
            if 'First' in text: entered.set(); await release.wait()
            return analysis()
        self.async_analyze.side_effect=provider
        semaphore=ObservedSemaphore(1); self.runtime.ai_slots=semaphore
        await self.emit(self.event(text='First question?')); await asyncio.wait_for(entered.wait(),5)
        await self.emit(self.event(2,'Отвечу лично',owner=True))
        await self.emit(self.event(3,'Second chat?',chat_id=303))
        await asyncio.wait_for(semaphore.blocked.wait(),5)
        self.assertEqual(self.async_analyze.await_count,1); self.assertFalse(self.replies())
        release.set(); await self.settle()
        self.assertEqual([r['chat_id'] for r in self.replies()],[303])
        await self.emit(self.event(text='First question?')); await self.settle()
        self.assertEqual(self.async_analyze.await_count,2)

    async def test_new_revision_waits_original_then_only_latest_batch_can_reply(self):
        entered,release=asyncio.Event(),asyncio.Event(); active=0; peak=0
        async def provider(text):
            nonlocal active,peak
            active+=1; peak=max(peak,active)
            try:
                if not entered.is_set(): entered.set(); await release.wait()
                return analysis()
            finally: active-=1
        self.async_analyze.side_effect=provider
        await self.emit(self.event(text='First topic?')); await asyncio.wait_for(entered.wait(),5)
        await self.emit(self.event(2,'Second topic?'))
        self.assertEqual(self.async_analyze.await_count,1)
        release.set(); await self.settle()
        self.assertEqual(peak,1); self.assertEqual(self.async_analyze.await_count,2)
        self.assertEqual(len(self.replies()),1)
        self.assertIn('First topic?',self.async_analyze.await_args.args[0])
        self.assertIn('Second topic?',self.async_analyze.await_args.args[0])

    async def test_close_drains_bounded_async_outcome_before_client_cleanup(self):
        entered,ended=asyncio.Event(),asyncio.Event()
        async def provider(text):
            entered.set()
            try:
                async with asyncio.timeout(2): await asyncio.Event().wait()
            finally: ended.set()
        self.async_analyze.side_effect=provider
        async def close(): self.assertTrue(ended.is_set())
        self.close_analyze.side_effect=close
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(),5)
        closing=asyncio.create_task(self.runtime.close()); await asyncio.sleep(0)
        self.assertFalse(closing.done()); self.close_analyze.assert_not_awaited()
        await asyncio.wait_for(closing,5)
        self.assertTrue(ended.is_set()); self.close_analyze.assert_awaited_once()
        self.assertFalse(self.replies()); self.assertEqual(self.async_analyze.await_count,1)
        self.assertEqual(self.runtime.ai_slots._value,1)
        # Runtime cleanup is called again by the reusable fixture.
        self.runtime.close_analyze=None

    async def test_provider_failure_preserves_archive_and_durable_duplicate_without_retry(self):
        self.async_analyze.side_effect=TimeoutError('SYNTHETIC_PRIVATE_FAILURE')
        await self.emit(self.event()); await self.settle()
        self.assertIsNotNone(storage.get_message(202,1)); self.assertFalse(self.replies())
        await self.emit(self.event()); await self.settle()
        self.assertEqual(self.async_analyze.await_count,1)

    async def test_failure_after_worker_cancel_never_reaches_loop_exception_handler(self):
        entered,release=asyncio.Event(),asyncio.Event(); leaked=[]
        loop=asyncio.get_running_loop(); previous=loop.get_exception_handler()
        loop.set_exception_handler(lambda loop,context:leaked.append(context))
        self.addCleanup(loop.set_exception_handler,previous)
        async def provider(text):
            entered.set(); await release.wait()
            raise RuntimeError('SYNTHETIC_PRIVATE_PROVIDER_ERROR')
        self.async_analyze.side_effect=provider
        await self.emit(self.event()); await asyncio.wait_for(entered.wait(),5)
        worker=self.runtime.conversations[('connection-a',202)].worker
        worker.cancel(); await asyncio.sleep(0)
        release.set(); await self.settle(); await asyncio.sleep(0)
        self.assertEqual(leaked,[]); self.assertFalse(self.replies())
        self.assertEqual(self.async_analyze.await_count,1)

    async def test_owner_change_between_child_schedule_and_provider_prevents_paid_call(self):
        original=self.runtime._run_analysis
        async def race(text,state,version):
            storage.set_setting('owner_user_id',404)
            return await original(text,state,version)
        self.runtime._run_analysis=race
        await self.emit(self.event()); await self.settle()
        self.async_analyze.assert_not_awaited(); self.assertFalse(self.replies())
        self.assertFalse(self.runtime.analysis_used)

    async def test_sync_compatibility_cancel_also_waits_real_thread_without_fake_deadline(self):
        await self.runtime.close()
        entered,release=threading.Event(),threading.Event()
        def blocking(text):
            entered.set()
            if not release.wait(10): raise AssertionError('Synthetic barrier watchdog')
            return analysis()
        sync=Mock(side_effect=blocking)
        self.runtime=runtime_module.BusinessRuntime(analyze=sync,archive=self.archive,
            notify=main.notify_important_message,edited=main.process_edited_business_message,
            deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=0,max_ai_in_flight=1),clock=lambda:self.now)
        self.application.bot_data['business_runtime']=self.runtime
        try:
            await self.emit(self.event()); await self.wait_thread_signal(entered)
            worker=self.runtime.conversations[('connection-a',202)].worker
            worker.cancel(); await asyncio.sleep(0)
            self.assertFalse(worker.done()); self.assertEqual(self.runtime.ai_slots._value,0)
        finally: release.set()
        await self.settle(); self.assertFalse(self.replies()); self.assertEqual(sync.call_count,1)


if __name__=='__main__':
    unittest.main()
