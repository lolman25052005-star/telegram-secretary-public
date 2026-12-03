"""Owner-confirmed style samples through the real Mini App boundary, offline."""
from contextlib import closing
from dataclasses import replace
import unittest
from unittest.mock import AsyncMock, patch

from dialog_memory import DialogKey
from miniapp_auth import MiniAppError
from personalization import PersonalizationStore
import test_miniapp_service as fixture


class ExampleApprovalTests(unittest.IsolatedAsyncioTestCase):
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action
    change_owner = fixture.MiniAppServiceTests.change_owner

    def setUp(self):
        fixture.MiniAppServiceTests.setUp(self)
        self.store = PersonalizationStore(connect=self.connect)
        self.service._personal_store = lambda: self.store
        self.other = DialogKey(101, self.key.connection_id, 303)
        self.service.dialogs.ensure_dialog(self.other, label='Synthetic other')

    def example(self, *, key=None, category='desired', source='owner'):
        key = key or self.key
        return self.store.add_example(key, expected_revision=self.store.snapshot(key).revision,
            style='friendly', category=category, source=source, source_id='synthetic-message',
            text='Привет! Уточни, пожалуйста, что нужно сделать.')

    async def card(self, key=None):
        opaque = self.service.opaque(self.identity, 'dialog', key or self.key)
        return (await self.service.screen(self.identity, 'personalization', {'id': opaque}))[0]

    async def approve(self, card, example_id):
        return await self.action('personalization.example_approve',
            {'id': card['id'], 'example_id': example_id}, card['revision'])

    def all_items(self, key=None, category='desired'):
        return self.store.examples(key or self.key, style='friendly', category=category,
                                   approved_only=False, limit=10)

    async def test_one_owner_desired_sample_only_no_implicit_grants_or_other_approval(self):
        selected = self.example()
        self.example()
        self.example(key=self.other)
        before = self.store.snapshot(self.key)
        card = await self.card()
        opaque = next(item['id'] for item in card['desired_examples']
            if self.service.resolve(self.identity, 'style_example', item['id'])[1] == selected)
        result = await self.approve(card, opaque)
        self.assertEqual(result, {'message': 'Сохранено'})
        self.assertEqual([x['example_id'] for x in self.all_items() if x['approved']], [selected])
        self.assertFalse(any(x['approved'] for x in self.all_items(self.other)))
        after = self.store.snapshot(self.key)
        self.assertEqual(after.revision, before.revision + 1)
        for field in ('enabled', 'authority', 'style', 'special_state', 'context_epoch', 'profile'):
            self.assertEqual(getattr(after, field), getattr(before, field))
        self.application.bot.send_message.assert_not_awaited()

    async def test_unknown_and_wrong_kind_ids_are_rejected(self):
        self.example()
        card = await self.card()
        for opaque in ('missing-style-example', card['id']):
            with self.subTest(opaque=opaque), self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.approve(card, opaque)
        self.assertFalse(any(x['approved'] for x in self.all_items()))

    async def test_approval_runtime_callback_keeps_other_dialog_pending_and_draft(self):
        from business_runtime import BusinessRuntime, ReplyPolicy
        self.store.configure_global(101, expected_revision=0, enabled=True)
        self.example()
        policy = self.store.snapshot(self.other)
        other_draft = self.store.begin_draft(self.other, 'synthetic-other',
            expected_revision=policy.revision, expected_context_epoch=policy.context_epoch,
            expected_global_revision=policy.global_revision, body='Другой подтверждаемый ответ')
        runtime = BusinessRuntime(analyze_async=AsyncMock(), analyze_dialog=AsyncMock(),
            archive=AsyncMock(), notify=AsyncMock(), edited=AsyncMock(), deleted=AsyncMock(),
            policy=ReplyPolicy(), memory=self.service.dialogs, personalization=self.store)
        self.application.bot_data['business_runtime'] = runtime
        with patch.dict(type(runtime).dialog_changed.__globals__, configured_owner=lambda: 101):
            selected = runtime._state((self.key.connection_id, self.key.chat_id))
            other = runtime._state((self.other.connection_id, self.other.chat_id))
            selected.pending[1] = object()
            other.pending[2] = object()
            before = (other.version, other.cancellation, other.memory_epoch, other.archive_epoch)
            card = await self.card()
            await self.approve(card, card['desired_examples'][0]['id'])
        self.assertEqual(selected.pending, {})
        self.assertIn(2, other.pending)
        self.assertEqual((other.version, other.cancellation, other.memory_epoch, other.archive_epoch), before)
        self.assertTrue(self.store.is_current(other_draft))

    async def test_example_of_other_dialog_cannot_be_approved_from_this_card(self):
        self.example(key=self.other)
        card, other = await self.card(), await self.card(self.other)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.approve(card, other['desired_examples'][0]['id'])
        self.assertFalse(self.all_items(self.other)[0]['approved'])

    async def test_stale_card_cannot_approve_sample(self):
        self.example()
        card = await self.card()
        self.store.configure(self.key, expected_revision=card['revision'], style='business')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.approve(card, card['desired_examples'][0]['id'])
        self.assertFalse(self.all_items()[0]['approved'])

    async def test_nonowner_cannot_approve_with_copied_ids(self):
        self.example()
        card = await self.card()
        payload = {'id': card['id'], 'example_id': card['desired_examples'][0]['id']}
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.service.action(replace(self.identity, user_id=999),
                'personalization.example_approve', payload, card['revision'], self.request_id())
        self.assertFalse(self.all_items()[0]['approved'])

    async def test_observed_and_nonowner_sources_cannot_be_reclassified(self):
        for category, source in (('observed', 'owner'), ('desired', 'history'), ('desired', 'ai')):
            with self.subTest(category=category, source=source):
                identifier = self.example(category=category, source=source)
                card = await self.card()
                opaque = next(item['id'] for item in card[category + '_examples']
                    if self.service.resolve(self.identity, 'style_example', item['id'])[1] == identifier)
                with self.assertRaisesRegex(MiniAppError, 'stale'):
                    await self.approve(card, opaque)
                self.assertFalse(any(x['approved'] for x in self.all_items(category=category)))

    async def test_owner_revocation_between_card_check_and_store_commit_is_blocked(self):
        self.example()
        card = await self.card()
        original = self.store.approve_example
        def revoke(*args, **kwargs):
            self.change_owner()
            return original(*args, **kwargs)
        with patch.object(self.store, 'approve_example', side_effect=revoke):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.approve(card, card['desired_examples'][0]['id'])
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT approved FROM personalization_examples').fetchone()[0], 0)

    async def test_second_approval_requires_a_current_unapproved_example(self):
        self.example()
        card = await self.card()
        await self.approve(card, card['desired_examples'][0]['id'])
        refreshed = await self.card()
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.approve(refreshed, refreshed['desired_examples'][0]['id'])


if __name__ == '__main__':
    unittest.main()
