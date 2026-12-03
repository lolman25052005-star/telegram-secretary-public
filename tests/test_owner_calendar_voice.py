"""Synthetic ordinary owner voice, durable usage, and cancellation boundaries."""
import asyncio
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from audio_validation import ogg_crc
from owner_calendar_voice import (
    OwnerCalendarVoiceLedger, OwnerCalendarVoicePolicy, OwnerCalendarVoiceRuntime,
    OwnerVoiceSource, register_owner_calendar_voice, voice_identity,
)


OWNER, BOT = 101, 202
NOW = datetime(2026, 9, 14, 8, tzinfo=timezone.utc)


def audio_bytes(packets=10):
    def page(packet, sequence, flags=0, granule=0):
        laces = bytes([255] * (len(packet) // 255) + [len(packet) % 255])
        header = b"OggS\0" + bytes([flags]) + struct.pack("<QIII", granule, 5, sequence, 0) + bytes([len(laces)])
        value = bytearray(header + laces + packet)
        value[22:26] = struct.pack("<I", ogg_crc(value))
        return bytes(value)
    head = b"OpusHead" + bytes([1, 1]) + struct.pack("<HIhB", 0, 48000, 0, 0)
    result = page(head, 0, 2) + page(b"OpusTags" + struct.pack("<II", 0, 0), 1)
    for index in range(packets):
        result += page(b"\xf8\xff\xfe", index + 2, 4 if index == packets - 1 else 0, (index + 1) * 960)
    return result


@dataclass(frozen=True)
class State:
    identity: tuple = (OWNER, BOT, OWNER)
    mode: str = "google_input"
    min_message_id: int = 0
    generation: int = 1
    active: bool = True


class OwnerCalendarVoiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "voice.sqlite"
        self.now = NOW.timestamp()
        self.ledger = OwnerCalendarVoiceLedger(lambda: sqlite3.connect(self.path), clock=lambda: self.now)
        self.ledger.initialize()
        self.owner = OWNER
        self.generation = 1
        self.state = State()
        self.raw = audio_bytes()
        self.file = SimpleNamespace(file_path="https://api.telegram.org/file/botSYNTHETIC/voice/file.oga",
                                    file_size=len(self.raw), file_unique_id="synthetic-unique")
        self.file.download_to_memory = AsyncMock(side_effect=self.download)
        self.bot = SimpleNamespace(id=BOT, base_file_url="https://api.telegram.org/file/botSYNTHETIC",
                                   get_file=AsyncMock(return_value=self.file), send_message=AsyncMock())
        self.context = SimpleNamespace(bot=self.bot, application=SimpleNamespace(bot_data={}))
        self.transcribe = AsyncMock(return_value="Название: Синтетическая встреча; завтра в 15:00 на час")
        self.processed = []
        self.runtime = self.make_runtime()
        self.addAsyncCleanup(self.runtime.shutdown)

    def make_runtime(self, **changes):
        values = dict(ledger=self.ledger, configured_owner=lambda: self.owner, transcribe=self.transcribe,
                      admit=self.admit, current=self.current, process_text=self.process,
                      policy=OwnerCalendarVoicePolicy(enabled=True), clock=lambda: self.now)
        values.update(changes)
        return OwnerCalendarVoiceRuntime(**values)

    async def download(self, *, out, **kwargs):
        out.write(self.raw)

    def update(self, message_id=1, unique="synthetic-unique"):
        user = SimpleNamespace(id=OWNER, is_bot=False)
        chat = SimpleNamespace(id=OWNER, type="private")
        voice = SimpleNamespace(file_id="synthetic-file", file_unique_id=unique, file_size=len(self.raw),
                                duration=1, mime_type="audio/ogg")
        message = SimpleNamespace(message_id=message_id, voice=voice, text=None, date=NOW,
                                  from_user=user, chat=chat, business_connection_id=None,
                                  sender_business_bot=None)
        return SimpleNamespace(message=message, effective_message=message, effective_user=user,
                               effective_chat=chat)

    def admit(self, update, context):
        if (self.state.mode != "google_input" or not self.state.active
                or self.state.identity != (self.owner, self.bot.id, self.owner)
                or update.message.message_id <= self.state.min_message_id):
            return None
        self.state = replace(self.state, min_message_id=update.message.message_id)
        return self.state

    def current(self, update, context, state):
        return self.state is state and state.active and state.mode == "google_input" and state.generation == self.generation

    async def process(self, update, context, state, text):
        if not self.current(update, context, state):
            return False
        self.processed.append((update, state, text))
        self.state = replace(self.state, mode="google_proposal")
        return True

    async def finish(self):
        task = self.runtime.task
        if task is not None:
            await task

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM owner_calendar_voice_attempts ORDER BY message_id")]

    async def test_original_owner_voice_is_processed_without_synthetic_update_or_text(self):
        update = self.update()
        self.assertTrue(await self.runtime.handle(update, self.context))
        await self.finish()
        self.assertEqual(len(self.processed), 1)
        self.assertIs(self.processed[0][0], update)
        self.assertIsNone(update.message.text)
        self.assertIsNone(update.message.business_connection_id)
        self.assertEqual(self.processed[0][0].message.date, NOW)
        self.assertEqual(self.processed[0][0].message.message_id, 1)
        self.assertEqual(self.rows()[0]["status"], "applied")
        self.assertEqual(self.rows()[0]["charged_seconds"], 1)
        self.assertEqual(self.transcribe.await_count, 1)
        self.assertFalse(any("transcript" in key or "audio" in key for key in self.rows()[0]))

    async def test_identity_rejects_business_edited_forwarded_channel_and_impersonation(self):
        modifiers = (
            lambda u: setattr(u.message, "business_connection_id", "business-id"),
            lambda u: setattr(u.message, "sender_business_bot", SimpleNamespace(id=BOT)),
            lambda u: setattr(u.message, "forward_origin", object()),
            lambda u: setattr(u.message, "is_automatic_forward", True),
            lambda u: setattr(u.message, "via_bot", object()),
            lambda u: setattr(u.message, "sender_chat", object()),
            lambda u: setattr(u, "edited_message", u.message),
            lambda u: setattr(u.message, "edit_date", NOW),
            lambda u: setattr(u, "channel_post", u.message),
            lambda u: setattr(u.effective_chat, "type", "group"),
            lambda u: setattr(u.effective_user, "id", 999),
            lambda u: setattr(u.effective_user, "is_bot", True),
            lambda u: setattr(u.message, "text", "fabricated transcription"),
            lambda u: setattr(u, "effective_message", object()),
        )
        for modify in modifiers:
            update = self.update()
            modify(update)
            self.assertIsNone(voice_identity(update, owner_id=OWNER, bot_id=BOT))
            self.assertFalse(await self.runtime.handle(update, self.context))
        self.bot.get_file.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.rows(), [])

    async def test_disabled_or_wrong_menu_or_expired_state_has_no_download(self):
        disabled = self.make_runtime(policy=OwnerCalendarVoicePolicy())
        self.assertFalse(await disabled.handle(self.update(), self.context))
        for state in (State(mode="home"), State(mode="google_proposal"), State(active=False),
                      State(identity=(999, BOT, 999)), State(min_message_id=5)):
            self.state = state
            self.assertFalse(await self.runtime.handle(self.update(), self.context))
        self.bot.get_file.assert_not_awaited()
        self.assertEqual(self.rows(), [])

    async def test_missing_naive_old_future_and_oversized_metadata_fail_before_download(self):
        for index, mutate in enumerate((
            lambda u: setattr(u.message, "date", None),
            lambda u: setattr(u.message, "date", NOW.replace(tzinfo=None)),
            lambda u: setattr(u.message, "date", NOW - timedelta(minutes=6)),
            lambda u: setattr(u.message, "date", NOW + timedelta(minutes=1)),
            lambda u: setattr(u.message.voice, "duration", 61),
            lambda u: setattr(u.message.voice, "file_size", 8 * 1024 * 1024 + 1),
            lambda u: setattr(u.message.voice, "mime_type", "audio/mpeg"),
        ), 1):
            update = self.update(index)
            mutate(update)
            self.assertTrue(await self.runtime.handle(update, self.context))
        self.bot.get_file.assert_not_awaited()
        self.assertEqual(self.rows(), [])

    async def test_claim_exists_before_download_and_paid_reservation_before_asr(self):
        async def download(*, out, **kwargs):
            self.assertEqual(self.rows()[0]["status"], "claimed")
            self.assertIsNone(self.rows()[0]["charged_seconds"])
            out.write(self.raw)
        async def transcribe(data, info):
            self.assertEqual(self.rows()[0]["status"], "asr_started")
            self.assertEqual(self.rows()[0]["charged_seconds"], 1)
            return "Название: Синтетическая встреча; завтра в 15:00 на час"
        self.file.download_to_memory.side_effect = download
        self.transcribe.side_effect = transcribe
        await self.runtime.handle(self.update(), self.context)
        await self.finish()

    async def test_duplicate_message_and_same_audio_after_restart_never_retry_asr(self):
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.state = State()
        restarted = self.make_runtime()
        self.addAsyncCleanup(restarted.shutdown)
        self.assertTrue(await restarted.handle(self.update(), self.context))
        self.state = State()
        self.assertTrue(await restarted.handle(self.update(2), self.context))
        self.assertIsNone(restarted.task)
        self.assertEqual(self.transcribe.await_count, 1)
        self.assertEqual(len(self.rows()), 1)

    async def test_new_voice_while_busy_invalidates_old_result_and_is_not_queued(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def transcribe(data, info):
            started.set()
            await release.wait()
            return "Название: Старое предложение; завтра в 15:00 на час"
        self.transcribe.side_effect = transcribe
        await self.runtime.handle(self.update(), self.context)
        await started.wait()
        await self.runtime.handle(self.update(2, "second-voice"), self.context)
        self.assertEqual(self.state.min_message_id, 2)
        self.assertEqual(len(self.rows()), 1)
        release.set()
        await self.finish()
        self.assertEqual(self.processed, [])
        self.assertEqual(self.transcribe.await_count, 1)
        self.assertEqual(self.rows()[0]["status"], "stale")
        self.assertIn("Предыдущее голосовое", self.bot.send_message.await_args.kwargs["text"])

    async def test_back_text_correction_owner_and_account_changes_discard_late_asr(self):
        for change in ("back", "text", "owner", "account", "expiry"):
            with self.subTest(change=change):
                self.state, self.owner, self.generation = State(), OWNER, 1
                started, release = asyncio.Event(), asyncio.Event()
                async def transcribe(data, info):
                    started.set()
                    await release.wait()
                    return "Название: Устаревшая встреча; завтра в 15:00 на час"
                self.transcribe.side_effect = transcribe
                number = len(self.rows()) + 1
                self.file.file_unique_id = f"unique-{number}"
                await self.runtime.handle(self.update(number, f"unique-{number}"), self.context)
                await started.wait()
                if change == "back":
                    self.state = replace(self.state, mode="home")
                elif change == "text":
                    self.state = replace(self.state, min_message_id=number + 1)
                elif change == "owner":
                    self.owner = 999
                elif change == "account":
                    self.generation += 1
                else:
                    self.state = replace(self.state, active=False)
                release.set()
                await self.finish()
                self.assertEqual(self.rows()[-1]["status"], "stale")
        self.assertEqual(self.processed, [])

    async def test_owner_change_after_get_file_prevents_download_and_paid_call(self):
        async def get_file(file_id):
            self.owner = 999
            return self.file
        self.bot.get_file.side_effect = get_file
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.file.download_to_memory.assert_not_awaited()
        self.transcribe.assert_not_awaited()

    async def test_account_change_after_download_prevents_normalization_and_asr(self):
        async def download(*, out, **kwargs):
            out.write(self.raw)
            self.generation += 1
        self.file.download_to_memory.side_effect = download
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.transcribe.assert_not_awaited()

    async def test_normalization_guard_prevents_paid_call_after_back(self):
        def normalize(data, **kwargs):
            self.state = replace(self.state, mode="home")
            return data, SimpleNamespace(encoded_seconds=1)
        with patch("owner_calendar_voice.normalize_telegram_ogg_opus", side_effect=normalize):
            await self.runtime.handle(self.update(), self.context)
            await self.finish()
        self.transcribe.assert_not_awaited()
        self.assertIsNone(self.rows()[0]["charged_seconds"])

    async def test_invalid_audio_size_mismatch_and_local_file_paths_are_refused(self):
        for kind in ("malformed", "mismatch", "local", "foreign"):
            self.state = State()
            number = len(self.rows()) + 1
            self.file.file_unique_id = f"unique-{number}"
            self.file.file_path = "https://api.telegram.org/file/botSYNTHETIC/voice/file.oga"
            self.file.file_size = len(self.raw)
            self.file.download_to_memory.side_effect = self.download
            if kind == "malformed":
                async def bad(*, out, **kwargs):
                    out.write(b"x" * len(self.raw))
                self.file.download_to_memory.side_effect = bad
            elif kind == "mismatch":
                self.file.file_size = len(self.raw) + 1
            elif kind == "local":
                self.file.file_path = "C:/private/voice.ogg"
            else:
                self.file.file_path = "https://evil.example.test/voice.ogg"
            await self.runtime.handle(self.update(number, f"unique-{number}"), self.context)
            await self.finish()
        self.transcribe.assert_not_awaited()
        self.assertTrue(all(row["charged_seconds"] is None for row in self.rows()))

    async def test_capped_memory_sink_refuses_oversize_download(self):
        self.runtime.policy = OwnerCalendarVoicePolicy(enabled=True, max_bytes=1024)
        async def oversized(*, out, **kwargs):
            out.write(b"x" * 1025)
        self.file.download_to_memory.side_effect = oversized
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.rows()[0]["status"], "download_failed")

    async def test_asr_failure_and_timeout_remain_charged_and_are_never_retried(self):
        for kind in ("failed", "timeout"):
            self.state = State()
            number = len(self.rows()) + 1
            self.file.file_unique_id = f"unique-{number}"
            if kind == "failed":
                self.transcribe.side_effect = RuntimeError("PRIVATE_PROVIDER_DETAILS")
            else:
                self.runtime.policy = replace(self.runtime.policy, transcribe_timeout=0.01)
                async def timeout(data, info):
                    await asyncio.sleep(1)
                self.transcribe.side_effect = timeout
            await self.runtime.handle(self.update(number, f"unique-{number}"), self.context)
            await self.finish()
            self.assertEqual(self.rows()[-1]["status"], "asr_" + kind)
            self.assertEqual(self.rows()[-1]["charged_seconds"], 1)
        self.assertEqual(self.transcribe.await_count, 2)
        self.assertEqual(self.processed, [])
        self.assertNotIn("PRIVATE", str(self.bot.send_message.await_args_list))

    async def test_asr_action_words_or_commands_never_reach_calendar_processing(self):
        for number, text in enumerate(("Подтвердить запись", "Да, подтверждаю!", "Назад", "/start"), 1):
            self.state = State()
            self.file.file_unique_id = f"unique-{number}"
            self.transcribe.return_value = text
            await self.runtime.handle(self.update(number, f"unique-{number}"), self.context)
            await self.finish()
        self.assertEqual(self.processed, [])
        self.assertTrue(all(row["status"] == "transcript_rejected" for row in self.rows()))

    async def test_oversized_or_empty_transcript_is_never_forwarded(self):
        for number, text in enumerate(("", "x" * 4097, "x\x00", None), 1):
            self.state = State()
            self.file.file_unique_id = f"unique-{number}"
            self.transcribe.return_value = text
            await self.runtime.handle(self.update(number, f"unique-{number}"), self.context)
            await self.finish()
        self.assertEqual(self.processed, [])

    async def test_shutdown_cancels_attempt_without_refund_or_replay(self):
        started = asyncio.Event()
        async def transcribe(data, info):
            started.set()
            await asyncio.Event().wait()
        self.transcribe.side_effect = transcribe
        await self.runtime.handle(self.update(), self.context)
        await started.wait()
        await self.runtime.shutdown()
        self.assertEqual(self.rows()[0]["status"], "cancelled")
        self.assertEqual(self.rows()[0]["charged_seconds"], 1)
        self.assertEqual(self.processed, [])
        self.assertFalse(await self.runtime.handle(self.update(2), self.context))

    async def test_daily_encoded_duration_budget_and_failed_attempts_are_conservative(self):
        source = OwnerVoiceSource(OWNER, BOT, OWNER, 99, "synthetic-file", "spent", 1000, 60, NOW)
        self.assertEqual(self.ledger.claim(source, daily_attempts=12), "claimed")
        self.assertTrue(self.ledger.reserve_asr(source, 60, daily_seconds=60))
        self.ledger.finish(source, "asr_failed")
        self.runtime.policy = replace(self.runtime.policy, daily_seconds=60)
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.transcribe.assert_not_awaited()
        row = next(row for row in self.rows() if row["message_id"] == 1)
        self.assertEqual(row["status"], "usage_denied")

    async def test_daily_attempt_budget_is_separate_and_does_not_use_message_date(self):
        self.runtime.policy = replace(self.runtime.policy, daily_attempts=1)
        self.transcribe.side_effect = RuntimeError("synthetic failure")
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.state = State()
        await self.runtime.handle(self.update(2, "new-file"), self.context)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.transcribe.await_count, 1)
        self.assertEqual(self.rows()[0]["charged_day"], NOW.date().isoformat())

    async def test_storage_failure_before_claim_or_paid_reservation_prevents_asr(self):
        with patch.object(self.ledger, "claim", side_effect=sqlite3.OperationalError("PRIVATE_DATABASE_DETAIL")):
            await self.runtime.handle(self.update(), self.context)
        self.bot.get_file.assert_not_awaited()
        self.state = State()
        with patch.object(self.ledger, "reserve_asr", side_effect=sqlite3.OperationalError("PRIVATE_DATABASE_DETAIL")):
            await self.runtime.handle(self.update(), self.context)
            await self.finish()
        self.transcribe.assert_not_awaited()
        self.assertNotIn("PRIVATE", str(self.bot.send_message.await_args_list))

    async def test_runtime_defense_rejects_wrong_mode_even_if_admission_hook_is_wrong(self):
        self.runtime.admit = lambda update, context: State(mode="google_proposal")
        self.runtime.current = lambda update, context, state: True
        self.assertFalse(await self.runtime.handle(self.update(), self.context))
        self.bot.get_file.assert_not_awaited()

    async def test_processing_hook_false_preserves_stale_result_status(self):
        self.runtime.process_text = AsyncMock(return_value=False)
        await self.runtime.handle(self.update(), self.context)
        await self.finish()
        self.assertEqual(self.rows()[0]["status"], "stale")

    async def test_registration_only_accepts_original_message_voice_in_group_minus_one(self):
        captured = []
        app = SimpleNamespace(bot_data={}, add_handler=lambda handler, group: captured.append((handler, group)))
        register_owner_calendar_voice(app, self.runtime)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][1], -1)
        from telegram import Chat, Message, Update, User, Voice
        user = User(OWNER, "Synthetic", is_bot=False)
        chat = Chat(OWNER, "private")
        voice = Voice("synthetic-file", "unique", 1, file_size=100)
        message = Message(1, NOW, chat, from_user=user, voice=voice)
        self.assertTrue(captured[0][0].check_update(Update(1, message=message)))
        self.assertFalse(captured[0][0].check_update(Update(2, edited_message=message)))
        self.assertFalse(captured[0][0].check_update(Update(3, business_message=message)))
        with self.assertRaisesRegex(ValueError, "already_registered"):
            register_owner_calendar_voice(app, self.runtime)


if __name__ == "__main__":
    unittest.main()
