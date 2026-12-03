"""Real owner controls and SQLite view watermarks; synthetic messages only."""
import unittest
from unittest.mock import patch

import test_dialog_controls as controls_fixture
import test_dialog_memory as memory_fixture

memory = memory_fixture.memory


class DialogListStoreTests(unittest.TestCase):
    setUp = memory_fixture.DialogMemoryTests.setUp
    query = memory_fixture.DialogMemoryTests.query
    archive = memory_fixture.DialogMemoryTests.archive
    command = memory_fixture.DialogMemoryTests.command
    mutate = memory_fixture.DialogMemoryTests.mutate

    def test_clear_captured_view_keeps_new_activity_and_all_history_controls(self):
        self.store.clock = lambda: 1800000000.0
        self.archive(1, 'original archive')
        self.store.ensure_dialog(self.key, 'First')
        self.store.remember(self.key, 1, 'human', 'original memory')
        self.assertTrue(self.mutate(style='aggressive_mock'))
        second = memory.DialogKey(101, 'synthetic-business', 303)
        self.store.ensure_dialog(second, 'Second')
        view, _ = self.store.dialog_list_page(101)
        saved = self.store.export_snapshot(self.key)
        archive_before = self.query('SELECT * FROM messages')
        # Existing and entirely new dialogues arriving after the displayed view
        # remain visible even if the owner confirms the older clear prompt.
        self.store.remember(second, 2, 'human', 'new message during confirmation')
        third = memory.DialogKey(101, 'synthetic-business', 404)
        self.store.ensure_dialog(third, 'Third')
        self.assertTrue(self.store.change_list_view(self.command(2), expected_revision=view.revision,
                                                    through=view.through))
        self.assertEqual({item.key for item in self.store.list_dialogs(101)}, {second, third})
        self.assertEqual(self.store.export_snapshot(self.key), saved)
        self.assertEqual(self.query('SELECT * FROM messages'), archive_before)
        self.assertEqual(len(self.store.dialog_list_page(101, include_hidden=True)[1]), 3)
        # Undo survives a new store object/restart, and only changes visibility.
        restarted = memory.DialogStore(clock=self.store.clock)
        current, _ = restarted.dialog_list_page(101)
        self.assertTrue(restarted.change_list_view(self.command(3), expected_revision=current.revision, undo=True))
        self.assertEqual(len(restarted.list_dialogs(101)), 3)
        self.assertEqual(restarted.export_snapshot(self.key), saved)

    def test_stale_clear_undo_and_duplicate_command_cannot_change_new_view(self):
        self.store.ensure_dialog(self.key)
        first, _ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(self.command(1), expected_revision=first.revision,
                                                    through=first.through))
        self.store.remember(self.key, 2, 'human', 'visible again')
        second, _ = self.store.dialog_list_page(101)
        self.assertFalse(self.store.change_list_view(self.command(2), expected_revision=first.revision,
                                                     through=second.through))
        self.assertTrue(self.store.change_list_view(self.command(3), expected_revision=second.revision,
                                                    through=second.through))
        self.assertFalse(self.store.change_list_view(self.command(4), expected_revision=second.revision, undo=True))
        current, _ = self.store.dialog_list_page(101)
        self.assertFalse(self.store.change_list_view(self.command(4), expected_revision=current.revision, undo=True))
        self.assertTrue(self.store.change_list_view(self.command(5), expected_revision=current.revision, undo=True))
        self.assertEqual(len(self.store.list_dialogs(101)), 1)

    def test_schema_upgrade_keeps_existing_dialogs_and_owner_gate(self):
        self.store.ensure_dialog(self.key)
        self.query('DROP TABLE dialog_list_view')
        self.query('DROP TABLE dialog_list_activity')
        fresh = memory.DialogStore()
        view, rows = fresh.dialog_list_page(101)
        self.assertEqual((view.through, len(rows)), (0, 1))
        self.assertTrue(fresh.change_list_view(self.command(), expected_revision=0, through=0))
        self.assertEqual(fresh.list_dialogs(101), ())
        memory_fixture.storage.set_setting('owner_user_id', '999')
        with self.assertRaisesRegex(memory.DialogMemoryError, 'dialog_owner_denied'):
            fresh.change_list_view(self.command(2), expected_revision=1, undo=True)


class DialogListControlTests(unittest.IsolatedAsyncioTestCase):
    # Reuse actual PTB application construction without rerunning inherited tests.
    for _name in ('event', 'emit', 'until', 'asyncSetUp', 'make_application', 'send', 'click',
                  'finish_export', 'snapshot', 'select', 'texts'):
        locals()[_name] = getattr(controls_fixture.DialogControlTests, _name)

    async def test_grok_selector_shares_clear_and_new_activity_with_dialog_list(self):
        menu = controls_fixture.menu
        await self.click('DIALOGS')
        await self.click('CLEAR_LIST')
        await self.click('CONFIRM_LIST')
        await self.click('GROK')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].choices, ())
        self.store.remember(self.key, 777, 'human', 'fresh visible message')
        await self.click('GROK')
        grok = self.app.bot_data[menu['STATE_KEY']].choices
        await self.click('DIALOGS')
        self.assertEqual(grok, self.app.bot_data[menu['STATE_KEY']].choices)
        self.assertEqual([key for _, key in grok], [('connection-a', 202)])
        self.endpoint.assert_not_awaited()

    async def test_confirm_cancel_and_new_messages_preserved_without_runtime_change(self):
        menu = controls_fixture.menu
        runtime = self.app.bot_data['business_runtime']
        with patch.object(runtime, 'dialog_changed') as changed:
            await self.click('DIALOGS')
            self.assertIn(menu['CLEAR_LIST'], {button.text for row in
                self.app.bot.send_message.await_args.kwargs['reply_markup'].keyboard for button in row})
            await self.click('CLEAR_LIST')
            self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'confirm_list_clear')
            await self.click('CANCEL')
            await self.click('CONFIRM_LIST')
            self.assertEqual(len(self.store.list_dialogs(101)), 2)
            await self.click('DIALOGS')
            await self.click('CLEAR_LIST')
            self.store.remember(self.key, 777, 'human', 'arrived while asking')
            number = await self.click('CONFIRM_LIST')
            self.assertEqual([row.key for row in self.store.list_dialogs(101)], [self.key])
            await self.click('CONFIRM_LIST', number=number)
            self.assertEqual(len(self.store.list_dialogs(101)), 1)
            labels = {button.text for row in self.app.bot.send_message.await_args.kwargs['reply_markup'].keyboard for button in row}
            self.assertNotIn(menu['UNDO_LIST'], labels)
        changed.assert_not_called()
        self.endpoint.assert_not_awaited()

    async def test_unauthorized_expired_and_stale_buttons_never_clear_or_become_ai(self):
        menu = controls_fixture.menu
        await self.click('DIALOGS')
        await self.click('CLEAR_LIST')
        for changes in ({'user': 404}, {'chat': -101, 'chat_type': 'group'}, {'sender_bot': True},
                        {'kind': 'edited_message'}, {'kind': 'business_message'}):
            await self.click('CONFIRM_LIST', **changes)
            self.assertEqual(len(self.store.list_dialogs(101)), 2)
        self.clock += 601
        await self.click('CONFIRM_LIST')
        self.assertEqual(len(self.store.list_dialogs(101)), 2)
        for label in ('CLEAR_LIST', 'CONFIRM_LIST', 'UNDO_LIST'):
            await self.click('AI')
            await self.click(label)
            self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'home')
        self.endpoint.assert_not_awaited()
