"""Real PTB dispatch, temporary SQLite, synthetic ownership changes and fake SDK."""
import asyncio
from contextlib import redirect_stdout, redirect_stderr
from datetime import datetime, timezone
import io
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import CommandHandler
import test_business_runtime as fixture
from change_notifications import deliver_change_notification

main, storage = fixture.main, fixture.storage
REAL_SLEEP = asyncio.sleep
OLD_MARKER = 'SYNTHETIC_OLD_OWNER_ARCHIVE'


def change_owner():
    storage.set_setting('owner_user_id', 303)
    storage.set_setting('notification_chat_id', 303)


def connection(identifier='connection-a', owner=101, enabled=True, bot=False):
    return SimpleNamespace(id=identifier, is_enabled=enabled,
                           user=SimpleNamespace(id=owner, is_bot=bot),
                           rights=SimpleNamespace(can_reply=True))


class NotificationOwnershipTests(unittest.IsolatedAsyncioTestCase):
    # Reuse setup/dispatch helpers, not all inherited regression test methods.
    new_runtime = fixture.BusinessDispatchTests.new_runtime
    cleanup_runtime = fixture.BusinessDispatchTests.cleanup_runtime
    event = fixture.BusinessDispatchTests.event
    deleted_event = fixture.BusinessDispatchTests.deleted_event
    emit = fixture.BusinessDispatchTests.emit
    settle = fixture.BusinessDispatchTests.settle
    wait_until = fixture.BusinessDispatchTests.wait_until
    replies = fixture.BusinessDispatchTests.replies
    notices = fixture.BusinessDispatchTests.notices

    async def asyncSetUp(self):
        await fixture.BusinessDispatchTests.asyncSetUp(self)
        self.bot.get_business_connection.return_value = connection()
        self.bot.send_document = AsyncMock()
        self.bot.username = 'SyntheticNotificationBot'
        self.sent, self.media = [], []
        self.documents = []
        self.bot.send_message.side_effect = self.send
        self.bot.send_document.side_effect = self.send_document
        self.application.add_handler(CommandHandler('summary', main.manual_summary))
        self.addAsyncCleanup(main.stop_summary_runtime, self.application)
        # Skip delivery pacing only. All test synchronization uses explicit events.
        async def pace(_seconds):
            await REAL_SLEEP(0)
        async def deliver(**kwargs):
            return await deliver_change_notification(**kwargs, sleep=pace)
        for target, attr, value in ((main, 'deliver_change_notification', deliver),
                                    (main.asyncio, 'sleep', pace)):
            patcher = patch.object(target, attr, side_effect=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def send(self, **kwargs):
        self.sent.append((kwargs, storage.get_setting('owner_user_id')))

    async def send_document(self, **kwargs):
        self.documents.append((kwargs, storage.get_setting('owner_user_id')))

    def archive_row(self, number, *, cid='connection-a', text='Synthetic original',
                    summary=OLD_MARKER, media=False):
        path = Path(self.temp.name) / f'synthetic-{number}.bin' if media else None
        if path:
            path.write_bytes(b'synthetic public attachment')
        storage.save_message(cid, 202, number, 202, 'Synthetic sender', None, text,
                             'document' if media else None, str(path) if path else None,
                             fixture.analysis(summary=summary))

    async def summary(self, owner=101):
        message = Message(9001, datetime.now(timezone.utc), Chat(owner, 'private'),
                          from_user=User(owner, 'Synthetic owner', is_bot=False), text='/summary',
                          entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, 8)])
        message.set_bot(self.bot)
        await self.emit(Update(9001, message=message))
        runtime = self.application.bot_data.get('summary_runtime')
        if runtime is not None and runtime.task is not None:
            await runtime.task

    async def test_audit_important_never_retargets_after_business_reply_await(self):
        self.analyze.return_value = fixture.analysis(importance=8, summary=OLD_MARKER)
        async def send(**kwargs):
            await self.send(**kwargs)
            if kwargs.get('business_connection_id'):
                await REAL_SLEEP(0)
                change_owner()
        self.bot.send_message.side_effect = send
        await self.emit(self.event(1, 'Synthetic old owner question?'))
        await self.settle()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0]['chat_id'], 202)
        self.assertNotIn(OLD_MARKER, self.sent[0][0]['text'])

    async def test_audit_edit_stops_new_parts_after_first_send_changes_owner(self):
        self.archive_row(1, text='old ' * 1000)
        async def send(**kwargs):
            await self.send(**kwargs)
            change_owner()
        self.bot.send_message.side_effect = send
        await self.emit(self.event(1, 'new ' * 1000, edit=True))
        await self.settle()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0]['chat_id'], 101)
        self.assertEqual(storage.get_message(202, 1)['current_text'], 'new ' * 1000)

    async def test_audit_delete_stops_media_and_next_notice_but_keeps_archive_marks(self):
        self.archive_row(1, media=True)
        self.archive_row(2)
        async def send(**kwargs):
            await self.send(**kwargs)
            change_owner()
        self.bot.send_message.side_effect = send
        await self.emit(self.deleted_event(1, 2))
        await self.settle()
        self.assertEqual(len(self.sent), 1)
        self.bot.send_document.assert_not_awaited()
        self.assertTrue(all(storage.get_message(202, n)['deleted'] for n in (1, 2)))

    async def test_audit_new_owner_summary_excludes_old_connection_archive(self):
        self.archive_row(1)
        change_owner()
        await self.summary(303)
        self.assertEqual(len(self.sent), 1)
        actual = self.sent[0][0]
        self.assertEqual(actual['chat_id'], 303)
        self.assertNotIn(OLD_MARKER, actual['text'])
        self.assertIn('пока недоступны', actual['text'])
        self.assertNotIn('Новых сообщений нет', actual['text'])
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        self.bot.get_business_connection.assert_awaited_once_with('connection-a')

    async def test_direct_important_bad_private_recipient_denies_without_io(self):
        for setting in ('', '-101', '303', 'bad', '0', '0101'):
            with self.subTest(setting=setting):
                storage.set_setting('notification_chat_id', setting)
                await main.notify_important_message(self.event().business_message,
                                                   fixture.analysis(importance=8),
                                                   SimpleNamespace(bot=self.bot), expected_owner=101, owner_guard=lambda: True)
                await main.send_summary(SimpleNamespace(bot=self.bot), expected_owner=101)
        self.bot.send_message.assert_not_awaited()
        self.bot.get_business_connection.assert_not_awaited()

    async def test_explicit_old_or_missing_runtime_identity_never_recaptures_new_owner(self):
        change_owner()
        for expected in (101, None, True, -303):
            await main.notify_important_message(self.event().business_message,
                                               fixture.analysis(importance=8),
                                               SimpleNamespace(bot=self.bot), expected_owner=expected, owner_guard=lambda: True)
        self.bot.send_message.assert_not_awaited()

    async def test_important_owner_takeover_mutes_pending_notice(self):
        self.analyze.return_value = fixture.analysis(importance=8)
        async def send(**kwargs):
            await self.send(**kwargs)
            if kwargs.get('business_connection_id'):
                await self.emit(self.event(2, owner=True))
        self.bot.send_message.side_effect = send
        await self.emit(self.event(1, 'Synthetic important request?'))
        await self.settle()
        # The already started Business send cannot be recalled; a later owner
        # notice is cancelled immediately by manual takeover in that dialogue.
        self.assertEqual([item[0]['chat_id'] for item in self.sent], [202])

    async def test_important_recipient_change_after_first_part_stops_sequence(self):
        self.analyze.return_value = fixture.analysis(importance=8, summary='x' * 12000)
        async def send(**kwargs):
            await self.send(**kwargs)
            if not kwargs.get('business_connection_id'):
                storage.set_setting('notification_chat_id', '-101')
        self.bot.send_message.side_effect = send
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(len(self.sent), 2)  # Business reply plus first owner part.

    async def test_delete_owner_changed_while_waiting_media_never_reauthorizes(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def archive(*args):
            entered.set()
            await release.wait()
            return None, None
        self.archive.side_effect = archive
        await self.emit(self.event(text=None, media=True))
        await asyncio.wait_for(entered.wait(), 5)
        await self.wait_until(lambda: len(self.notices())==1)
        self.assertIn('Распознавание голосовых и аудио из видео сейчас выключено',self.notices()[0]['text'])
        self.assertEqual(self.notices()[0]['chat_id'],101)
        # The initial disabled-ASR notice was authorized for the old owner and
        # has already finished. No notification may occur after this boundary.
        self.bot.send_message.reset_mock();self.sent.clear()
        await self.emit(self.deleted_event(1))
        await self.wait_until(lambda: self.bot.get_business_connection.await_count >= 2)
        change_owner()
        release.set()
        await self.settle()
        self.bot.send_message.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.sent,[])

    async def test_summary_change_during_lookup_sends_nothing_and_does_not_mark(self):
        self.archive_row(1)
        async def lookup(_cid):
            await REAL_SLEEP(0)
            change_owner()
            return connection()
        self.bot.get_business_connection.side_effect = lookup
        await self.summary()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    async def test_summary_manual_authorization_await_cannot_retarget(self):
        self.archive_row(1)
        async def authorized(_update):
            change_owner()
            return True
        with patch.object(main, 'check_owner', side_effect=authorized):
            await self.summary()
        self.bot.get_business_connection.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_summary_mixed_connection_provenance_one_lookup_and_only_included_marks(self):
        kinds = ('good', 'good', 'foreign', 'disabled', 'bad-id', 'missing-user',
                 'bot', 'numeric-id', 'not-bool-enabled', 'error', '', None)
        for number, cid in enumerate(kinds, 1):
            self.archive_row(number, cid=cid, summary=f'row-{number:02d}-private')
        async def lookup(cid):
            if cid == 'error':
                raise RuntimeError('SYNTHETIC-SECRET-LOOKUP-ERROR')
            if cid == 'missing-user':
                return SimpleNamespace(id=cid, is_enabled=True)
            return connection('mismatch' if cid == 'bad-id' else cid,
                              owner=303 if cid == 'foreign' else True if cid == 'numeric-id' else 101,
                              enabled=False if cid == 'disabled' else 1 if cid == 'not-bool-enabled' else True,
                              bot=cid == 'bot')
        self.bot.get_business_connection.side_effect = lookup
        captured = io.StringIO()
        with redirect_stdout(captured), redirect_stderr(captured):
            await self.summary()
        self.assertNotIn('SECRET', captured.getvalue())
        self.assertEqual(self.bot.get_business_connection.await_count, 9)
        self.assertEqual([c.args[0] for c in self.bot.get_business_connection.await_args_list].count('good'), 1)
        visible = '\n'.join(item[0]['text'] for item in self.sent)
        visible += '\n'.join(item[0]['document'].decode('utf-8') for item in self.documents)
        self.assertIn('row-01-private', visible)
        self.assertIn('row-02-private', visible)
        for n in range(3, 13):
            self.assertNotIn(f'row-{n:02d}-private', visible)
        self.assertIn('Часть сообщений пока недоступна', visible)
        self.assertEqual([row['message_id'] for row in storage.get_unsummarized_messages()], list(range(3, 13)))

    async def test_summary_no_cross_invocation_cache_or_owner_backfill(self):
        self.archive_row(1)
        self.bot.get_business_connection.return_value = connection(owner=303)
        await self.summary()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        self.bot.get_business_connection.return_value = connection()
        await self.summary()
        self.assertEqual(self.bot.get_business_connection.await_count, 2)
        self.assertEqual(storage.get_unsummarized_messages(), [])

    async def test_summary_total_validation_deadline_cancels_one_active_lookup_no_new_calls(self):
        for number, cid in enumerate(('good', 'blocked', 'later'), 1):
            self.archive_row(number, cid=cid, summary=f'summary-{cid}')
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def lookup(cid):
            if cid == 'blocked':
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return connection(cid)
        self.bot.get_business_connection.side_effect = lookup
        with patch.object(main, 'SUMMARY_VALIDATION_SECONDS', 1):
            task = asyncio.create_task(self.summary())
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(task, 5)
        self.assertTrue(cancelled.is_set())
        self.assertEqual([call.args[0] for call in self.bot.get_business_connection.await_args_list],
                         ['good', 'blocked'])
        self.assertEqual([row['message_id'] for row in storage.get_unsummarized_messages()], [2, 3])
        self.assertIn('summary-good', self.documents[0][0]['document'].decode('utf-8'))
        self.assertIn('Часть сообщений пока недоступна', self.sent[-1][0]['text'])

    async def test_summary_late_connection_is_excluded_even_when_callback_returns_success(self):
        for number, cid in enumerate(('good', 'late', 'later'), 1):
            self.archive_row(number, cid=cid, summary=f'summary-{cid}')
        clock = [100.0]
        async def lookup(cid):
            if cid == 'late':
                clock[0] += 16
            return connection(cid)
        self.bot.get_business_connection.side_effect = lookup
        with patch.object(main, 'monotonic', side_effect=lambda: clock[0]):
            await self.summary()
        self.assertEqual([call.args[0] for call in self.bot.get_business_connection.await_args_list],
                         ['good', 'late'])
        self.assertEqual([row['message_id'] for row in storage.get_unsummarized_messages()], [2, 3])
        self.assertNotIn('summary-late', '\n'.join(item[0]['text'] for item in self.sent))

    async def test_summary_suppressed_cancellation_drains_and_discards_late_validation(self):
        self.archive_row(1)
        entered, drained = asyncio.Event(), asyncio.Event()
        clock = [100.0]
        async def lookup(cid):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # This case covers a lookup that suppresses one cancellation,
                # then returns after the total deadline. Separate the real
                # lookup/outer timers so a second cancellation cannot interrupt
                # the synthetic cleanup yield on a busy Windows runner.
                clock[0] += 11
                await REAL_SLEEP(0)
                drained.set()
                return connection(cid)
        self.bot.get_business_connection.side_effect = lookup
        with patch.object(main, 'SUMMARY_VALIDATION_SECONDS', 10), \
                patch.object(main, 'SUMMARY_LOOKUP_SECONDS', .01), \
                patch.object(main, 'monotonic', side_effect=lambda: clock[0]):
            task = asyncio.create_task(self.summary())
            await asyncio.wait_for(entered.wait(), 5)
            await asyncio.wait_for(task, 5)
        self.assertTrue(drained.is_set())
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)
        self.assertNotIn(OLD_MARKER, self.sent[0][0]['text'])
        self.assertIn('пока недоступны', self.sent[0][0]['text'])

    async def test_summary_revoked_and_timeout_rows_remain_pending_with_truthful_notice(self):
        self.archive_row(1)
        for result in (connection(enabled=False), TimeoutError('SYNTHETIC-SECRET')):
            self.sent.clear()
            self.bot.get_business_connection.side_effect = result if isinstance(result, Exception) else None
            self.bot.get_business_connection.return_value = result
            await self.summary()
            self.assertEqual(len(self.sent), 1)
            self.assertIn('пока недоступны', self.sent[0][0]['text'])
            self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    async def test_summary_change_after_last_part_prevents_mark(self):
        self.archive_row(1)
        async def send(**kwargs):
            await self.send_document(**kwargs)
            change_owner()
        self.bot.send_document.side_effect = send
        await self.summary()
        self.assertEqual(len(self.documents), 1)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    async def test_summary_unavailable_notice_failure_preserves_even_included_rows(self):
        self.archive_row(1)
        self.archive_row(2, cid='foreign')
        async def lookup(cid):
            return connection(cid, owner=303 if cid == 'foreign' else 101)
        self.bot.get_business_connection.side_effect = lookup
        async def send(**kwargs):
            await self.send(**kwargs)
            raise TimeoutError('Synthetic uncertain unavailable notice')
        self.bot.send_message.side_effect = send
        # Direct sender preserves the existing transport-error propagation contract.
        with self.assertRaises(TimeoutError):
            await main.send_summary(SimpleNamespace(bot=self.bot))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.documents), 1)
        self.assertEqual(len(storage.get_unsummarized_messages()), 2)

    async def test_summary_document_failure_and_no_mark_no_retry(self):
        self.archive_row(1, summary='x' * 12000)
        async def send(**kwargs):
            await self.send_document(**kwargs)
            raise TimeoutError('Synthetic uncertain document')
        self.bot.send_document.side_effect = send
        with self.assertRaises(TimeoutError):
            await main.send_summary(SimpleNamespace(bot=self.bot))
        self.assertEqual(len(self.documents), 1)
        self.assertEqual(len(self.sent), 0)
        self.assertEqual(len(storage.get_unsummarized_messages()), 1)

    async def test_unchanged_owner_deleted_text_error_still_attempts_media(self):
        self.archive_row(1, media=True)
        self.bot.send_message.side_effect = RuntimeError('SYNTHETIC-SECRET-SEND')
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            await self.emit(self.deleted_event(1))
            await self.settle()
        self.bot.send_document.assert_awaited_once()
        self.assertNotIn('SECRET', output.getvalue())


class GuardedSequenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_guard_loss_in_pacing_aborts_before_second_part_and_media(self):
        allowed = True
        send, media = AsyncMock(), AsyncMock(return_value=True)
        async def pacing(_seconds):
            nonlocal allowed
            allowed = False
        result = await deliver_change_notification(build_parts=lambda: ('one', 'two'),
            send_html=send, send_media=media, sleep=pacing, guard=lambda: allowed)
        send.assert_awaited_once_with('one')
        media.assert_not_awaited()
        self.assertTrue(result.authorization_lost)
        self.assertFalse(result.complete)

    async def test_guard_failure_is_redacted_and_no_format_or_send_runs(self):
        def guard():
            raise RuntimeError('SYNTHETIC-SECRET-GUARD')
        build, send = AsyncMock(), AsyncMock()
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = await deliver_change_notification(build_parts=build, send_html=send, guard=guard)
        self.assertTrue(result.authorization_lost)
        self.assertFalse(result.complete)
        build.assert_not_called()
        send.assert_not_awaited()
        self.assertNotIn('SECRET', output.getvalue() + repr(result))

    async def test_media_owner_change_stops_later_operation_without_false_complete(self):
        allowed = True
        async def media():
            nonlocal allowed
            allowed = False
            return True
        result = await deliver_change_notification(build_parts=lambda: ('one',),
            send_html=AsyncMock(), send_media=media, sleep=AsyncMock(), guard=lambda: allowed)
        self.assertEqual(result.media_status, 'confirmed')
        self.assertTrue(result.authorization_lost)
        self.assertFalse(result.complete)
