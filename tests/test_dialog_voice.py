"""Actual PTB Business callbacks, SQLite memory/retention, synthetic voice only."""
import asyncio
from contextlib import closing, redirect_stdout
import html
import io
import os
from pathlib import Path
import re
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_business_runtime as fixture
from test_business_runtime import main, storage, runtime_module, analysis
import test_voice_integration as voice_fixture
import dialog_memory
from dialog_memory import DialogStore, DialogKey, OwnerCommand
import media_archive
import text_archive
from voice_pipeline import VoicePolicy


class DialogVoiceTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = fixture.BusinessDispatchTests.cleanup_runtime
    event = fixture.BusinessDispatchTests.event
    deleted_event = fixture.BusinessDispatchTests.deleted_event
    replies = fixture.BusinessDispatchTests.replies
    notices = fixture.BusinessDispatchTests.notices
    emit = voice_fixture.VoiceDispatchTests.emit
    settle = voice_fixture.VoiceDispatchTests.settle
    until = voice_fixture.VoiceDispatchTests.until
    voice = voice_fixture.VoiceDispatchTests.voice
    attempts = voice_fixture.VoiceDispatchTests.attempts

    async def asyncSetUp(self):
        for name in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(name, side_effect=AssertionError('Offline voice integration'))
            guard.start(); self.addCleanup(guard.stop)
        # Existing fixtures import main under temporary fake config/AI modules.
        # Keep lazy facade/storage imports bound to the SAME temporary database.
        aliases = patch.dict(sys.modules, {'storage': storage, 'media_archive': media_archive,
                                          'text_archive': text_archive})
        aliases.start(); self.addCleanup(aliases.stop)
        binding = patch.object(dialog_memory, 'storage', storage)
        binding.start(); self.addCleanup(binding.stop)
        await voice_fixture.VoiceDispatchTests.asyncSetUp(self)
        self.media.chmod(0o700)
        self.bot.send_voice = AsyncMock()
        self.bot.send_document = AsyncMock()
        self.application.bot_data['dialog_store'] = self.memory

    def new_runtime(self):
        self.memory = DialogStore()
        self.tick = 0.0
        self.dialog_ai = AsyncMock(return_value=analysis(dialog_summary='Синтетическая краткая память.'))
        self.bot.send_message.return_value = SimpleNamespace(message_id=7000)
        self.transcribe = AsyncMock(return_value='Полная расшифровка рабочего вопроса.')
        self.close_transcribe = AsyncMock()
        self.retention = main.VoiceTextRetention()
        self.retention.register = Mock(wraps=self.retention.register)
        self.retention.discard = Mock(wraps=self.retention.discard)
        self.retention.prune = Mock(wraps=self.retention.prune)
        return runtime_module.BusinessRuntime(
            analyze=self.analyze, analyze_dialog=self.dialog_ai, memory=self.memory,
            voice_retention=self.retention, archive=self.archive,
            notify=main.notify_important_message, edited=main.process_edited_business_message,
            deleted=main.process_deleted_business_messages,
            clock=lambda: self.now, monotonic=lambda: self.tick,
            voice_policy=VoicePolicy(enabled=True), transcribe=self.transcribe,
            close_transcribe=self.close_transcribe)

    async def save_audio(self, message, context):
        if not message.voice:
            return None, None
        path = self.media / f'{message.chat.id}_{message.message_id}.ogg'
        path.write_bytes(self.raw_audio); path.chmod(0o600)
        return 'voice', str(path)

    def key(self):
        return DialogKey(101, 'connection-a', 202)

    async def test_two_voice_questions_keep_context_and_both_auto_passes_within_burst(self):
        import json
        import abuse_limits
        import short_memory
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.memory.remember(self.key(), 90, 'owner', 'Ранее согласованный кабинет 417')
        self.archive.side_effect = self.save_audio
        limits = abuse_limits.AbuseLimits(self.database, clock=lambda: 1794168000)
        questions = iter(('Напомни место консультации', 'Почему выбрали этот кабинет?'))

        async def transcribe(_data, _audio):
            q = next(questions)
            abuse_limits.admit_provider('transcription', 'gpt-4o-mini-transcribe-2025-12-15', q)
            return q

        async def answer(request):
            digest = json.loads(request.summary)
            self.assertEqual(digest['method'], 'local_extracts')
            self.assertIn('417', request.summary)
            for model in ('gpt-5.6-luna', 'gpt-5.6-sol'):
                abuse_limits.admit_provider('dialog', model, request.text)
            return analysis(suggested_reply='Речь шла о кабинете 417', dialog_summary='Место консультации')

        self.transcribe.side_effect = transcribe
        self.dialog_ai.side_effect = answer
        paid_digest = AsyncMock()
        with patch.object(abuse_limits, '_runtime', limits), patch.object(short_memory, '_request', paid_digest), \
                patch.dict(os.environ, SECRETARY_SHORT_MEMORY_SYNTHESIS='1'), self.unlink_mock():
            for mid in (91, 7001):
                await self.emit(self.voice(mid))
                await self.flush()
        paid_digest.assert_not_awaited()
        self.assertEqual(len(self.replies()), 2)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM abuse_events WHERE category='paid'").fetchone()[0], 6)

    async def test_first_voice_after_academic_cleanup_keeps_new_transcript(self):
        from academic_collection import AcademicCollectionStore
        from academic_integration import build_academic_context, prepare_academic_memory
        from test_academic_collection import SOURCE, DEST, RULE
        store = AcademicCollectionStore(Path(storage.DB_PATH).with_name('voice-academic.sqlite'),owner_id=101,
            owner_guard=lambda:True,private_guard=lambda _:True)
        key = self.key()
        self.memory.ensure_dialog(key,'Синтетический контакт')
        self.memory.remember(key,90,'assistant','Старое сообщение до смены прав')
        store.configure(SOURCE,title='Объявления',destination_id=DEST,enabled=True,rule=RULE,publishers=[900])
        store.grant(key,source_ids=[SOURCE],groups=['701-151'],courses=['3'],expected_revision=store.status()['revision'])
        self.runtime.academic_prepare = lambda k: prepare_academic_memory(store,self.memory,k)
        self.runtime.academic_retrieval = lambda s,t:build_academic_context(s,t,self.memory,lambda:True)
        self.archive.side_effect = self.save_audio
        with patch('academic_integration.configured_store', return_value=store):
            await self.emit(self.voice())
            await self.flush()
        self.assertEqual(self.transcribe.await_count,1)
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertIn('Полная расшифровка рабочего вопроса',self.dialog_ai.await_args.args[0].text)
        self.assertNotIn('Старое сообщение до смены прав',str(self.dialog_ai.await_args.args[0].history))
        self.assertEqual(len(self.replies()),1)

    async def flush(self):
        # First-connection admission precedes creation of any media job/state.
        # Wait for real verification as well before advancing the fake clock.
        await self.until(lambda: not getattr(self.runtime,'_ingress_queues',{})
                         and self.runtime.voice_jobs == 0
                         and all(not state.ingesting for state in self.runtime.conversations.values()))
        self.tick += 7
        for state in self.runtime.conversations.values():
            state.wake.set()
        await self.settle()

    def unlink_mock(self):
        # Real validated SQLite/file lifecycle; mock ONLY Linux's final unlink on
        # Windows. The module's dedicated tests verify native platform refusal.
        return patch.object(text_archive, '_unlink_verified',
                            side_effect=lambda path, *_: path.unlink())

    def timed_grok(self, style):
        self.memory.clock = lambda: self.now
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        snapshot = self.memory.snapshot(self.key())
        self.assertTrue(self.memory.mutate_dialog(self.key(), OwnerCommand(999, 101, 101, 9000),
            expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision,
            style=style))
        active = self.memory.snapshot(self.key())
        self.now = active.grok_expires_at - 1
        return active

    async def test_grok_expiry_during_voice_archive_starts_no_asr_or_ordinary_ai(self):
        snapshot = self.timed_grok('mock')
        entered, release = asyncio.Event(), asyncio.Event()
        async def archive(message, context):
            entered.set(); await release.wait()
            return await self.save_audio(message, context)
        self.archive.side_effect = archive
        await self.emit(self.voice())
        await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        release.set(); await self.flush()
        self.assertIsNotNone(storage.get_message(202, 1))
        self.assertTrue(Path(storage.get_message(202, 1)['media_path']).is_file())
        self.transcribe.assert_not_awaited(); self.dialog_ai.assert_not_awaited()
        self.assertFalse(self.replies())

    async def test_grok_expiry_during_paid_asr_discards_result_without_ordinary_ai(self):
        snapshot = self.timed_grok('aggressive')
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set(); await release.wait()
            return 'Синтетическая поздняя расшифровка.'
        self.transcribe.side_effect = transcribe
        await self.emit(self.voice())
        await asyncio.wait_for(entered.wait(), 5)
        self.now = snapshot.grok_expires_at
        release.set(); await self.flush()
        self.transcribe.assert_awaited_once(); self.dialog_ai.assert_not_awaited()
        self.assertIsNone(storage.get_voice_transcript('connection-a', 202, 1))
        # A settled stale ASR result is now a failed processing attempt. The
        # text-only policy removes its exact raw file on supported hosts.
        row = storage.get_message(202, 1)
        if all(operation in os.supports_dir_fd for operation in (os.open, os.stat, os.unlink)):
            self.assertIsNone(row['media_path'])
        else:
            self.assertTrue(Path(row['media_path']).is_file())
        self.assertFalse(self.replies())

    async def test_owner_takeover_during_archive_stops_archive_only_asr_path(self):
        # Live text-only archive mode must not continue paying for ASR merely
        # because the already accepted message no longer needs an auto-reply.
        self.runtime.archive_speech=True
        entered,release,cancelled=asyncio.Event(),asyncio.Event(),asyncio.Event()
        async def archive(message,context):
            try:
                entered.set();await release.wait()
                return await self.save_audio(message,context)
            except asyncio.CancelledError:
                cancelled.set();raise
        self.archive.side_effect=archive
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(),5)
            await self.emit(self.event(2,'Отвечаю сам',owner=True))
        finally:
            release.set()
        await self.flush()
        self.transcribe.assert_not_awaited();self.dialog_ai.assert_not_awaited()
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(storage.get_message(202,1)['media_path'])
        self.assertEqual(list(self.media.iterdir()),[])
        self.assertEqual(self.attempts(),[])
        self.assertEqual(self.replies(),[]);self.assertEqual(self.notices(),[])
        self.assertFalse(any(entry.role=='human' for entry in self.memory.export_snapshot(self.key()).retained))

    async def test_owner_takeover_during_paid_archive_asr_discards_late_transcript(self):
        self.runtime.archive_speech=True
        entered,release=asyncio.Event(),asyncio.Event()
        async def transcribe(*args):
            entered.set();await release.wait()
            return 'STALE_TRANSCRIPT_AFTER_OWNER_TAKEOVER'
        self.transcribe.side_effect=transcribe
        try:
            await self.emit(self.voice())
            await asyncio.wait_for(entered.wait(),5)
            await self.emit(self.event(2,'Отвечаю сам',owner=True))
        finally:
            release.set()
        await self.flush()
        self.transcribe.assert_awaited_once();self.dialog_ai.assert_not_awaited()
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
        self.assertEqual(self.attempts(),[(1,1,'reserved')])
        self.assertEqual(self.replies(),[]);self.assertEqual(self.notices(),[])
        self.assertFalse(any('STALE_TRANSCRIPT' in entry.text
            for entry in self.memory.export_snapshot(self.key()).retained))

    async def test_caption_and_full_transcript_remembered_once_then_duplicate_does_not_repeat(self):
        with self.unlink_mock() as unlink:
            await self.emit(self.voice(caption='Подпись голосового'))
            await self.flush()
            update = self.voice(caption='Подпись голосового')
            await self.emit(update); await self.flush()
        full = 'Подпись голосового\n\nПолная расшифровка рабочего вопроса.'
        entries = [e for e in self.memory.export_snapshot(self.key()).recent if e.role == 'human']
        self.assertEqual([(e.message_id, e.text, e.voice) for e in entries], [(1, full, True)])
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text, full)
        self.transcribe.assert_awaited_once(); unlink.assert_called_once()
        self.retention.register.assert_called_once_with('connection-a', 202, 1)
        self.retention.discard.assert_called_once_with('connection-a', 202, 1)
        self.assertEqual(storage.get_message(202, 1)['current_text'], 'Подпись голосового')
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        self.assertEqual(storage.get_voice_transcript('connection-a',202,1), self.transcribe.return_value)
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])
        self.assertEqual(len(self.replies()), 1)

    async def test_facade_cleanup_exception_does_not_lose_saved_text_or_reply(self):
        with patch.object(text_archive, 'discard_transcribed_voice', side_effect=OSError('PRIVATE-CLEANUP')):
            with redirect_stdout(io.StringIO()) as output:
                await self.emit(self.voice())
                await self.flush()
        self.retention.discard.assert_called_once_with('connection-a',202,1)
        self.assertNotIn('PRIVATE-CLEANUP', output.getvalue())
        self.assertEqual(storage.get_voice_transcript('connection-a',202,1), self.transcribe.return_value)
        self.assertTrue(Path(storage.get_message(202,1)['media_path']).exists())
        self.assertEqual(self.dialog_ai.await_count, 1); self.assertEqual(len(self.replies()), 1)
        self.assertEqual(self.attempts(), [(1, 1, 'transcribed')])

    async def test_actual_retention_platform_refusal_keeps_text_and_reply(self):
        await self.emit(self.voice()); await self.flush()
        supported = all(operation in os.supports_dir_fd for operation in (os.open, os.stat, os.unlink))
        row = storage.get_message(202,1)
        if supported:
            self.assertIsNone(row['media_path'])
        else:
            self.assertTrue(Path(row['media_path']).exists())
        self.assertEqual(storage.get_voice_transcript('connection-a',202,1), self.transcribe.return_value)
        self.assertEqual(len(self.replies()), 1)
        self.retention.discard.assert_called_once()

    async def test_clear_while_asr_waits_cannot_repopulate_memory_or_reply_old_voice(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def transcribe(*args):
            entered.set()
            await release.wait()
            return 'Старое голосовое до очистки.'
        self.transcribe.side_effect = transcribe
        try:
            await self.emit(self.voice(caption='Старая подпись'))
            await asyncio.wait_for(entered.wait(), 10)
            snapshot = self.memory.snapshot(self.key())
            self.assertTrue(self.memory.mutate_dialog(self.key(), OwnerCommand(999,101,101,9001),
                expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision,
                clear_memory=True))
            self.runtime.dialog_changed(101,'connection-a',202)
            self.assertEqual(self.runtime.voice_jobs, 1)
        finally:
            release.set()
        await self.flush()
        snapshot = self.memory.snapshot(self.key())
        self.assertEqual((snapshot.summary,snapshot.initial,snapshot.recent), ('',(),()))
        self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
        self.retention.discard.assert_not_called()
        self.dialog_ai.assert_not_awaited(); self.assertEqual(self.replies(), [])
        self.assertEqual(self.attempts(), [(1,1,'reserved')])
        await self.emit(self.event(2,'Новый самостоятельный вопрос?')); await self.flush()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Новый самостоятельный вопрос?')
        self.assertNotIn('Старое', self.dialog_ai.await_args.args[0].payload())

    async def test_deleted_voice_after_raw_removed_sends_full_transcript_only_to_owner(self):
        transcript = ''.join(f'Голосовой фрагмент {n}: текст & <данные>.\n' for n in range(160))
        self.transcribe.return_value = transcript
        with self.unlink_mock():
            await self.emit(self.voice(caption='Исходная подпись'))
            await self.flush()
        self.assertIsNone(storage.get_message(202,1)['media_path'])
        self.assertFalse((self.media/'202_1.ogg').exists())
        self.bot.send_message.reset_mock()
        self.bot.send_voice.reset_mock()
        with redirect_stdout(io.StringIO()) as output:
            await self.emit(self.deleted_event(1)); await self.settle()
        self.assertNotIn('Archive notification delivery incomplete', output.getvalue())
        notices = self.notices()
        self.assertGreaterEqual(len(notices), 2)
        self.assertTrue(all(item['chat_id']==101 for item in notices))
        self.assertEqual(self.replies(), [])
        pieces = []
        for item in notices:
            self.assertNotIn('Вложение пока недоступно', item['text'])
            found = re.search(r'<b>Расшифровка голосового:</b>\n(.*?)\n\n— AI помощник Виктора$',
                              item['text'], flags=re.S)
            if found:
                pieces.append(html.unescape(found.group(1)))
        self.assertEqual(''.join(pieces), transcript.strip())
        self.bot.send_voice.assert_not_awaited()
        self.assertEqual(storage.get_message(202,1)['deleted'], 1)
        self.assertEqual(storage.get_voice_transcript('connection-a',202,1), transcript.strip())
        self.transcribe.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
