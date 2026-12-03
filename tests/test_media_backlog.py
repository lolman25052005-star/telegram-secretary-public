"""Actual PTB/archive admission with controlled SDK callbacks and temporary SQLite."""
import asyncio
from collections import defaultdict
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

from telegram import Chat, Document, File, Message, Update, User, Voice
import test_voice_integration as voice_tests
from test_business_runtime import main, runtime_module, storage
import media_archive
from change_notifications import (NotificationIdentity, NotificationRejected, SIGNATURE,
                                  change_parts, deliver_change_notification)


LIMIT = 34
MISSING = 'Вложение пока недоступно в архиве'


class MediaBacklogTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = voice_tests.VoiceDispatchTests.cleanup_runtime
    new_runtime = voice_tests.VoiceDispatchTests.new_runtime
    save_audio = voice_tests.VoiceDispatchTests.save_audio
    emit = voice_tests.VoiceDispatchTests.emit
    settle = voice_tests.VoiceDispatchTests.settle
    until = voice_tests.VoiceDispatchTests.until
    event = voice_tests.VoiceDispatchTests.event
    deleted_event = voice_tests.VoiceDispatchTests.deleted_event
    replies = voice_tests.VoiceDispatchTests.replies
    notices = voice_tests.VoiceDispatchTests.notices
    attempts = voice_tests.VoiceDispatchTests.attempts

    async def asyncSetUp(self):
        await voice_tests.VoiceDispatchTests.asyncSetUp(self)
        self.archive.side_effect = media_archive.archive_media
        # Exercise queue/backlog behavior independently of the runner's disk.
        # Container CI intentionally uses a 32 MiB tmpfs; actual reserve refusal
        # is covered separately rather than disabling the production guard.
        disk = patch.object(media_archive.shutil, 'disk_usage',
                            return_value=SimpleNamespace(free=64 * 1024**3))
        disk.start()
        self.addCleanup(disk.stop)
        self.gates = defaultdict(asyncio.Event)
        self.unblocked = False
        self.active = set()
        self.peak = 0
        self.retrieved = []
        self.outcomes = {}
        self.bot.get_file = AsyncMock(side_effect=self.get_file)
        self.bot.send_voice = AsyncMock()
        self.bot.send_document = AsyncMock()
        self.pause = AsyncMock()
        async def deliver(**kwargs):
            return await deliver_change_notification(**kwargs, sleep=self.pause)
        patched = patch.object(main, 'deliver_change_notification', side_effect=deliver)
        patched.start()
        self.addCleanup(patched.stop)

    def attachment(self, number, *, kind='document', caption=None, edit=False, chat_id=202):
        file_id, unique_id = f'synthetic-file-{number}', f'synthetic-unique-{number}'
        if kind == 'voice':
            entity = Voice(file_id, unique_id, 1, mime_type='audio/ogg', file_size=len(self.raw_audio))
        else:
            entity = Document(file_id, unique_id, file_name='synthetic.bin', file_size=len(self.raw_audio))
        message = Message(number, datetime.now(timezone.utc), Chat(chat_id, 'private'),
                          from_user=User(chat_id, 'Synthetic contact <&>', is_bot=False),
                          caption=caption, business_connection_id='connection-a',
                          edit_date=datetime.now(timezone.utc) if edit else None,
                          **{kind: entity})
        return Update(number, **{'edited_business_message' if edit else 'business_message': message})

    async def get_file(self, file_id, **kwargs):
        number = int(file_id.removeprefix('synthetic-file-'))
        async def retrieve(*args, **kwargs):
            self.retrieved.append(number)
            self.active.add(number)
            self.peak = max(self.peak, len(self.active))
            try:
                if self.unblocked:
                    self.gates[number].set()
                await self.gates[number].wait()
                result = self.outcomes.get(number, self.raw_audio)
                if isinstance(result, BaseException):
                    raise result
                return result
            finally:
                self.active.remove(number)
        remote = File(file_id, f'synthetic-unique-{number}', file_size=len(self.raw_audio),
                      file_path=f'https://example.invalid/synthetic-{number}.bin')
        remote.set_bot(SimpleNamespace(request=SimpleNamespace(retrieve=AsyncMock(side_effect=retrieve))))
        return remote

    def release_all(self):
        self.unblocked = True
        for gate in self.gates.values():
            gate.set()

    async def intake_done(self, number):
        await self.until(lambda: storage.get_message(202, number) is not None
                         and sum(state.ingesting for state in self.runtime.conversations.values()) == 0)

    async def fill(self):
        for number in range(1, LIMIT + 1):
            await self.emit(self.attachment(number))
        await self.intake_done(LIMIT)
        await self.until(lambda: len(self.active) == 2)

    def visible_notices(self):
        result = []
        for notice in self.notices():
            root = ElementTree.fromstring('<root>' + notice['text'] + '</root>')
            plain = ''.join(root.itertext())
            self.assertLessEqual(len(plain.encode('utf-16-le')) // 2, 4096)
            result.append(plain)
        return result

    async def test_actual_dispatch_cap_retains_metadata_and_never_displaces_accepted_jobs(self):
        await self.fill()
        accepted = dict(self.runtime.media_tasks)
        self.assertEqual(len(accepted), LIMIT)
        self.assertEqual(len(self.active), 2)
        refused = self.attachment(35, kind='voice', caption='Keep original synthetic caption')
        await self.emit(refused)
        await self.emit(self.attachment(36, caption='ок'))
        await self.intake_done(36)
        self.assertEqual(self.runtime.media_tasks, accepted)
        self.assertEqual(self.bot.get_file.await_count, 2)
        row = storage.get_message(202, 35)
        self.assertEqual((row['original_text'], row['current_text']),
                         ('Keep original synthetic caption', 'Keep original synthetic caption'))
        self.assertEqual((row['media_type'], row['media_path'], row['business_connection_id'],
                          row['sender_id'], row['message_id']), ('voice', None, 'connection-a', 202, 35))
        self.assertTrue(row['received_at'])
        self.assertEqual(storage.get_message(202, 36)['media_type'], 'document')
        self.assertEqual(self.attempts(), [])
        self.transcribe.assert_not_awaited()
        self.analyze.assert_not_called()
        self.release_all()
        await self.settle()
        self.assertEqual(set(self.retrieved), set(range(1, LIMIT + 1)))
        self.assertEqual(self.peak, 2)
        for number in range(1, LIMIT + 1):
            self.assertEqual(Path(storage.get_message(202, number)['media_path']).read_bytes(), self.raw_audio)
        self.assertEqual(len(list(self.media.iterdir())), LIMIT)
        self.assertIsNone(storage.get_message(202, 35)['media_path'])
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_actual_archive_backlog_does_not_exceed_default_cap(self):
        for number in range(1, LIMIT + 2):
            await self.emit(self.attachment(number))
        await self.intake_done(LIMIT + 1)
        self.assertLessEqual(len(self.runtime.media_tasks), LIMIT)
        self.assertEqual(storage.get_message(202, LIMIT + 1)['media_type'], 'document')
        self.assertIsNone(storage.get_message(202, LIMIT + 1)['media_path'])
        await self.runtime.close()

    async def test_success_frees_one_admission_and_new_event_can_download(self):
        await self.fill()
        await self.emit(self.attachment(35))
        await self.intake_done(35)
        self.gates[1].set()
        await self.until(lambda: storage.get_message(202, 1)['media_path'] is not None
                         and self.runtime.archive_jobs == LIMIT - 1)
        await self.emit(self.attachment(36))
        await self.intake_done(36)
        self.assertEqual(self.runtime.archive_jobs, LIMIT)
        self.release_all()
        await self.settle()
        self.assertNotIn(35, self.retrieved)
        self.assertIn(36, self.retrieved)
        self.assertEqual(self.peak, 2)
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_failure_releases_admission_without_retry_or_raw_error(self):
        self.outcomes[1] = RuntimeError('SYNTHETIC-PRIVATE-ERROR https://example.invalid/private')
        output = io.StringIO()
        with redirect_stdout(output):
            await self.fill()
            self.gates[1].set()
            await self.until(lambda: self.runtime.archive_jobs == LIMIT - 1)
            await self.emit(self.attachment(35))
            await self.intake_done(35)
            self.release_all()
            await self.settle()
        self.assertEqual(self.retrieved.count(1), 1)
        self.assertIn(35, self.retrieved)
        self.assertEqual((storage.get_message(202, 1)['media_type'],
                          storage.get_message(202, 1)['media_path']), ('document', None))
        self.assertNotIn('SYNTHETIC-PRIVATE', output.getvalue())
        self.assertNotIn('https://', output.getvalue())
        self.assertFalse(list(self.media.glob('*.part')))
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_cancel_waiting_archive_releases_place_and_never_downloads_it(self):
        await self.fill()
        task = self.runtime.media_tasks[('connection-a', 202, LIMIT)]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.until(lambda: self.runtime.archive_jobs == LIMIT - 1)
        await self.emit(self.attachment(35))
        await self.intake_done(35)
        self.release_all()
        await self.settle()
        self.assertNotIn(LIMIT, self.retrieved)
        self.assertIn(35, self.retrieved)
        self.assertIsNone(storage.get_message(202, LIMIT)['media_path'])
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_cancel_before_first_step_releases_reserved_place(self):
        event = self.attachment(1).business_message
        key = ('connection-a', 202, 1)
        task = self.runtime._start_archive(event, SimpleNamespace(bot=self.bot), key)
        self.assertEqual(self.runtime.archive_jobs, 1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await self.until(lambda: self.runtime.archive_jobs == 0)
        self.assertFalse(self.runtime.media_tasks)
        self.archive.assert_not_awaited()
        self.bot.get_file.assert_not_awaited()

    async def test_failed_task_creation_does_not_leak_reservation_or_coroutine(self):
        with patch.object(self.runtime, '_spawn', side_effect=RuntimeError('Synthetic creation failure')):
            with self.assertRaisesRegex(RuntimeError, 'Synthetic creation failure'):
                self.runtime._start_archive(self.attachment(1).business_message,
                                            SimpleNamespace(bot=self.bot), ('connection-a', 202, 1))
        self.assertEqual(self.runtime.archive_jobs, 0)
        self.assertFalse(self.runtime.media_tasks)
        self.archive.assert_not_awaited()

    async def test_shutdown_drains_active_and_pending_admissions_and_temporary_files(self):
        await self.fill()
        await self.runtime.close()
        self.assertFalse(self.runtime.tasks)
        self.assertFalse(self.runtime.media_tasks)
        self.assertFalse(self.active)
        self.assertEqual(self.runtime.archive_jobs, 0)
        self.assertEqual(list(self.media.iterdir()), [])
        self.assertIsNone(self.runtime._start_archive(self.attachment(35).business_message,
                                                     SimpleNamespace(bot=self.bot), ('connection-a', 202, 35)))
        self.assertEqual(self.runtime.archive_jobs, 0)

    async def test_rejected_voice_claim_survives_free_capacity_and_restart_without_asr(self):
        await self.fill()
        refused = self.attachment(35, kind='voice')
        await self.emit(refused)
        await self.intake_done(35)
        self.release_all()
        await self.settle()
        self.assertEqual(self.attempts(), [])
        self.transcribe.assert_not_awaited()
        await self.runtime.close()
        self.runtime = self.new_runtime()
        self.application.bot_data['business_runtime'] = self.runtime
        before = self.bot.get_file.await_count
        await self.emit(refused)
        await self.settle()
        self.assertEqual(self.bot.get_file.await_count, before)
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        await self.emit(self.attachment(36, kind='voice'))
        await self.settle()
        self.transcribe.assert_awaited_once()
        self.analyze.assert_called_once()
        self.assertEqual(self.attempts(), [(36, 1, 'transcribed')])
        self.assertNotIn(35, self.retrieved)

    async def test_owner_pause_cancels_download_backlog_and_drops_new_intake(self):
        await self.fill()
        await self.emit(self.event(50, 'Отвечаю сам', owner=True))
        self.assertGreater(storage.owner_activity_until('connection-a', 202), self.now)
        await self.emit(self.event(51, 'Новый вопрос?'))
        await self.settle()
        self.assertEqual(self.runtime.archive_jobs, 0)
        self.assertEqual(len(self.runtime.media_tasks), 0)
        self.assertEqual(self.bot.get_file.await_count, 2)
        self.assertIsNone(storage.get_message(202, 51))
        self.assertFalse(self.active)
        self.assertEqual(list(self.media.iterdir()), [])
        self.assertFalse(media_archive._RESERVED_BYTES)
        self.assertTrue(all(storage.get_message(202, number)['media_path'] is None
                            for number in range(1, LIMIT + 1)))
        self.analyze.assert_not_called()
        await self.runtime.close()

    async def test_overload_edit_and_delete_notice_show_missing_file_without_extra_message(self):
        await self.fill()
        await self.emit(self.attachment(35, kind='voice', caption='Original <&>'))
        await self.intake_done(35)
        self.assertEqual(len(self.notices()),1)
        self.assertIn('очередь занята или файл недоступен',self.notices()[0]['text'])
        self.assertEqual(self.notices()[0]['chat_id'],101)
        # The new intake diagnostic is complete. Isolate edit/delete delivery,
        # whose two content notices must still have no extra fallback messages.
        self.bot.send_message.reset_mock()
        await self.emit(self.attachment(35, kind='voice', caption='Changed <&>', edit=True))
        await self.until(lambda: len(self.notices()) == 1)
        with redirect_stdout(io.StringIO()):
            await self.emit(self.deleted_event(35))
            await self.until(lambda: len(self.notices()) == 2)
        notices = self.visible_notices()
        self.assertEqual(len(notices), 2)
        self.assertTrue(all(MISSING in part for part in notices))
        self.assertIn('Original <&>', notices[0])
        self.assertIn('Changed <&>', notices[0])
        self.assertIn('Changed <&>', notices[1])
        self.assertTrue(storage.get_message(202, 35)['deleted'])
        self.bot.send_voice.assert_not_awaited()
        self.transcribe.assert_not_awaited()
        self.assertEqual(self.attempts(), [])
        await self.runtime.close()

    async def test_generic_archive_failure_marks_missing_without_leaking_error_or_path(self):
        self.outcomes[1] = RuntimeError('SYNTHETIC-PRIVATE-ERROR path=/private/token')
        self.release_all()
        output = io.StringIO()
        with redirect_stdout(output):
            await self.emit(self.attachment(1))
            await self.settle()
            await self.emit(self.deleted_event(1))
            await self.settle()
        self.assertEqual(len(self.notices()), 1)
        self.assertIn(MISSING, self.visible_notices()[0])
        combined = output.getvalue() + ''.join(self.visible_notices())
        self.assertNotIn('SYNTHETIC-PRIVATE', combined)
        self.assertNotIn('/private/', combined)
        self.assertNotIn(str(self.media), combined)
        self.bot.send_document.assert_not_awaited()

    async def test_edit_while_accepted_archive_pending_marks_current_availability_then_file_survives(self):
        await self.emit(self.attachment(1, caption='ок'))
        await self.until(lambda: 1 in self.active)
        self.assertIsNone(storage.get_message(202, 1)['media_path'])
        await self.emit(self.attachment(1, caption='Изменённая подпись <&>', edit=True))
        await self.until(lambda: len(self.notices()) == 1)
        self.assertIn(MISSING, self.visible_notices()[0])
        self.assertNotIn('не сохранено', self.visible_notices()[0])
        self.gates[1].set()
        await self.settle()
        row = storage.get_message(202, 1)
        self.assertEqual((row['original_text'], row['current_text']), ('ок', 'Изменённая подпись <&>'))
        saved = Path(row['media_path'])
        self.assertEqual(saved.read_bytes(), self.raw_audio)
        self.assertEqual(len(self.notices()), 1)
        await self.emit(self.deleted_event(1))
        await self.settle()
        self.assertEqual(len(self.notices()), 2)
        self.assertNotIn(MISSING, self.visible_notices()[1])
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(saved.read_bytes(), self.raw_audio)
        self.analyze.assert_not_called()

    async def test_saved_media_and_plain_text_do_not_receive_missing_label(self):
        self.release_all()
        await self.emit(self.attachment(1))
        await self.emit(self.event(2, 'ок'))
        await self.settle()
        await self.emit(self.deleted_event(1, 2))
        await self.settle()
        self.assertEqual(len(self.notices()), 2)
        self.assertTrue(all(MISSING not in part for part in self.visible_notices()))
        self.bot.send_document.assert_awaited_once()

    async def test_policy_rejects_invalid_capacity_without_any_download(self):
        for capacity in (0, -1, True, 1.5, 129, 1):
            with self.subTest(capacity=capacity), self.assertRaises(ValueError):
                runtime_module.BusinessRuntime(analyze=self.analyze, archive=self.archive,
                    notify=main.notify_important_message, edited=main.process_edited_business_message,
                    deleted=main.process_deleted_business_messages,
                    policy=replace(self.runtime.policy, max_archive_jobs=capacity))
        self.bot.get_file.assert_not_awaited()


class MissingMediaFormattingTests(unittest.TestCase):
    def test_missing_label_preserves_maximum_content_and_utf16_limits(self):
        identity = NotificationIdentity(202, 'Synthetic <&>', None, 202, 17)
        before, after = '🙂' * 4000 + '<&>', 'changed<&>' * 1500
        parts = change_parts('edit', identity, before=before, after=after, media_missing=True)
        bodies = defaultdict(str)
        footer = '\n\n' + MISSING + '\n\n' + SIGNATURE
        self.assertGreater(len(parts), 1)
        for part in parts:
            tree = ElementTree.fromstring('<root>' + part + '</root>')
            plain = ''.join(tree.itertext())
            self.assertLessEqual(len(plain.encode('utf-16-le')) // 2, 4096)
            self.assertTrue(plain.endswith(footer))
            self.assertEqual(plain.count(MISSING), 1)
            section = tree.findall('b')[-1]
            bodies[section.text[:-1]] += section.tail[1:-len(footer)]
        self.assertEqual(bodies['Было'], before)
        self.assertEqual(bodies['Стало'], after)

    def test_media_state_is_a_boolean_not_provider_text(self):
        identity = NotificationIdentity(202, 'Synthetic', None, 202, 17)
        for value in ('private arbitrary text', 1, None):
            with self.subTest(value=value), self.assertRaises(NotificationRejected):
                change_parts('delete', identity, text='Synthetic', media_missing=value)


if __name__ == '__main__':
    unittest.main()
