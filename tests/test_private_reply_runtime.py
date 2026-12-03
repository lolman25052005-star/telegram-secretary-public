"""Private mode, revoke races and context isolation through real PTB dispatch."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch
import unittest

import test_dialog_business as fixture
from test_business_runtime import analysis, runtime_module
import privacy_vault
from privacy_vault import PrivacyVault, PrivacyError


class PrivateBusinessTests(unittest.IsolatedAsyncioTestCase):
    emit = fixture.DialogBusinessTests.emit
    event = fixture.DialogBusinessTests.event
    settle = fixture.DialogBusinessTests.settle
    replies = fixture.DialogBusinessTests.replies
    notices = fixture.DialogBusinessTests.notices
    cleanup_runtime = fixture.DialogBusinessTests.cleanup_runtime
    wait_until = fixture.DialogBusinessTests.wait_until
    key = fixture.DialogBusinessTests.key
    intake = fixture.DialogBusinessTests.intake
    advance = fixture.DialogBusinessTests.advance
    flush = fixture.DialogBusinessTests.flush

    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        mapped = patch.object(privacy_vault, 'storage', fixture.storage)
        mapped.start()
        self.addCleanup(mapped.stop)

    def new_runtime(self):
        runtime = fixture.DialogBusinessTests.new_runtime(self)
        self.vault = PrivacyVault()
        self.archive_lookup = Mock(return_value='')
        runtime.privacy = self.vault
        runtime.archive_retrieval = self.archive_lookup
        return runtime

    def revision(self):
        return self.vault.overview(101, 'connection-a')['revision']

    def enable(self, chat=202, **changes):
        self.memory.ensure_dialog(self.key(chat), 'Synthetic')
        self.vault.set_recipient(self.key(chat), expected_revision=self.revision(),
                                 stealth=True, **changes)

    def fact(self, chat=202, **changes):
        fields = dict(label='Синтетическая справка', text='SYNTHETIC_SELECTED_7239',
                      level='selected', allowed_chat_ids=(chat,))
        fields.update(changes)
        return self.vault.put_fact(101, 'connection-a', expected_revision=self.revision(), **fields)[0]

    async def test_off_preserves_signature_and_normal_memory(self):
        await self.emit(self.event())
        await self.flush()
        self.assertTrue(self.replies()[0]['text'].endswith(runtime_module.SIGNATURE))
        self.assertEqual(self.dialog_ai.await_args.args[0].privacy_facts, ())
        self.assertEqual(__import__('json').loads(self.memory.snapshot(self.key()).summary)['kind'], 'source_digest_v1')

    async def test_selected_facts_style_and_signature_apply_only_to_exact_recipient(self):
        self.enable(custom_style='Коротко и на ты.')
        self.fact()
        self.dialog_ai.return_value = analysis(dialog_summary='SYNTHETIC_MUST_NOT_ENTER_NORMAL_SUMMARY',
                                               suggested_reply='Короткий ответ.\n\n' + runtime_module.SIGNATURE)
        await self.emit(self.event())
        await self.flush()
        self.assertEqual(self.replies()[0]['text'], 'Короткий ответ')
        request = self.dialog_ai.await_args.args[0]
        self.assertEqual(request.privacy_facts[0][1], 'SYNTHETIC_SELECTED_7239')
        self.assertEqual(request.custom_style, 'Коротко и на ты.')
        self.assertTrue(request.stealth)
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')
        await self.emit(self.event(2, chat_id=303))
        await self.flush()
        other = self.dialog_ai.await_args.args[0]
        self.assertEqual(other.privacy_facts, ())
        self.assertFalse(other.stealth)
        self.assertTrue(self.replies()[-1]['text'].endswith(runtime_module.SIGNATURE))

    async def test_revoke_during_generation_discards_answer_and_never_retries(self):
        self.enable()
        identifier = self.fact()
        entered, release = asyncio.Event(), asyncio.Event()
        async def provider(request):
            entered.set()
            await release.wait()
            return analysis(dialog_summary='SYNTHETIC_SELECTED_7239', suggested_reply='SYNTHETIC_SELECTED_7239')
        self.dialog_ai.side_effect = provider
        await self.emit(self.event())
        await self.intake()
        self.advance()
        await asyncio.wait_for(entered.wait(), 5)
        self.fact(fact_id=identifier, allowed_chat_ids=())
        release.set()
        await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.memory.snapshot(self.key()).summary, '')

    async def test_revoke_after_result_just_before_send_blocks_delivery(self):
        self.enable()
        original = runtime_module.safe_reply
        def revoke(result, **kwargs):
            self.vault.set_recipient(self.key(), expected_revision=self.revision(), stealth=False)
            return original(result, **kwargs)
        with patch.object(runtime_module, 'safe_reply', side_effect=revoke):
            await self.emit(self.event())
            await self.flush()
        self.assertEqual(self.replies(), [])

    async def test_policy_read_failure_cannot_fall_back_to_ordinary_model(self):
        with patch.object(self.vault, 'snapshot', side_effect=PrivacyError('privacy_unavailable')):
            await self.emit(self.event())
            await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.analyze.assert_not_called()
        self.assertEqual(self.replies(), [])

    async def test_wrong_chat_policy_rejected_before_provider(self):
        self.enable(chat=303)
        wrong = self.vault.snapshot(self.key(303))
        with patch.object(self.vault, 'snapshot', return_value=wrong):
            await self.emit(self.event())
            await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(), [])

    async def test_stealth_keeps_owner_fifteen_minute_pause_and_never_replays(self):
        self.enable()
        await self.emit(self.event(10, owner=True))
        await self.settle()
        await self.emit(self.event(11))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.now += 899
        await self.emit(self.event(12))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.now += 2
        await self.emit(self.event(13, 'Совсем новое сообщение'))
        await self.flush()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Совсем новое сообщение')

    async def test_new_same_chat_history_remains_available_within_privacy_epoch(self):
        self.enable()
        await self.emit(self.event(1, 'Наше новое обсуждение'))
        await self.flush()
        await self.emit(self.event(7001, 'Вспомни предыдущее'))
        await self.flush()
        request = self.dialog_ai.await_args.args[0]
        digest = __import__('json').loads(request.summary)
        self.assertEqual((digest['kind'], digest['source_count']), ('short_memory_v1', 2))
        self.assertEqual(digest['quotes'][0]['quote'], 'Наше новое обсуждение')
        self.assertNotIn('Вспомни предыдущее', request.summary)
        self.assertIn(('human', 'Наше новое обсуждение', False), request.history)
        self.assertNotIn(('human', 'Вспомни предыдущее', False), request.history)

    async def test_imported_archive_uses_scoped_snapshot_and_never_bypasses_privacy_fence(self):
        self.archive_lookup.return_value = 'SYNTHETIC_OLDER_SAME_CHAT_CONTEXT'
        await self.emit(self.event())
        await self.flush()
        self.assertEqual(self.archive_lookup.call_args.args[0].key, self.key())
        self.assertEqual(self.archive_lookup.call_args.kwargs['before_message_id'], 1)
        self.assertIn('SYNTHETIC_OLDER_SAME_CHAT_CONTEXT', self.dialog_ai.await_args.args[0].payload())
        self.archive_lookup.reset_mock()
        self.enable()
        await self.emit(self.event(2))
        await self.flush()
        self.archive_lookup.assert_not_called()
        self.assertNotIn('SYNTHETIC_OLDER_SAME_CHAT_CONTEXT', self.dialog_ai.await_args.args[0].payload())

    async def test_earlier_archive_on_wire_stops_before_first_recent_turn(self):
        import json
        import sqlite3
        from archive_history import archived_context, HumanChatMapping
        key = self.key()
        self.memory.ensure_dialog(key, 'Synthetic')
        self.memory.remember(key, 10, 'owner', 'Window correction', voice=True)
        for i, body in ((9, 'Earlier note'), (10, 'Window correction'), (25, 'Later turn')):
            fixture.storage.save_message(key.connection_id, key.chat_id, i, key.owner_id, 'Owner',
                                         None, body, None, None)
        def lookup(snapshot, text, *, before_message_id):
            return archived_context(mapping=HumanChatMapping(key.owner_id, key.chat_id, key.connection_id, True),
                query=text, before_message_id=before_message_id, connect=lambda:sqlite3.connect(fixture.storage.DB_PATH),
                owner_guard=lambda:True)
        self.archive_lookup.side_effect = lookup
        await self.emit(self.event(20, 'Current query'))
        await self.flush()
        data = json.loads(self.dialog_ai.await_args.args[0].payload())
        self.assertEqual(self.archive_lookup.call_args.kwargs['before_message_id'], 10)
        self.assertEqual([row['text'] for row in data['available_history']], ['Window correction'])
        self.assertIn('Earlier note', data['earlier_dialogue_archive'])
        for token in ('Window correction','Current query','Later turn'):
            self.assertNotIn(token, data['earlier_dialogue_archive'])

    async def test_invalid_or_oversized_archive_callback_never_starts_generation(self):
        self.archive_lookup.return_value = 'x' * 1501
        await self.emit(self.event())
        await self.flush()
        self.dialog_ai.assert_not_awaited()

    async def test_owner_decision_remains_guarded_even_in_stealth(self):
        self.enable()
        self.dialog_ai.return_value = analysis(dialog_summary='Встреча', requires_owner_decision=True,
                                               suggested_reply='Да, обязательно приду.')
        await self.emit(self.event())
        await self.flush()
        self.assertEqual(self.replies()[0]['text'], runtime_module.OWNER_DECISION_REPLY)

    async def test_calendar_reply_uses_selected_stealth_without_ai_or_private_titles(self):
        self.enable()
        calendar = AsyncMock(return_value='В это время занято.')
        calendar.wants = Mock(return_value=True)
        self.runtime.calendar_reply = calendar
        await self.emit(self.event(text='Свободен завтра в 12?'))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        calendar.assert_awaited_once()
        self.assertEqual(self.replies()[0]['text'], 'В это время занято')

    async def test_calendar_revoke_during_lookup_discards_burst_without_retry(self):
        self.enable()
        entered, release = asyncio.Event(), asyncio.Event()
        async def lookup(*args, **kwargs):
            entered.set()
            await release.wait()
            return 'Время доступно.'
        calendar = AsyncMock(side_effect=lookup)
        calendar.wants = Mock(return_value=True)
        self.runtime.calendar_reply = calendar
        await self.emit(self.event(text='Свободен завтра в 12?'))
        await self.intake()
        self.advance()
        await asyncio.wait_for(entered.wait(), 5)
        self.vault.set_recipient(self.key(), expected_revision=self.revision(), stealth=False)
        release.set()
        await self.settle()
        self.dialog_ai.assert_not_awaited()
        calendar.assert_awaited_once()
        self.assertEqual(self.replies(), [])


if __name__ == '__main__':
    unittest.main()
