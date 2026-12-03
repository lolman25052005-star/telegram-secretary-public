"""Synthetic Telegram dispatch tests. No .env, credentials or external requests."""
import asyncio
from datetime import datetime, timezone
import importlib
import io
from contextlib import redirect_stdout
from pathlib import Path
import sys
import tempfile
import threading
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import abuse_limits  # Keep the shared exception/ContextVar identity outside temporary module aliases.
fake_config = ModuleType("config")
fake_config.TELEGRAM_BOT_TOKEN = "offline-test-placeholder"
fake_ai = ModuleType("ai")
fake_ai.analyze_message = lambda *_: (_ for _ in ()).throw(AssertionError("Unstubbed AI"))
with patch.dict(sys.modules, {"config": fake_config, "ai": fake_ai}):
    main = importlib.import_module("main")
    storage = importlib.import_module("storage")
    runtime_module = importlib.import_module("business_runtime")

from telegram import Chat, Message, Update, User, Voice, Document, BusinessMessagesDeleted
from telegram.ext import Application, MessageHandler, BusinessMessagesDeletedHandler, filters


def analysis(**changes):
    fields = dict(importance=3, category="request", summary="Synthetic request",
                  action_required=False, action=None, event_detected=False,
                  event_date=None, event_time=None, location=None,
                  requires_owner_decision=False, suggested_reply="Информация получена.")
    fields.update(changes)
    return SimpleNamespace(**fields)


class ObservedSemaphore(asyncio.Semaphore):
    """Expose attempted acquisition so tests need not guess scheduler speed."""
    def __init__(self, value):
        super().__init__(value)
        self.attempts = 0
        self.blocked = asyncio.Event()

    async def acquire(self):
        self.attempts += 1
        if self.locked():
            self.blocked.set()
        return await super().acquire()


class ObservedEvent(asyncio.Event):
    def __init__(self):
        super().__init__()
        self.wait_entered = asyncio.Event()

    async def wait(self):
        self.wait_entered.set()
        return await super().wait()


class BusinessDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "synthetic.db"
        self.db_patch = patch.object(storage, "DB_PATH", self.database)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        storage.initialize_storage()
        storage.set_setting("owner_user_id", 101)
        storage.set_setting("notification_chat_id", 101)
        self.now = 10000.0
        self.connection = SimpleNamespace(id="connection-a", is_enabled=True,
                                          user=SimpleNamespace(id=101),
                                          rights=SimpleNamespace(can_reply=True))
        self.bot = SimpleNamespace(id=999, initialize=AsyncMock(), shutdown=AsyncMock(),
                                   get_business_connection=AsyncMock(return_value=self.connection),
                                   send_message=AsyncMock())
        self.analyze = Mock(return_value=analysis())
        self.archive = AsyncMock(return_value=(None, None))
        self.application = (Application.builder().bot(self.bot).updater(None)
                            .job_queue(None).build())
        self.application.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE,
                                                    main.business_message_handler))
        self.application.add_handler(MessageHandler(filters.UpdateType.EDITED_BUSINESS_MESSAGE,
                                                    main.edited_business_message_handler))
        self.application.add_handler(BusinessMessagesDeletedHandler(main.deleted_business_messages_handler))
        self.errors = []
        async def report(update, context):
            self.errors.append(type(context.error).__name__)
        self.application.add_error_handler(report)
        await self.application.initialize()
        self.runtime = self.new_runtime()
        self.application.bot_data["business_runtime"] = self.runtime
        self.addAsyncCleanup(self.cleanup_runtime)

    def new_runtime(self, **overrides):
        return runtime_module.BusinessRuntime(
            analyze=self.analyze, archive=self.archive, notify=main.notify_important_message,
            edited=main.process_edited_business_message, deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=overrides.get("delay", .015),
                                             owner_pause_seconds=60), clock=lambda: self.now,
        )

    async def cleanup_runtime(self):
        await self.runtime.close()
        await self.application.shutdown()
        self.assertEqual(self.errors, [])

    def event(self, message_id=1, text="Вопрос для Виктора?", *, owner=False, chat_id=202,
              edit=False, business_bot=False, sender_bot=False, media=False):
        sender = User(101 if owner else 202, "Synthetic", is_bot=sender_bot)
        message = Message(message_id, datetime.now(timezone.utc), Chat(chat_id, "private"),
                          from_user=sender, text=None if media else text,
                          caption=text if media else None,
                          voice=Voice("synthetic-file", "synthetic-unique", 1, file_size=128) if media else None,
                          business_connection_id="connection-a",
                          sender_business_bot=User(999, "Synthetic bot", is_bot=True) if business_bot else None,
                          edit_date=datetime.now(timezone.utc) if edit else None)
        key = "edited_business_message" if edit else "business_message"
        return Update(message_id, **{key: message})

    def deleted_event(self, *ids, chat_id=202):
        deleted = BusinessMessagesDeleted("connection-a", Chat(chat_id, "private"), list(ids))
        return Update(900, deleted_business_messages=deleted)

    async def emit(self, update):
        await asyncio.wait_for(self.application.process_update(update), 5)

    async def settle(self):
        async def wait():
            while self.runtime.tasks:
                await asyncio.gather(*tuple(self.runtime.tasks), return_exceptions=True)
                await asyncio.sleep(0)
        # This is a deadlock watchdog, not a filesystem speed assertion.
        await asyncio.wait_for(wait(), 10)

    async def wait_thread_signal(self, signal):
        async def wait():
            while not signal.is_set():
                await asyncio.sleep(.001)
        await asyncio.wait_for(wait(), 5)

    async def wait_until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(0)
        await asyncio.wait_for(wait(), 5)

    def replies(self):
        return [call.kwargs for call in self.bot.send_message.await_args_list
                if "business_connection_id" in call.kwargs]

    def notices(self):
        return [call.kwargs for call in self.bot.send_message.await_args_list
                if "business_connection_id" not in call.kwargs]

    async def test_owner_ingress_before_debounce_prevents_ai_and_reply(self):
        # Hold the deadline until the scenario has delivered its updates.
        # A slow CI runner must not turn this into an after-debounce case.
        self.runtime.monotonic = lambda: 0.0
        await self.emit(self.event())
        await self.emit(self.event(2, "Отвечу сам", owner=True))
        await self.settle()
        self.analyze.assert_not_called()
        self.assertFalse(self.replies())
        self.assertIsNone(storage.get_message(202, 1))
        self.assertIsNone(storage.get_message(202, 2))
        self.assertEqual(storage.owner_activity_until("connection-a", 202), self.now + 900)

    async def test_actual_sequential_dispatch_accepts_owner_and_other_chat_while_ai_waits(self):
        started, release = threading.Event(), threading.Event()
        def delayed(text):
            if "First chat" in text:
                started.set()
                if not release.wait(10):
                    raise AssertionError("Synthetic AI barrier timed out")
            return analysis()
        self.analyze.side_effect = delayed
        self.assertEqual(self.application.update_processor.max_concurrent_updates, 1)
        try:
            await self.emit(self.event(text="First chat question?"))
            await self.wait_thread_signal(started)
            await self.emit(self.event(2, "Сам отвечаю", owner=True))
            await self.emit(self.event(3, "Second chat question?", chat_id=303))
            self.assertEqual(storage.owner_activity_until("connection-a", 202), self.now + 900)
            async def other_chat_sent():
                while not any(call["chat_id"] == 303 for call in self.replies()):
                    await asyncio.sleep(.001)
            await asyncio.wait_for(other_chat_sent(), 5)
            self.assertFalse(any(call["chat_id"] == 202 for call in self.replies()))
        finally:
            release.set()
        await self.settle()
        self.assertEqual([call["chat_id"] for call in self.replies()], [303])

    async def test_ingress_does_not_wait_for_media_download(self):
        # Hold the deadline until the scenario has delivered its updates.
        # A slow CI runner must not turn this into an after-debounce case.
        self.runtime.monotonic = lambda: 0.0
        started, release = asyncio.Event(), asyncio.Event()
        async def blocked_archive(*args):
            started.set()
            await release.wait()
            return None, None
        self.archive.side_effect = blocked_archive
        await self.emit(self.event(media=True))
        await asyncio.wait_for(started.wait(), 5)
        await self.emit(self.event(2, owner=True))
        self.assertGreater(storage.owner_activity_until("connection-a", 202), self.now)
        release.set()
        await self.settle()
        self.analyze.assert_not_called()

    async def test_burst_analyzed_once_with_all_topics_and_one_signature(self):
        # Hold the deadline until the scenario has delivered its updates.
        # A slow CI runner must not turn this into an after-debounce case.
        self.runtime.monotonic = lambda: 0.0
        self.analyze.return_value = analysis(suggested_reply="Принято.\n— AI помощник Виктора")
        await self.emit(self.event(1, "Первый вопрос?"))
        await self.emit(self.event(2, "Второй вопрос о другой теме?"))
        await self.wait_until(lambda: not getattr(self.runtime,'_ingress_queues',{})
            and all(not state.ingesting for state in self.runtime.conversations.values()))
        self.runtime.monotonic = lambda: 1.0
        await self.settle()
        self.analyze.assert_called_once()
        text = self.analyze.call_args.args[0]
        self.assertIn("Первый вопрос", text)
        self.assertIn("другой теме", text)
        self.assertEqual(len(self.replies()), 1)
        self.assertEqual(self.replies()[0]["text"].count(runtime_module.SIGNATURE), 1)

    async def test_duplicate_event_no_ai_or_send_repeat_even_after_runtime_restart(self):
        # Caption-only non-speech media tests replay protection independently of
        # the transcript requirement for voice/video inputs.
        event = Update(1,business_message=Message(1,datetime.now(timezone.utc),Chat(202,'private'),
            from_user=User(202,'Synthetic',is_bot=False),caption='Вопрос для Виктора?',
            document=Document('synthetic-document','synthetic-doc-unique',file_name='fixture.txt',file_size=10),
            business_connection_id='connection-a'))
        await self.emit(event)
        await self.emit(event)
        await self.settle()
        await self.runtime.close()
        self.runtime = self.new_runtime()
        self.application.bot_data["business_runtime"] = self.runtime
        await self.emit(event)
        await self.settle()
        self.analyze.assert_called_once()
        self.archive.assert_awaited_once()
        self.assertEqual(len(self.replies()), 1)

    async def test_disabled_voice_does_not_answer_caption_and_status_is_not_repeated(self):
        await self.emit(self.event(media=True));await self.emit(self.event(media=True));await self.settle()
        self.analyze.assert_not_called();self.assertEqual(self.replies(),[])
        self.assertEqual(len(self.notices()),1)
        self.assertIn('Распознавание голосовых и аудио из видео сейчас выключено',self.notices()[0]['text'])

    async def test_business_bot_output_does_not_extend_owner_pause_or_call_ai(self):
        await self.emit(self.event(owner=True, business_bot=True))
        await self.emit(self.event(2, sender_bot=True))
        await self.settle()
        self.analyze.assert_not_called()
        self.assertEqual(storage.owner_activity_until("connection-a", 202), 0)

    async def test_owner_pause_persists_and_only_new_messages_reply_after_expiry(self):
        await self.emit(self.event(owner=True))
        await self.settle()  # First connection must be verified before persistence.
        self.now += 30
        await self.emit(self.event(2, owner=True))
        self.assertEqual(storage.owner_activity_until("connection-a", 202), self.now + 900)
        await self.runtime.close()
        self.runtime = self.new_runtime()
        self.application.bot_data["business_runtime"] = self.runtime
        await self.emit(self.event(3))
        await self.settle()
        self.analyze.assert_not_called()
        self.now += 901
        await self.emit(self.event(4, "Новый вопрос после паузы?"))
        await self.settle()
        self.analyze.assert_called_once_with("Новый вопрос после паузы?")

    async def test_foreign_disabled_missing_owner_fail_before_archive_and_ai(self):
        for number, mode in enumerate(["foreign", "disabled", "missing_owner"], 1):
            with self.subTest(mode=mode):
                self.connection.user.id = 202 if mode == "foreign" else 101
                self.connection.is_enabled = mode != "disabled"
                if mode == "missing_owner":
                    storage.set_setting("owner_user_id", "invalid")
                await self.emit(self.event(number))
                await self.settle()
                self.assertIsNone(storage.get_message(202, number))
        self.analyze.assert_not_called()
        self.archive.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_reply_rights_missing_preserves_archive_without_ai(self):
        self.connection.rights.can_reply = False
        await self.emit(self.event())
        await self.settle()
        self.assertIsNotNone(storage.get_message(202, 1))
        self.analyze.assert_not_called()

    async def test_ack_commands_and_oversized_input_do_not_call_ai(self):
        for index, text in enumerate(["Ок!", "Спасибо.", "/expensive_tool work", "x" * 12001], 1):
            await self.emit(self.event(index, text))
        await self.settle()
        self.analyze.assert_not_called()
        self.assertFalse(self.replies())
        self.assertIsNotNone(storage.get_message(202, 4))

    async def test_edit_before_initial_ingest_cancels_old_reply_and_retains_before_after(self):
        self.runtime.monotonic = lambda: 0.0
        await self.emit(self.event(text="Original synthetic text"))
        await self.emit(self.event(text="Changed synthetic text", edit=True))
        await self.settle()
        self.analyze.assert_not_called()
        row = storage.get_message(202, 1)
        self.assertEqual(row["original_text"], "Original synthetic text")
        self.assertEqual(row["current_text"], "Changed synthetic text")
        self.assertEqual(len(self.notices()), 1)
        self.assertIn("Original synthetic text", self.notices()[0]["text"])
        self.assertIn("Changed synthetic text", self.notices()[0]["text"])

    async def test_delete_during_ai_discards_response_and_duplicate_notification(self):
        started, release = threading.Event(), threading.Event()
        def delayed(text):
            started.set()
            release.wait(10)
            return analysis()
        self.analyze.side_effect = delayed
        try:
            await self.emit(self.event())
            await self.wait_thread_signal(started)
            event = self.deleted_event(1)
            await self.emit(event)
            await self.emit(event)
        finally:
            release.set()
        await self.settle()
        self.assertFalse(self.replies())
        self.assertEqual(storage.get_message(202, 1)["deleted"], 1)
        self.assertEqual(len(self.notices()), 1)

    async def test_ai_failure_keeps_archive_available_for_delete_and_hides_error(self):
        self.analyze.side_effect = RuntimeError("synthetic-private-value-never-print")
        captured = io.StringIO()
        with redirect_stdout(captured):
            await self.emit(self.event(text="Saved before provider failure"))
            await self.settle()
            await self.emit(self.deleted_event(1))
            await self.settle()
        self.assertNotIn("synthetic-private-value", captured.getvalue())
        self.assertIn('не удалось подготовить ответ ИИ',self.notices()[0]['text'])
        self.assertIn("Saved before provider failure", self.notices()[-1]["text"])
        self.assertEqual(len(self.notices()),2)
        self.assertEqual(storage.get_message(202, 1)["deleted"], 1)

    async def test_important_threshold_and_owner_decision_reply(self):
        self.analyze.side_effect = [analysis(importance=6, suggested_reply=""),
                                    analysis(importance=7, requires_owner_decision=True,
                                             suggested_reply="Виктор точно придёт!")]
        await self.emit(self.event(1))
        await self.settle()
        self.assertFalse(self.notices())
        await self.emit(self.event(2))
        await self.settle()
        self.assertEqual(len(self.notices()), 1)
        # Claude N-17: owner cards no longer expose internal importance scores.
        self.assertNotIn("7/10", self.notices()[0]["text"])
        self.assertIn('решения', self.notices()[0]['text'])
        self.assertEqual(self.replies()[0]["text"], runtime_module.OWNER_DECISION_REPLY+'\n\n'+runtime_module.SIGNATURE)
        self.assertNotIn("точно придёт", self.replies()[0]["text"])

    async def test_uncertain_send_is_not_retried_after_duplicate(self):
        self.bot.send_message.side_effect = TimeoutError("synthetic-unconfirmed")
        event = self.event()
        with redirect_stdout(io.StringIO()):
            await self.emit(event)
            await self.settle()
            await self.emit(event)
            await self.settle()
        self.bot.send_message.assert_awaited_once()
        self.analyze.assert_called_once()

    async def test_new_input_during_ai_does_not_start_overlapping_request_for_same_chat(self):
        started, release = threading.Event(), threading.Event()
        calls = []
        def delayed(text):
            calls.append(text)
            if len(calls) == 1:
                started.set()
                release.wait(10)
            return analysis()
        self.analyze.side_effect = delayed
        try:
            await self.emit(self.event(1, "First topic?"))
            await self.wait_thread_signal(started)
            state = self.runtime.conversations[("connection-a", 202)]
            worker = state.worker
            await self.emit(self.event(2, "Additional topic?"))
            await self.wait_until(lambda: state.ingesting == 0 and 2 in state.pending)
            self.assertIs(state.worker, worker)
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
        await self.settle()
        self.assertEqual(len(calls), 2)
        self.assertIn("First topic?", calls[1])
        self.assertIn("Additional topic?", calls[1])
        self.assertEqual(len(self.replies()), 1)

    async def test_owner_takeover_while_waiting_for_ai_slot_prevents_third_ai(self):
        slots = ObservedSemaphore(2)
        self.runtime.ai_slots = slots
        release = threading.Event()
        started = []
        lock = threading.Lock()
        def delayed(text):
            with lock:
                started.append(text)
            release.wait(10)
            return analysis()
        self.analyze.side_effect = delayed
        try:
            await self.emit(self.event(1, "Chat A?", chat_id=202))
            await self.emit(self.event(2, "Chat B?", chat_id=303))
            async def two_started():
                while len(started) < 2:
                    await asyncio.sleep(.001)
            await asyncio.wait_for(two_started(), 5)
            await self.emit(self.event(3, "Chat C?", chat_id=404))
            await asyncio.wait_for(slots.blocked.wait(), 5)
            self.assertEqual(len(started), 2)
            await self.emit(self.event(4, owner=True, chat_id=404))
        finally:
            release.set()
        await self.settle()
        self.assertEqual(len(started), 2)
        self.assertEqual({call["chat_id"] for call in self.replies()}, {202, 303})

    async def test_delete_waits_for_available_media_without_losing_attachment(self):
        started, release = asyncio.Event(), asyncio.Event()
        media = Path(self.temp.name) / "synthetic.ogg"
        self.bot.send_voice = AsyncMock()
        async def download(*args):
            started.set()
            await release.wait()
            media.write_bytes(b"synthetic-voice-fixture")
            return "voice", str(media)
        self.archive.side_effect = download
        await self.emit(self.event(text=None, media=True))
        await asyncio.wait_for(started.wait(), 5)
        await self.emit(self.deleted_event(1))
        release.set()
        await self.settle()
        self.bot.send_voice.assert_awaited_once()
        row = storage.get_message(202, 1)
        self.assertEqual(row["deleted"], 1)
        self.assertEqual(row["media_type"], "voice")
        self.assertEqual(row["summary"], "Получено медиа: voice")
        self.analyze.assert_not_called()

    async def test_connection_rights_change_and_owner_setting_change_invalidate_ai_result(self):
        for mode in ("connection_disabled", "owner_changed"):
            with self.subTest(mode=mode):
                await self.runtime.close()
                self.runtime = self.new_runtime()
                self.application.bot_data["business_runtime"] = self.runtime
                storage.set_setting("owner_user_id", 101)
                started, release = threading.Event(), threading.Event()
                def delayed(text):
                    started.set()
                    release.wait(10)
                    return analysis()
                self.analyze.side_effect = delayed
                try:
                    await self.emit(self.event(20 if mode == "connection_disabled" else 21))
                    await self.wait_thread_signal(started)
                    if mode == "connection_disabled":
                        self.runtime.connection_changed(SimpleNamespace(id="connection-a", is_enabled=False,
                            user=SimpleNamespace(id=101)))
                    else:
                        storage.set_setting("owner_user_id", 404)
                finally:
                    release.set()
                await self.settle()
                self.assertFalse(self.replies())

    async def test_ack_during_ai_cancels_reply_without_reanalyzing_old_message(self):
        started, release = threading.Event(), threading.Event()
        def delayed(text):
            started.set()
            release.wait(10)
            return analysis()
        self.analyze.side_effect = delayed
        try:
            await self.emit(self.event())
            await self.wait_thread_signal(started)
            await self.emit(self.event(2, "Ок!"))
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_called_once()
        self.assertFalse(self.replies())

    async def test_slow_second_ingest_prevents_premature_partial_burst_response(self):
        self.runtime.monotonic = lambda: 0.0
        state = self.runtime._state(("connection-a", 202))
        wake = ObservedEvent()
        state.wake = wake
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def resolve(connection_id):
            nonlocal calls
            calls += 1
            if calls == 3:  # First admission, first ingestion, then second ingestion.
                entered.set()
                await release.wait()
            return self.connection
        self.bot.get_business_connection.side_effect = resolve
        await self.emit(self.event(1, "First topic?"))
        await self.emit(self.event(2, "Second topic?"))
        await asyncio.wait_for(entered.wait(), 5)
        self.runtime.monotonic = lambda: 1.0
        wake.wait_entered.clear()
        wake.set()
        # With the deadline passed, the worker must wait for the active intake.
        await asyncio.wait_for(wake.wait_entered.wait(), 5)
        self.analyze.assert_not_called()
        release.set()
        await self.settle()
        self.analyze.assert_called_once_with("First topic?\n\nSecond topic?")
        self.assertEqual(len(self.replies()), 1)

    async def test_notification_failure_keeps_new_accepted_message(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def failing_notice(*args, **kwargs):
            entered.set()
            await release.wait()
            raise RuntimeError("synthetic-private-notification-error")
        self.runtime.notify = failing_notice
        self.analyze.side_effect = [analysis(importance=7), analysis()]
        captured = io.StringIO()
        with redirect_stdout(captured):
            await self.emit(self.event(1, "First important topic?"))
            await asyncio.wait_for(entered.wait(), 5)
            await self.emit(self.event(2, "New topic while notifying?"))
            state = self.runtime.conversations[("connection-a", 202)]
            await self.wait_until(lambda: state.ingesting == 0 and 2 in state.pending)
            release.set()
            await self.settle()
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(len(self.replies()), 2)
        self.assertNotIn("synthetic-private", captured.getvalue())

    async def test_continuously_changed_burst_has_at_most_two_ai_attempts(self):
        started = [threading.Event(), threading.Event()]
        release = [threading.Event(), threading.Event()]
        calls = 0
        def delayed(text):
            nonlocal calls
            index = calls
            calls += 1
            if index < 2:
                started[index].set()
                release[index].wait(10)
            return analysis()
        self.analyze.side_effect = delayed
        captured = io.StringIO()
        try:
            with redirect_stdout(captured):
                await self.emit(self.event(1, "Topic one?"))
                await self.wait_thread_signal(started[0])
                await self.emit(self.event(2, "Topic two?"))
                release[0].set()
                await self.wait_thread_signal(started[1])
                await self.emit(self.event(3, "Topic three?"))
                release[1].set()
                await self.settle()
        finally:
            for event in release:
                event.set()
        self.assertEqual(calls, 2)
        self.assertFalse(self.replies())
        self.assertIsNotNone(storage.get_message(202, 3))

    async def test_media_download_concurrency_is_bounded(self):
        slots = ObservedSemaphore(2)
        self.runtime.media_slots = slots
        release, two_started = asyncio.Event(), asyncio.Event()
        active = peak = 0
        async def archive(*args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == 2:
                two_started.set()
            await release.wait()
            active -= 1
            return None, None
        self.archive.side_effect = archive
        for message_id in range(1, 6):
            await self.emit(self.event(message_id, text=None, media=True))
        await asyncio.wait_for(two_started.wait(), 5)
        await self.wait_until(lambda: slots.attempts == 5)
        self.assertEqual(peak, 2)
        release.set()
        await self.settle()
        self.assertEqual(self.archive.await_count, 5)
        self.assertEqual(peak, 2)

    async def test_shutdown_cancels_debounce_and_future_ingress(self):
        await self.runtime.close()
        self.runtime = self.new_runtime(delay=60)
        self.application.bot_data["business_runtime"] = self.runtime
        state = self.runtime._state(("connection-a", 202))
        wake = ObservedEvent()
        state.wake = wake
        await self.emit(self.event())
        await asyncio.wait_for(wake.wait_entered.wait(), 5)
        await self.runtime.close()
        await self.emit(self.event(2))
        self.assertFalse(self.runtime.tasks)
        self.analyze.assert_not_called()
        self.assertFalse(self.replies())


if __name__ == "__main__":
    unittest.main()
