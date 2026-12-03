"""Real menu dispatch with synthetic Telegram receipts and denied external I/O."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
import unittest

from telegram import Chat, Message, User
import test_owner_menu as fixture

ui = fixture.menu_globals['ui']
dialogs = fixture.menu_globals['dialog_commands']


class MenuCleanupTests(unittest.IsolatedAsyncioTestCase):
    make_application = fixture.OwnerMenuTests.make_application
    event = fixture.OwnerMenuTests.event
    emit = fixture.OwnerMenuTests.emit
    until = fixture.OwnerMenuTests.until
    rows = fixture.OwnerMenuTests.rows
    settle = fixture.OwnerMenuTests.settle
    label = fixture.OwnerMenuTests.label
    state = fixture.OwnerMenuTests.state
    send = fixture.OwnerMenuTests.send
    click = fixture.OwnerMenuTests.click
    saved = fixture.OwnerMenuTests.saved
    texts = fixture.OwnerMenuTests.texts
    enter_context_edit = fixture.OwnerMenuTests.enter_context_edit

    async def asyncSetUp(self):
        await fixture.OwnerMenuTests.asyncSetUp(self)
        self.receipts = []
        self.app.bot.delete_message = AsyncMock(return_value=True)
        self.app.bot.send_message.side_effect = self.receipt

    async def receipt(self, **kwargs):
        message = Message(1000 + len(self.receipts), datetime.now(timezone.utc),
                          Chat(kwargs['chat_id'], 'private'),
                          from_user=User(999, 'Synthetic bot', is_bot=True), text=kwargs['text'])
        self.receipts.append(message)
        return message

    def deleted(self):
        return {call.kwargs['message_id'] for call in self.app.bot.delete_message.await_args_list}

    def buttons(self):
        keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
        return {button.text for row in keyboard.keyboard for button in row}

    async def test_open_close_and_navigation_remove_only_known_ui_receipts(self):
        opening = await self.click('OPEN_MENU')
        opened = self.receipts[-1].message_id
        self.assertIn(opening, self.deleted())
        self.assertNotIn(opened, self.deleted())
        settings = await self.click('SETTINGS')
        card = self.receipts[-1].message_id
        self.assertTrue({settings, opened} <= self.deleted())
        self.assertNotIn(card, self.deleted())
        await self.click('BACK')
        self.assertIn(card, self.deleted())
        closing = await self.click('COLLAPSE_MENU')
        collapsed = self.receipts[-1].message_id
        self.assertIn(closing, self.deleted())
        self.assertNotIn(collapsed, self.deleted())
        self.assertEqual(self.state().mode, 'home')
        self.assertEqual(self.app.bot_data[ui.MENU_DISPLAY_KEY].message_ids, [collapsed])
        self.assertIn(self.label('OPEN_MENU'), self.buttons())
        await self.send('/menu')
        self.assertIn(collapsed, self.deleted())
        self.assertNotIn(self.receipts[-1].message_id, self.deleted())

    async def test_start_cleans_previous_prompt_but_keeps_current_paused_keyboard(self):
        await self.enter_context_edit()
        prompt = self.receipts[-1].message_id
        fixture.storage.set_setting('auto_reply_enabled', '0')
        command = await self.send('/start')
        self.assertTrue({prompt, command} <= self.deleted())
        self.assertNotIn(self.receipts[-1].message_id, self.deleted())
        self.assertEqual(self.buttons(), {self.label('OPEN_MENU'), self.label('RESUME')})
        self.assertEqual(self.state().mode, 'home')
        self.assertEqual(fixture.storage.get_setting('notification_chat_id'), '101')
        await self.send('Не сохранять после выхода через start')
        self.assertIsNone(self.saved())
        self.endpoint.assert_not_awaited()

    async def test_collapsed_keyboard_survives_status_help_unknown_and_expired_input(self):
        await self.click('COLLAPSE_MENU')
        carrier = self.receipts[-1].message_id
        for text in ('/status', '/help', 'Unknown synthetic text'):
            await self.send(text)
            self.assertNotIn(carrier, self.deleted())
            self.assertEqual(self.app.bot_data[ui.MENU_CARRIER_KEY].message_id, carrier)
        self.clock += 601
        await self.send('Expired synthetic input')
        self.assertNotIn(carrier, self.deleted())
        await self.click('OPEN_MENU')
        replacement = self.receipts[-1].message_id
        self.assertNotEqual(carrier, replacement)
        self.assertIn(carrier, self.deleted())
        self.assertNotIn(replacement, self.deleted())

    async def test_failed_keyboard_replacement_keeps_last_working_carrier(self):
        await self.click('COLLAPSE_MENU')
        carrier = self.receipts[-1].message_id
        self.app.bot.send_message.side_effect = RuntimeError('Synthetic send failure')
        await self.click('OPEN_MENU')
        self.assertNotIn(carrier, self.deleted())
        self.assertEqual(self.app.bot_data[ui.MENU_CARRIER_KEY].message_id, carrier)
        self.app.bot.send_message.side_effect = self.receipt
        await self.click('OPEN_MENU')
        self.assertIn(carrier, self.deleted())
        self.assertNotIn(self.receipts[-1].message_id, self.deleted())

    async def test_inline_miniapp_keeps_keyboard_and_only_uses_configured_https(self):
        with patch.dict('os.environ', {'SECRETARY_MINIAPP_URL': ''}):
            self.assertNotIn(ui.BUTTON_MINIAPP, {button.text for row in ui.main_keyboard().keyboard for button in row})
        for bad in ('http://example.com', 'https://user:password@example.com/',
                    'https://localhost/', 'https://example.com/?token=synthetic'):
            with patch.dict('os.environ', {'SECRETARY_MINIAPP_URL': bad}):
                self.assertIsNone(ui.miniapp_launch_keyboard())
        with patch.dict('os.environ', {'SECRETARY_MINIAPP_URL': 'https://app.example.com/secretary'}):
            await self.click('OPEN_MENU')
            carrier = self.receipts[-1].message_id
            await self.click('MINIAPP')
            keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
            self.assertEqual(keyboard.inline_keyboard[0][0].web_app.url, 'https://app.example.com/secretary')
            self.assertNotIn(carrier, self.deleted())
            self.assertEqual(self.state().mode, 'home')

    async def test_input_prompt_and_shown_context_disappear_but_input_and_task_result_remain(self):
        await self.enter_context_edit()
        prompt = self.receipts[-1].message_id
        text_id = await self.send('Исключительно синтетическая справка для проверки.')
        self.assertIn(prompt, self.deleted())
        self.assertNotIn(text_id, self.deleted())
        await self.click('SHOW')
        context = [message.message_id for message in self.receipts if message.text.startswith('Контекст владельца:')]
        self.assertTrue(context)
        await self.click('BACK')
        self.assertTrue(set(context) <= self.deleted())
        await self.click('AI')
        task_id = await self.send('Составь учебный план без личных данных.')
        answers = [message.message_id for message in self.receipts if 'Ответ <b>обычным текстом</b>' in message.text]
        self.assertTrue(answers)
        await self.click('COLLAPSE_MENU')
        self.assertFalse({text_id, task_id, *answers} & self.deleted())
        self.assertEqual(self.saved(), 'Исключительно синтетическая справка для проверки.')

    async def test_late_context_part_is_removed_and_later_parts_are_not_sent(self):
        await self.send('/context set ' + '😀' * 3000)
        await self.click('CONTEXT')
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(**kwargs):
            if kwargs['text'].startswith('Контекст владельца:'):
                entered.set()
                await release.wait()
            return await self.receipt(**kwargs)
        self.app.bot.send_message.side_effect = delayed
        await self.click('SHOW', settle=False)
        await asyncio.wait_for(entered.wait(), 1)
        await self.click('COLLAPSE_MENU', settle=False)
        release.set()
        await self.settle()
        parts = [message for message in self.receipts if message.text.startswith('Контекст владельца:')]
        self.assertEqual(len(parts), 1)
        self.assertIn(parts[0].message_id, self.deleted())
        self.endpoint.assert_not_awaited()

    async def test_foreign_edited_business_and_stale_updates_cannot_delete_owner_ui(self):
        await self.click('CONTEXT', 40)
        current = self.state()
        self.app.bot.delete_message.reset_mock()
        for changes in (dict(user=202, chat=202), dict(chat=-1, chat_type='group'),
                        dict(sender_bot=True), dict(kind='edited_message'), dict(kind='business_message')):
            await self.click('BACK', **changes)
        await self.click('BACK', 39)
        self.app.bot.delete_message.assert_not_awaited()
        self.assertIs(self.state(), current)

    async def test_owner_change_during_deletion_stops_further_deletes_and_new_screen(self):
        await self.click('CONTEXT')
        self.app.bot.delete_message.reset_mock()
        self.app.bot.send_message.reset_mock()
        async def replace_owner(**kwargs):
            fixture.storage.set_setting('owner_user_id', 202)
        self.app.bot.delete_message.side_effect = replace_owner
        await self.click('BACK')
        self.app.bot.delete_message.assert_awaited_once()
        self.app.bot.send_message.assert_not_awaited()

    async def test_delayed_command_callback_cannot_erase_or_replace_newer_screen(self):
        await self.click('CONTEXT', 40)
        await self.click('AI', 41)
        current = self.app.bot_data[ui.MENU_DISPLAY_KEY]
        self.app.bot.delete_message.reset_mock()
        self.app.bot.send_message.reset_mock()
        context = SimpleNamespace(application=self.app, bot=self.app.bot)
        self.assertFalse(await ui.menu_reply(self.event(40, '/help'), context, 'Late synthetic UI'))
        self.assertIs(self.app.bot_data[ui.MENU_DISPLAY_KEY], current)
        self.app.bot.delete_message.assert_not_awaited()
        self.app.bot.send_message.assert_not_awaited()

    async def test_delete_failure_and_timeout_do_not_keep_pending_input_or_retry(self):
        await self.enter_context_edit()
        self.app.bot.delete_message.side_effect = RuntimeError('Synthetic private failure')
        await self.click('BACK')
        self.assertEqual(self.state().mode, 'context')
        await self.send('Не сохранять после Назад')
        self.assertIsNone(self.saved())
        await self.click('AI')
        self.app.bot.delete_message.reset_mock()
        async def never(**kwargs):
            await asyncio.Event().wait()
        self.app.bot.delete_message.side_effect = never
        with patch.object(ui, 'MENU_DELETE_SECONDS', .01):
            await asyncio.wait_for(self.click('BACK'), .5)
        self.assertEqual(self.state().mode, 'home')
        ids = [call.kwargs['message_id'] for call in self.app.bot.delete_message.await_args_list]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertFalse(any('Synthetic private failure' in message.text for message in self.receipts))
        self.endpoint.assert_not_awaited()

    async def test_pause_applies_before_slow_ui_cleanup_and_all_keyboards_show_current_control(self):
        await self.click('AI')
        runtime = self.app.bot_data['business_runtime']
        invalidated = Mock()
        entered, release = asyncio.Event(), asyncio.Event()
        observations = []
        async def observe_pause(**kwargs):
            observations.append((fixture.storage.get_setting('auto_reply_enabled'),
                                 invalidated.call_count, invalidated.call_args))
            entered.set()
            await release.wait()
        self.app.bot.delete_message.side_effect = observe_pause
        with patch.dict('sys.modules', {'owner_commands': fixture.commands, 'ui': ui}), \
                patch.object(runtime, 'reply_control_changed', invalidated, create=True):
            pause = asyncio.create_task(self.click('PAUSE'))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertFalse(pause.done())
                self.assertEqual(fixture.storage.get_setting('auto_reply_enabled'), '0')
                invalidated.assert_called_once_with(101)
            finally:
                release.set()
                await pause
            # Assert outside delete_message: the UI deliberately swallows all
            # deletion failures, including AssertionError in a fake callback.
            self.assertTrue(observations)
            for enabled, count, args in observations:
                self.assertEqual(enabled, '0')
                self.assertEqual(count, 1)
                self.assertEqual(args.args, (101,))
            self.assertEqual(self.state().mode, 'home')
            self.assertIn(self.label('RESUME'), self.buttons())
            self.assertNotIn(self.label('PAUSE'), self.buttons())
            for action in ('COLLAPSE_MENU', 'CONTEXT', 'EDIT'):
                await self.click(action)
                self.assertIn(self.label('RESUME'), self.buttons())
                self.assertNotIn(self.label('CANCEL'), self.buttons())
            self.app.bot.delete_message.side_effect = None
            await self.click('RESUME')
            self.assertEqual(fixture.storage.get_setting('auto_reply_enabled'), '1')
            self.assertIn(self.label('PAUSE'), self.buttons())
        await self.send('Не выполнять старое ожидание после паузы')
        self.endpoint.assert_not_awaited()

    async def test_active_grok_card_routes_only_to_stop_and_back_to_active_list(self):
        key = ('connection-a', 222)
        async def action(update, context, name, **kwargs):
            if name == 'grok_active_list':
                return dialogs.ControlPage('grok_active_dialogs', 'Active list', choices=(('Диалог 1', key),))
            if name in {'grok_active', 'stop_grok'}:
                return dialogs.ControlPage('grok_active', 'Active card', key=key, revision=1)
            return dialogs.ControlPage('grok_dialogs', 'Grok list')
        callback = AsyncMock(side_effect=action)
        with patch.object(dialogs, 'perform_dialog_action', callback):
            await self.click('ACTIVE_GROK')
            await self.send('Диалог 1')
            await self.click('DISABLE_STYLE')
            await self.click('BACK')
            await self.click('BACK')
        self.assertEqual([call.args[2] for call in callback.await_args_list],
                         ['grok_active_list', 'grok_active', 'stop_grok', 'grok_active_list', 'grok_list'])
        self.assertEqual(callback.await_args_list[2].kwargs['value'], None)


if __name__ == '__main__':
    unittest.main()
