"""Real owner menu/SQLite with synthetic people; no Telegram/provider requests."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import sqlite3
import unittest
from unittest.mock import AsyncMock, patch
from telegram import Chat, Message, User

import test_dialog_controls as fixture

menu, controls, memory = fixture.menu, fixture.controls, fixture.memory


class GrokContextMenuTests(unittest.IsolatedAsyncioTestCase):
    for _name in ('event', 'emit', 'until', 'make_application', 'send', 'click',
                  'finish_export', 'snapshot', 'select', 'texts'):
        locals()[_name] = getattr(fixture.DialogControlTests, _name)

    async def asyncSetUp(self):
        await fixture.DialogControlTests.asyncSetUp(self)
        self.app.bot.delete_message = AsyncMock()
        self.sent_id = 1000
        async def delivered(**kwargs):
            self.sent_id += 1
            return Message(self.sent_id, datetime.now(timezone.utc), Chat(kwargs['chat_id'], 'private'),
                           from_user=User(999, 'Synthetic bot', is_bot=True), text=kwargs['text'])
        self.app.bot.send_message.side_effect = delivered

    def state(self):
        return self.app.bot_data[menu['STATE_KEY']]

    def latest_buttons(self):
        keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
        return {button.text for row in keyboard.keyboard for button in row}

    async def find(self, username='@SyntheticUser'):
        await self.click('GROK')
        self.assertIn(menu['ENTER_USERNAME'], self.latest_buttons())
        await self.click('ENTER_USERNAME')
        await self.send(username)

    async def open_reference(self, personal):
        if personal:
            await self.select()
            await self.click('DIALOG_CONTEXT')
        else:
            await self.click('SETTINGS')
            await self.click('BUSINESS_CONTEXT')

    def reference(self, personal):
        return self.snapshot().dialog_context if personal else self.store.get_options(101).general_context

    async def test_username_selects_known_connection_then_three_styles_confirm_and_stop(self):
        self.store.ensure_dialog(self.key, 'Synthetic human', username='abcd')
        await self.find('@AbCd')
        self.assertEqual(self.state().mode, 'grok_matches')
        self.assertEqual(self.state().choices, (('Диалог 1', ('connection-a', 202)),))
        self.assertEqual(self.snapshot().style, 'normal')
        await self.send('Диалог 1')
        self.assertEqual(self.state().mode, 'grok')
        self.assertTrue({menu[name] for name in ('MOCK', 'AGGRESSIVE', 'AGGRESSIVE_MOCK')} <= self.latest_buttons())
        await self.click('AGGRESSIVE_MOCK')
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertIn('20 минут', self.texts()[-1])
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'aggressive_mock')
        self.assertIn('Агрессия+насмешка', self.texts()[-1])
        self.assertIn('20:00', self.texts()[-1])
        await self.click('DISABLE_STYLE')
        self.assertEqual((self.snapshot().style, self.snapshot().grok_expires_at), ('normal', 0))
        self.endpoint.assert_not_awaited()

    async def test_multiple_connections_require_explicit_selection_and_keep_hidden_list_hidden(self):
        second = replace(self.key, connection_id='connection-b')
        for key in (self.key, second):
            self.store.ensure_dialog(key, 'Synthetic human', username='SyntheticUser')
        view, _ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(memory.OwnerCommand(999, 101, 101, 1),
                                                   expected_revision=view.revision, through=view.through))
        await self.find()
        self.assertEqual(len(self.state().choices), 2)
        chosen = next(label for label, pair in self.state().choices if pair == ('connection-b', 202))
        await self.send(chosen)
        await self.click('MOCK')
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.store.snapshot(second).style, 'mock')
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertEqual(self.store.dialog_list_page(101)[1], ())

    async def test_unknown_invalid_and_excluded_username_never_activate_or_call_ai(self):
        self.store.ensure_dialog(self.key, 'Synthetic human', username='SyntheticUser')
        snapshot = self.snapshot()
        self.assertTrue(self.store.mutate_dialog(self.key, memory.OwnerCommand(999, 101, 101, 1),
            expected_revision=snapshot.revision, expected_global_revision=snapshot.global_revision, excluded=True))
        for name in ('@UnknownUser', '@SyntheticUser', 'https://example.invalid/name', '@bad name', '@'):
            await self.find(name)
            self.assertEqual(self.state().mode, 'await_grok_username')
            self.assertIn('личные', self.texts()[-1])
            await self.click('BACK')
            self.assertEqual(self.state().mode, 'grok_dialogs')
        self.assertEqual(self.snapshot().style, 'normal')
        self.endpoint.assert_not_awaited()

    async def test_username_input_cancel_ttl_and_wrong_owner_do_not_lookup(self):
        with patch.object(self.store, 'find_dialogs_by_username') as lookup:
            await self.click('GROK')
            await self.click('ENTER_USERNAME')
            await self.click('BACK')
            await self.send('@SyntheticUser')
            lookup.assert_not_called()
            await self.click('GROK')
            await self.click('ENTER_USERNAME')
            self.clock += 601
            await self.send('@SyntheticUser')
            lookup.assert_not_called()
            await self.click('GROK')
            await self.click('ENTER_USERNAME')
            await self.send('@SyntheticUser', user=303, chat=303)
            lookup.assert_not_called()

    async def test_incoming_and_summary_between_choice_and_confirm_do_not_cancel_style(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE')
        selected_revision = self.state().control_revision
        self.assertTrue(self.store.remember(self.key, 77, 'human', 'Synthetic new incoming'))
        self.assertTrue(self.store.commit_summary(self.snapshot(), 'Synthetic updated summary'))
        self.assertEqual(self.snapshot().control_revision, selected_revision)
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'aggressive')
        self.assertIn('ВКЛЮЧЁН — Агрессия', self.texts()[-1])
        self.assertIn('20:00', self.texts()[-1])

    async def test_intervening_control_change_still_rejects_grok_confirmation(self):
        await self.select(grok=True)
        await self.click('MOCK')
        snapshot = self.snapshot()
        self.assertTrue(self.store.mutate_dialog(self.key, memory.OwnerCommand(999, 101, 101, 900),
            expected_control_revision=snapshot.control_revision,
            expected_global_revision=snapshot.global_revision, context_text='Synthetic later setting'))
        self.next_id = 901
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertIsNone(self.state().pending_style)
        self.assertIn('Ничего не изменено', self.texts()[-1])

    async def test_memory_clear_keeps_data_cas_even_when_control_revision_is_current(self):
        self.assertTrue(self.store.remember(self.key, 71, 'human', 'Synthetic before confirmation'))
        await self.select()
        await self.click('CLEAR_MEMORY')
        control_revision = self.state().control_revision
        self.assertTrue(self.store.remember(self.key, 72, 'human', 'Synthetic after confirmation'))
        self.assertEqual(self.snapshot().control_revision, control_revision)
        await self.click('CONFIRM_MEMORY')
        self.assertEqual([row.message_id for row in self.snapshot().recent], [71, 72])
        self.assertIn('Ничего не изменено', self.texts()[-1])

    async def test_both_references_set_show_cancel_clear_and_remain_separate(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS owner_context(owner_id INTEGER PRIMARY KEY, context_text TEXT NOT NULL)')
            db.execute('INSERT OR REPLACE INTO owner_context VALUES(101, ?)', ('Synthetic private ask-only',))
        for personal, value in ((False, 'Synthetic general reference'), (True, 'Synthetic person reference')):
            await self.open_reference(personal)
            self.assertTrue({menu['SHOW'], menu['EDIT'], menu['CLEAR_BUSINESS_CONTEXT']} <= self.latest_buttons())
            self.assertIn('ответах', self.texts()[-1])
            await self.click('EDIT')
            number = await self.send(value)
            self.assertEqual(self.reference(personal), value)
            self.assertNotIn(number, [call.kwargs['message_id'] for call in self.app.bot.delete_message.await_args_list])
            await self.click('SHOW')
            self.assertIn(value, self.texts()[-1])
            self.assertIn('не ответит без справки', self.texts()[-1])
            await self.click('EDIT')
            await self.click('BACK')
            await self.send('Synthetic cancelled replacement')
            self.assertEqual(self.reference(personal), value)
            await self.open_reference(personal)
            await self.click('CLEAR_BUSINESS_CONTEXT')
            await self.click('BACK')
            self.assertEqual(self.reference(personal), value)
        await self.open_reference(True)
        await self.click('CLEAR_BUSINESS_CONTEXT')
        await self.click('CONFIRM_BUSINESS_CONTEXT')
        self.assertEqual(self.snapshot().dialog_context, '')
        self.assertEqual(self.store.get_options(101).general_context, 'Synthetic general reference')
        self.assertEqual(self.store.snapshot(self.other_key).dialog_context, '')
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT context_text FROM owner_context WHERE owner_id=101').fetchone()[0],
                             'Synthetic private ask-only')
        await self.open_reference(False)
        await self.click('CLEAR_BUSINESS_CONTEXT')
        await self.click('CONFIRM_BUSINESS_CONTEXT')
        self.assertEqual(self.store.get_options(101).general_context, '')
        self.endpoint.assert_not_awaited()

    async def test_reference_800_boundary_invalid_input_and_expiry_do_not_write(self):
        for personal in (False, True):
            await self.open_reference(personal)
            await self.click('EDIT')
            await self.send('С' * 800)
            self.assertEqual(self.reference(personal), 'С' * 800)
            await self.click('EDIT')
            await self.send('С' * 801)
            self.assertEqual(self.reference(personal), 'С' * 800)
            self.assertTrue(self.state().mode.startswith('await_'))
            await self.send('   ')
            self.assertEqual(self.reference(personal), 'С' * 800)
            self.clock += 601
            await self.send('Synthetic expired replacement')
            self.assertEqual(self.reference(personal), 'С' * 800)

    async def test_person_reference_survives_incoming_but_rejects_stale_setting(self):
        await self.open_reference(True)
        await self.click('EDIT')
        self.store.remember(self.key, 77, 'human', 'Synthetic new incoming')
        await self.send('Synthetic reference admitted despite incoming')
        self.assertEqual(self.snapshot().dialog_context, 'Synthetic reference admitted despite incoming')
        await self.click('EDIT')
        snapshot = self.snapshot()
        self.assertTrue(self.store.mutate_dialog(self.key, memory.OwnerCommand(999, 101, 101, 900),
            expected_control_revision=snapshot.control_revision,
            expected_global_revision=snapshot.global_revision, context_text='Synthetic newer setting'))
        self.next_id = 901
        await self.send('Synthetic stale replacement')
        self.assertEqual(self.snapshot().dialog_context, 'Synthetic newer setting')
        self.assertIn('Ничего не изменено', self.texts()[-1])

    async def test_reference_changes_show_actual_grok_style_without_renewal(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        await self.click('CONFIRM_STYLE')
        expires = self.snapshot().grok_expires_at
        self.wall_clock += 90
        await self.open_reference(True)
        await self.click('EDIT')
        await self.send('Synthetic reference for person')
        self.assertEqual(self.snapshot().grok_expires_at, expires)
        self.assertIn('Агрессия+насмешка', self.texts()[-1])
        self.assertIn('18:30', self.texts()[-1])
        await self.click('CLEAR_BUSINESS_CONTEXT')
        await self.click('CONFIRM_BUSINESS_CONTEXT')
        self.assertEqual(self.snapshot().grok_expires_at, expires)
        self.assertIn('18:30', self.texts()[-1])

    async def test_new_reserved_buttons_do_not_become_paid_owner_text(self):
        for name in ('ENTER_USERNAME', 'BUSINESS_CONTEXT', 'DIALOG_CONTEXT',
                     'CLEAR_BUSINESS_CONTEXT', 'CONFIRM_BUSINESS_CONTEXT'):
            await self.click('AI')
            await self.click(name)
        self.endpoint.assert_not_awaited()

    async def test_context_keyboard_carrier_remains_until_next_navigation(self):
        await self.open_reference(False)
        current = self.sent_id
        self.assertIn(current, self.app.bot_data[menu['ui'].MENU_DISPLAY_KEY].message_ids)
        self.assertNotIn(current, [call.kwargs['message_id'] for call in self.app.bot.delete_message.await_args_list])
        await self.click('EDIT')
        self.assertIn(current, [call.kwargs['message_id'] for call in self.app.bot.delete_message.await_args_list])
        self.assertIn(self.sent_id, self.app.bot_data[menu['ui'].MENU_DISPLAY_KEY].message_ids)

    async def test_grok_button_in_person_card_and_reference_keeps_selected_person(self):
        await self.select()
        await self.click('GROK')
        self.assertEqual((self.state().mode, self.state().dialog_key), ('grok', ('connection-a', 202)))
        await self.click('DIALOG_CONTEXT')
        self.assertEqual(self.state().mode, 'dialog_context')
        await self.click('GROK')
        self.assertEqual((self.state().mode, self.state().dialog_key), ('grok', ('connection-a', 202)))
        await self.click('MOCK')
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'mock')
        self.assertEqual(self.store.snapshot(self.other_key).style, 'normal')
        await self.click('HOME')
        await self.click('GROK')
        self.assertEqual(self.state().mode, 'grok_dialogs')


if __name__ == '__main__':
    unittest.main()
