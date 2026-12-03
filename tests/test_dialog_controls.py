"""Actual private-owner menu dispatch, real temporary dialog store, no network."""
import asyncio
from contextlib import contextmanager
import io
import inspect
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_owner_integration as fixture


menu = fixture.main.register_menu_handler.__globals__
controls = menu['dialog_commands']
memory = controls.dialog_memory


class DialogControlTests(unittest.IsolatedAsyncioTestCase):
    event = fixture.OwnerDispatchTests.event
    emit = fixture.OwnerDispatchTests.emit
    until = fixture.OwnerDispatchTests.until

    async def asyncSetUp(self):
        self.next_id = 10
        self.clock = 1000.0
        self.wall_clock = 1800000000.0
        self.grok_available = True
        wall_clock = patch.object(controls.time, 'time', lambda: self.wall_clock)
        wall_clock.start()
        self.addCleanup(wall_clock.stop)
        clock = patch.dict(menu, {'monotonic': lambda: self.clock})
        clock.start()
        self.addCleanup(clock.stop)
        dns = patch('socket.getaddrinfo', side_effect=AssertionError('DNS disabled in offline tests'))
        dns.start()
        self.addCleanup(dns.stop)
        # main is captured under the existing fixture's temporary sys.modules
        # scope; bind the store to that same synthetic storage for combined runs.
        binding = patch.object(memory, 'storage', fixture.storage)
        binding.start()
        self.addCleanup(binding.stop)
        control_binding = patch.object(menu['ui'].secretary_control, 'storage', fixture.storage)
        control_binding.start()
        self.addCleanup(control_binding.stop)
        await fixture.OwnerDispatchTests.asyncSetUp(self)
        self.store = memory.DialogStore()
        self.app.bot_data['dialog_store'] = self.store
        self.key = memory.DialogKey(101, 'connection-a', 202)
        self.other_key = memory.DialogKey(101, 'connection-a', 303)
        self.store.ensure_dialog(self.key, 'Synthetic <human>')
        self.store.ensure_dialog(self.other_key, 'Other synthetic human')
        self.app.bot.get_business_connection.return_value.user.is_bot = False
        self.app.bot.send_document = AsyncMock()

    async def make_application(self):
        app = await fixture.OwnerDispatchTests.make_application(self)
        fixture.main.register_menu_handler(app, start=fixture.main.start,
                                           testnotify=fixture.main.testnotify,
                                           summary=fixture.main.manual_summary,
                                           grok_ready=lambda: self.grok_available)
        return app

    async def send(self, text, number=None, **changes):
        number = self.next_id if number is None else number
        self.next_id = max(self.next_id, number + 1)
        await self.emit(self.event(number, text, **changes))
        return number

    async def click(self, name, **changes):
        return await self.send(menu[name], **changes)

    async def finish_export(self):
        work = self.app.bot_data.get(controls.EXPORT_KEY)
        if work is not None:
            try:
                await asyncio.wait_for(asyncio.shield(work.task), 8)
            except asyncio.CancelledError:
                pass
        await asyncio.sleep(0)

    def snapshot(self):
        return self.store.snapshot(self.key)

    async def select(self, *, grok=False):
        if grok:
            await self.click('HOME')  # Grok inside a card now keeps that person selected.
        await self.click('GROK' if grok else 'DIALOGS')
        state = self.app.bot_data[menu['STATE_KEY']]
        choice = next(label for label, key in state.choices if key == ('connection-a', 202))
        await self.send(choice)

    def texts(self):
        return [call.kwargs.get('text', '') for call in self.app.bot.send_message.await_args_list]

    async def test_main_buttons_and_unknown_text_make_no_provider_request(self):
        await self.send('Главное меню')
        keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
        labels = {button.text for row in keyboard.keyboard for button in row}
        self.assertEqual(labels, {menu[name] for name in
                         ('AI', 'CONTEXT', 'SUMMARIES', 'NOTIFICATIONS', 'STATUS', 'HELP', 'DIALOGS', 'SETTINGS', 'GROK', 'CALENDAR', 'MAIL', 'COLLAPSE_MENU', 'PAUSE')} | {menu['ui'].BUTTON_CONTACTS,menu['ui'].BUTTON_DRAFTS})
        await self.click('COLLAPSE_MENU')
        await self.click('OPEN_MENU')
        await self.send('Диалог 1')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'home')
        self.endpoint.assert_not_awaited()

    async def test_stale_dialog_choice_never_becomes_paid_owner_text(self):
        for number in range(1, 9):
            await self.click('AI')
            await self.send(f'Диалог {number}')
            await fixture.OwnerDispatchTests.settle(self)
            self.endpoint.assert_not_awaited()
            self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'home')

    async def test_only_known_chosen_dialog_model_changes_original_id(self):
        await self.select()
        await self.click('MODEL')
        number = await self.click('SOL')
        self.assertEqual(self.snapshot().mode, 'sol')
        self.assertEqual(self.store.snapshot(self.other_key).mode, 'auto')
        with fixture.closing(fixture.sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT message_id FROM dialog_commands').fetchone()[0], number)
        self.endpoint.assert_not_awaited()

    async def test_global_model_changes_only_business_options(self):
        await self.click('SETTINGS')
        await self.click('GLOBAL_MODEL')
        await self.click('LUNA')
        self.assertEqual(self.store.get_options(101).mode, 'luna')
        self.assertIsNone(fixture.owner_commands.policy_from_environment().complex_model)
        self.endpoint.assert_not_awaited()

    async def test_runtime_hook_only_after_successful_mutation_before_ui_send(self):
        runtime = self.app.bot_data['business_runtime']
        observed = []
        async def sent(**kwargs):
            if 'Изменение сохранено' in kwargs.get('text', ''):
                self.assertEqual(observed[-1], (101, 'connection-a', 202))
        self.app.bot.send_message.side_effect = sent
        with patch.object(runtime, 'dialog_changed', side_effect=lambda *args: observed.append(args)):
            await self.select()
            await self.click('MODEL')
            number = await self.click('SOL')
            self.assertEqual(observed, [(101, 'connection-a', 202)])
            await self.send(menu['LUNA'], number=number)
            self.assertEqual(len(observed), 1)
            await self.click('MODEL')
            with patch.object(self.store, 'mutate_dialog', return_value=False):
                await self.click('LUNA')
            self.assertEqual(len(observed), 1)
            await self.click('SETTINGS')
            await self.click('GLOBAL_MODEL')
            await self.click('LUNA')
            self.assertEqual(observed[-1], (101,))

    async def test_style_default_off_confirmation_cancel_and_enable(self):
        self.assertEqual(self.snapshot().style, 'normal')
        await self.select(grok=True)
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'grok')
        self.assertIn('Статус: ВЫКЛЮЧЕН', self.texts()[-1])
        await self.click('AGGRESSIVE_MOCK')
        self.assertEqual(self.snapshot().style, 'normal')
        await self.click('CANCEL')
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        number = await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'aggressive_mock')
        self.assertIn('Статус: ВКЛЮЧЁН', self.texts()[-1])
        with fixture.closing(fixture.sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute('SELECT message_id FROM dialog_commands').fetchone()[0], number)
        self.assertEqual(self.store.snapshot(self.other_key).style, 'normal')
        self.assertEqual(self.store.get_options(101).style, 'normal')
        await self.click('DISABLE_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertIn('Статус: ВЫКЛЮЧЕН', self.texts()[-1])
        self.endpoint.assert_not_awaited()

    async def test_three_modes_each_require_fresh_confirmation_and_start_twenty_minutes(self):
        for name, expected in [('MOCK', 'mock'), ('AGGRESSIVE', 'aggressive'),
                               ('AGGRESSIVE_MOCK', 'aggressive_mock')]:
            await self.select(grok=True)
            keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
            labels = {button.text for row in keyboard.keyboard for button in row}
            self.assertTrue({menu['MOCK'], menu['AGGRESSIVE'], menu['AGGRESSIVE_MOCK'],
                             menu['DISABLE_STYLE']} <= labels)
            before = self.snapshot()
            await self.click(name)
            self.assertEqual(self.snapshot(), before)
            self.assertEqual(self.app.bot_data[menu['STATE_KEY']].pending_style, expected)
            self.assertIn(menu[name], self.texts()[-1])
            self.wall_clock += 17
            await self.click('CONFIRM_STYLE')
            active = self.snapshot()
            self.assertEqual(active.style, expected)
            self.assertEqual(active.grok_expires_at, self.wall_clock + 1200)
            self.assertIn('Осталось: 20:00', self.texts()[-1])
            self.assertIsNone(self.app.bot_data[menu['STATE_KEY']].pending_style)
            self.assertEqual(self.store.snapshot(self.other_key).style, 'normal')
            self.endpoint.assert_not_awaited()

    async def test_readiness_absent_false_exception_and_nonboolean_block_before_confirmation(self):
        def failed():
            raise RuntimeError('synthetic private configuration detail')
        for callback in (None, lambda: False, failed, lambda: 1):
            self.app.bot_data[controls.GROK_READY_KEY] = callback
            before = self.snapshot()
            with patch.object(self.store, 'mutate_dialog', side_effect=AssertionError('No mutation')):
                await self.select(grok=True)
                await self.click('MOCK')
                self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'grok')
                self.assertIn('Grok пока не подключён', self.texts()[-1])
                await self.click('CONFIRM_STYLE')
            self.assertEqual(self.snapshot(), before)
            self.assertNotIn('synthetic private', '\n'.join(self.texts()))
        self.endpoint.assert_not_awaited()

    async def test_readiness_lost_at_confirmation_consumes_it_without_renewal(self):
        await self.select(grok=True)
        await self.click('MOCK')
        self.grok_available = False
        before = self.snapshot()
        with patch.object(self.store, 'mutate_dialog', side_effect=AssertionError('No mutation')):
            await self.click('CONFIRM_STYLE')
        self.assertIsNone(self.app.bot_data[menu['STATE_KEY']].pending_style)
        self.assertIn('Grok пока не подключён', self.texts()[-1])
        self.grok_available = True
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot(), before)
        self.endpoint.assert_not_awaited()

    async def test_owner_change_in_readiness_is_rechecked_before_mutation(self):
        await self.select(grok=True)
        await self.click('MOCK')
        def changed():
            fixture.storage.set_setting('owner_user_id', 404)
            return True
        self.app.bot_data[controls.GROK_READY_KEY] = changed
        before = self.snapshot()
        with patch.object(self.store, 'mutate_dialog', side_effect=AssertionError('No mutation')):
            await self.click('CONFIRM_STYLE')
        fixture.storage.set_setting('owner_user_id', 101)
        self.assertEqual(self.snapshot(), before)

    async def test_disable_works_without_connected_grok_and_clears_expiry(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE')
        await self.click('CONFIRM_STYLE')
        self.assertGreater(self.snapshot().grok_expires_at, self.wall_clock)
        self.app.bot_data.pop(controls.GROK_READY_KEY)
        await self.click('DISABLE_STYLE')
        self.assertEqual((self.snapshot().style, self.snapshot().grok_expires_at), ('normal', 0))
        self.assertIn('ВЫКЛЮЧЕН', self.texts()[-1])
        self.endpoint.assert_not_awaited()

    async def test_browsing_countdown_and_expired_confirmation_never_renew(self):
        await self.select(grok=True)
        await self.click('MOCK')
        confirmed_id = await self.click('CONFIRM_STYLE')
        active = self.snapshot()
        self.wall_clock += 65
        await self.select(grok=True)
        self.assertIn('Осталось: 18:55', self.texts()[-1])
        self.assertEqual(self.snapshot().grok_expires_at, active.grok_expires_at)
        self.assertEqual(self.snapshot().revision, active.revision)
        self.wall_clock = active.grok_expires_at
        await self.select(grok=True)
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertIn('Время режима истекло', self.texts()[-1])
        for number in (confirmed_id, self.next_id, self.next_id + 5):
            await self.send(menu['CONFIRM_STYLE'], number=number)
        self.assertEqual((self.snapshot().revision, self.snapshot().grok_expires_at),
                         (active.revision, active.grok_expires_at))
        self.endpoint.assert_not_awaited()

    async def test_same_mode_can_only_renew_after_new_choice_and_confirmation(self):
        await self.select(grok=True)
        await self.click('MOCK')
        await self.click('CONFIRM_STYLE')
        first = self.snapshot()
        self.wall_clock += 100
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().grok_expires_at, first.grok_expires_at)
        await self.select(grok=True)
        await self.click('MOCK')
        self.assertEqual(self.snapshot().grok_expires_at, first.grok_expires_at)
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().grok_expires_at, self.wall_clock + 1200)
        self.assertEqual(self.snapshot().revision, first.revision + 1)

    async def test_forbidden_messages_do_not_check_readiness(self):
        self.app.bot_data[controls.GROK_READY_KEY] = Mock(side_effect=AssertionError('Unauthorized read'))
        for changes in ({'user': 303, 'chat': 303}, {'chat_type': 'group'},
                        {'sender_bot': True}, {'kind': 'edited_message'}):
            await self.send(menu['GROK'], **changes)
        self.app.bot_data[controls.GROK_READY_KEY].assert_not_called()
        self.endpoint.assert_not_awaited()

    async def test_stale_confirmation_fails_cas_after_global_change(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        current = self.store.get_options(101)
        self.assertTrue(self.store.mutate_options(memory.OwnerCommand(999, 101, 101, 900),
                                                  expected_revision=current.revision, mode='sol'))
        self.next_id = 901  # Fresh command ID: refusal must come from stale CAS, not the watermark.
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        self.assertEqual(self.store.get_options(101).mode, 'sol')

    async def test_standard_dialog_has_route_to_grok_but_no_style_toggle(self):
        await self.select()
        keyboard = self.app.bot.send_message.await_args.kwargs['reply_markup']
        visible = {button.text for row in keyboard.keyboard for button in row}
        self.assertIn(menu['GROK'], visible)
        self.assertNotIn(menu['AGGRESSIVE_MOCK'], visible)
        self.assertNotIn(menu['DISABLE_STYLE'], visible)
        await self.click('AGGRESSIVE_MOCK')  # A stale toggle cannot apply from the ordinary card.
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        await self.click('GROK')
        state = self.app.bot_data[menu['STATE_KEY']]
        self.assertEqual(state.mode, 'grok_dialogs')
        self.assertEqual(len(state.choices), 2)
        self.assertIn('ВЫКЛЮЧЕН', self.texts()[-1])
        self.endpoint.assert_not_awaited()

    async def test_grok_preserves_exclusion_model_pause_and_normal_dialog_delay(self):
        await self.select()
        await self.click('MODEL')
        await self.click('SOL')
        await self.click('EXCLUDE')
        before = self.snapshot()
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        await self.click('CONFIRM_STYLE')
        after = self.snapshot()
        self.assertEqual((after.style, after.mode, after.excluded), ('aggressive_mock', 'sol', True))
        self.assertEqual((after.delay_seconds, after.owner_pause_seconds),
                         (before.delay_seconds, before.owner_pause_seconds))
        self.assertEqual((after.delay_seconds, after.owner_pause_seconds), (6, 900))
        self.assertEqual(self.store.snapshot(self.other_key).style, 'normal')
        self.assertIn('Нет искусственной задержки в 6 секунд', self.texts()[-1])
        self.assertIn('AI и сеть всё равно занимают время', self.texts()[-1])
        self.assertIn('Пауза владельца 15 минут', self.texts()[-1])
        self.assertIn('исключён', self.texts()[-1])
        self.endpoint.assert_not_awaited()

    async def test_grok_back_home_ttl_and_owner_change_cancel_confirmation(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        await self.click('BACK')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'grok')
        await self.click('BACK')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'grok_dialogs')
        await self.click('BACK')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'home')
        for action in ('HOME', 'CANCEL', 'DIALOGS'):
            await self.select(grok=True)
            await self.click('AGGRESSIVE_MOCK')
            await self.click(action)
            await self.click('CONFIRM_STYLE')
            self.assertEqual(self.snapshot().style, 'normal')
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        self.clock += 601
        await self.click('CONFIRM_STYLE')
        self.assertEqual(self.snapshot().style, 'normal')
        await self.select(grok=True)
        await self.click('AGGRESSIVE_MOCK')
        fixture.storage.set_setting('owner_user_id', 404)
        with patch.object(self.store, 'mutate_dialog', side_effect=AssertionError('Unauthorized mutation')):
            await self.click('CONFIRM_STYLE')
            await self.click('CONFIRM_STYLE', user=404, chat=404)
        fixture.storage.set_setting('owner_user_id', 101)
        self.assertEqual(self.snapshot().style, 'normal')
        self.endpoint.assert_not_awaited()

    async def test_new_and_legacy_grok_buttons_never_become_owner_ai_input(self):
        for label in (menu['GROK'], menu['MOCK'], menu['AGGRESSIVE'], menu['AGGRESSIVE_MOCK'],
                      menu['ENABLE_STYLE'], menu['DISABLE_STYLE'], menu['CONFIRM_STYLE'],
                      'Грок: агрессивный', 'Выключить режим Грок', 'Да, включить для этого диалога'):
            await self.click('AI')
            await self.send(label)
            await fixture.OwnerDispatchTests.settle(self)
            self.endpoint.assert_not_awaited()
            self.assertEqual(self.snapshot().style, 'normal')

    async def test_grok_pagination_stays_in_dedicated_section_and_respects_selected_key(self):
        for number in range(10):
            self.store.ensure_dialog(memory.DialogKey(101, 'connection-a', 400 + number), 'Synthetic ' + str(number))
        await self.click('GROK')
        self.assertEqual(len(self.app.bot_data[menu['STATE_KEY']].choices), 8)
        await self.click('NEXT')
        state = self.app.bot_data[menu['STATE_KEY']]
        self.assertEqual((state.mode, state.offset, len(state.choices)), ('grok_dialogs', 8, 4))
        label, pair = next(item for item in state.choices if item[1] != ('connection-a', 202))
        await self.send(label)
        await self.click('AGGRESSIVE_MOCK')
        number = await self.click('CONFIRM_STYLE')
        key = memory.DialogKey(101, *pair)
        self.assertEqual(self.store.snapshot(key).style, 'aggressive_mock')
        revision = self.store.snapshot(key).revision
        await self.send(menu['DISABLE_STYLE'], number=number)
        self.assertEqual(self.store.snapshot(key).revision, revision)
        self.assertEqual(self.snapshot().style, 'normal')
        await self.click('BACK')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].mode, 'grok_dialogs')
        self.endpoint.assert_not_awaited()

    async def test_exclude_is_per_dialog_and_model_is_preserved(self):
        await self.select()
        await self.click('MODEL')
        await self.click('SOL')
        await self.click('EXCLUDE')
        self.assertTrue(self.snapshot().excluded)
        self.assertFalse(self.store.snapshot(self.other_key).excluded)
        self.assertEqual(self.snapshot().mode, 'sol')
        await self.click('INCLUDE')
        self.assertFalse(self.snapshot().excluded)

    async def test_memory_clear_needs_confirmation_preserves_other_dialog(self):
        self.store.remember(self.key, 1, 'human', 'First synthetic memory')
        self.store.remember(self.other_key, 1, 'human', 'Other synthetic memory')
        await self.select()
        await self.click('MEMORY')
        self.assertIn('First synthetic memory', self.texts()[-1])
        await self.click('CLEAR_MEMORY')
        self.assertTrue(self.snapshot().recent)
        await self.click('CONFIRM_MEMORY')
        self.assertFalse(self.snapshot().recent)
        self.assertTrue(self.store.snapshot(self.other_key).recent)
        request = fixture.owner_module.OwnerRequest(999, 101, 101, 1, '')
        self.assertIsNone(fixture.owner_commands.load_owner_context(request))

    async def test_stale_duplicate_and_expired_buttons_cannot_mutate(self):
        await self.select()
        await self.click('MODEL')
        number = await self.click('LUNA')
        revision = self.snapshot().revision
        await self.send(menu['SOL'], number=number)
        self.assertEqual(self.snapshot().revision, revision)
        await self.click('MODEL')
        self.clock += 601
        await self.click('SOL')
        self.assertEqual(self.snapshot().mode, 'luna')

    async def test_outsider_business_edit_and_bot_do_not_read_store_or_change_selection(self):
        await self.select()
        saved = self.app.bot_data[menu['STATE_KEY']]
        for changes in ({'user': 404, 'chat': 404}, {'chat_type': 'group'},
                        {'kind': 'edited_message'}, {'sender_bot': True}):
            with patch.object(self.store, 'snapshot', side_effect=AssertionError('Forbidden read')):
                await self.send(menu['MEMORY'], **changes)
        self.assertIs(self.app.bot_data[menu['STATE_KEY']], saved)
        await self.send(menu['MEMORY'], kind='business_message', chat=202)
        self.assertIs(self.app.bot_data[menu['STATE_KEY']], saved)
        self.endpoint.assert_not_awaited()

    async def test_fresh_owner_lost_during_control_gate_no_store_access(self):
        update = self.event(90, menu['SETTINGS'])
        context = SimpleNamespace(application=self.app, bot=self.app.bot)
        async def changed(_update):
            fixture.storage.set_setting('owner_user_id', 404)
            return True
        with patch.object(controls.ui, 'check_owner', side_effect=changed), \
             patch.object(self.store, 'get_options', side_effect=AssertionError('Stale read')):
            result = await controls.perform_dialog_action(update, context, 'settings')
        self.assertIsNone(result)

    async def test_list_pagination_bounded_choices_and_owner_only(self):
        for number in range(10):
            self.store.ensure_dialog(memory.DialogKey(101, 'connection-a', 400 + number), 'Synthetic ' + str(number))
        await self.click('DIALOGS')
        state = self.app.bot_data[menu['STATE_KEY']]
        self.assertEqual(len(state.choices), 8)
        await self.click('NEXT')
        state = self.app.bot_data[menu['STATE_KEY']]
        self.assertEqual((state.offset, len(state.choices)), (8, 4))
        await self.click('PREVIOUS')
        self.assertEqual(self.app.bot_data[menu['STATE_KEY']].offset, 0)

    @staticmethod
    def export_result():
        @contextmanager
        def opened():
            with io.BytesIO(b'Synthetic export') as file:
                yield file
        return SimpleNamespace(open_verified=opened)

    async def test_txt_download_uses_selected_snapshot_and_private_owner(self):
        await self.select()
        delivered = []
        async def receive(**kwargs):
            delivered.append((kwargs['chat_id'], kwargs['document'].read()))
        self.app.bot.send_document.side_effect = receive
        with patch.object(controls, 'build_dialog_export', return_value=self.export_result()) as build:
            await self.click('DOWNLOAD')
            await self.finish_export()
        self.assertEqual(build.call_args.args[0].key, self.key)
        self.assertEqual(delivered, [(101, b'Synthetic export')])
        self.endpoint.assert_not_awaited()
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)

    async def test_revoked_connection_prevents_export_build(self):
        await self.select()
        self.app.bot.get_business_connection.return_value.is_enabled = False
        with patch.object(controls, 'build_dialog_export') as build:
            await self.click('DOWNLOAD')
            await self.finish_export()
        build.assert_not_called()
        self.app.bot.send_document.assert_not_awaited()

    async def test_owner_loss_after_thread_prevents_document_delivery(self):
        await self.select()
        entered, release = Event(), Event()
        def build(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError('Synthetic export deadlock')
            return self.export_result()
        with patch.object(controls, 'build_dialog_export', side_effect=build):
            pending = asyncio.create_task(self.click('DOWNLOAD'))
            try:
                await self.until(entered.is_set)
                fixture.storage.set_setting('owner_user_id', 404)
            finally:
                release.set()
                await asyncio.wait_for(pending, 8)
                await self.finish_export()
        self.app.bot.send_document.assert_not_awaited()
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)

    async def test_shutdown_drains_export_thread_and_suppresses_send(self):
        await self.select()
        entered, release = Event(), Event()
        guards = []
        def build(*args, owner_guard, **kwargs):
            guards.append(owner_guard)
            entered.set()
            if not release.wait(5):
                raise AssertionError('Synthetic export deadlock')
            return self.export_result()
        with patch.object(controls, 'build_dialog_export', side_effect=build):
            pending = asyncio.create_task(self.click('DOWNLOAD'))
            stopping = None
            try:
                await self.until(entered.is_set)
                stopping = asyncio.create_task(controls.stop_dialog_exports(self.app))
                await self.until(lambda: not guards[0]())
                self.assertFalse(stopping.done())
            finally:
                release.set()
                await asyncio.wait_for(pending, 8)
                if stopping:
                    await asyncio.wait_for(stopping, 8)
        self.app.bot.send_document.assert_not_awaited()

    async def test_cancel_waits_for_thread_and_keeps_no_hidden_export(self):
        await self.select()
        entered, release = Event(), Event()
        guards = []
        def build(*args, owner_guard, **kwargs):
            guards.append(owner_guard)
            entered.set()
            if not release.wait(5):
                raise AssertionError('Synthetic export deadlock')
            return self.export_result()
        with patch.object(controls, 'build_dialog_export', side_effect=build):
            pending = asyncio.create_task(self.click('DOWNLOAD'))
            worker = None
            try:
                await self.until(entered.is_set)
                worker = self.app.bot_data[controls.EXPORT_KEY].task
                worker.cancel()
                await self.until(lambda: not guards[0]())
                self.assertFalse(worker.done())
            finally:
                release.set()
                await asyncio.wait_for(pending, 8)
                if worker is not None:
                    with self.assertRaises(asyncio.CancelledError):
                        await asyncio.wait_for(worker, 8)
                await asyncio.sleep(0)
        self.app.bot.send_document.assert_not_awaited()
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)

    async def test_export_scheduling_failure_closes_coroutine_and_next_new_input_works(self):
        await self.select()
        coroutines = []
        original = asyncio.create_task
        def refuse(coroutine, **kwargs):
            if kwargs.get('name') == 'secretary-dialog-export-worker':
                coroutines.append(coroutine)
                raise RuntimeError('Synthetic scheduling failure')
            return original(coroutine, **kwargs)
        with patch.object(controls, 'build_dialog_export') as build, \
             patch.object(asyncio, 'create_task', side_effect=refuse):
            await self.click('DOWNLOAD')
        build.assert_not_called()
        self.assertEqual(len(coroutines), 1)
        self.assertEqual(inspect.getcoroutinestate(coroutines[0]), inspect.CORO_CLOSED)
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)
        with patch.object(controls, 'build_dialog_export', return_value=self.export_result()):
            await self.click('DOWNLOAD')
            await self.finish_export()
        self.app.bot.send_document.assert_awaited_once()

    async def test_cancel_before_worker_start_releases_admission_without_build(self):
        await self.select()
        original = asyncio.create_task
        def cancel_first(coroutine, **kwargs):
            task = original(coroutine, **kwargs)
            if kwargs.get('name') == 'secretary-dialog-export-worker':
                task.cancel()
            return task
        with patch.object(controls, 'build_dialog_export') as build, \
             patch.object(asyncio, 'create_task', side_effect=cancel_first):
            await self.click('DOWNLOAD')
            await self.finish_export()
        build.assert_not_called()
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)

    async def test_registered_update_queue_processes_owner_takeover_while_txt_lookup_blocks(self):
        await self.select()
        entered, release, owner_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
        connection = self.app.bot.get_business_connection.return_value
        async def lookup(_identifier):
            entered.set()
            await release.wait()
            return connection
        runtime = self.app.bot_data['business_runtime']
        self.assertTrue(await runtime._trusted_connection(SimpleNamespace(bot=self.app.bot), 'connection-a'))
        original = runtime.submit
        def observed(kind, update, context, **kwargs):
            result = original(kind, update, context, **kwargs)
            if kind == 'message' and update.effective_user.id == 101:
                owner_seen.set()
            return result
        self.app.bot.get_business_connection.side_effect = lookup
        await self.app.start()
        self.addAsyncCleanup(self.app.stop)
        with patch.object(runtime, 'submit', side_effect=observed), \
             patch.object(controls, 'build_dialog_export', return_value=self.export_result()):
            try:
                await self.app.update_queue.put(self.event(500, menu['DOWNLOAD']))
                await asyncio.wait_for(entered.wait(), 5)
                await self.app.update_queue.put(self.event(501, 'Сам отвечу', chat=202,
                                                          kind='business_message'))
                await asyncio.wait_for(owner_seen.wait(), 5)
                self.assertFalse(release.is_set())
                self.assertGreater(fixture.storage.owner_activity_until('connection-a', 202), 0)
            finally:
                release.set()
                await asyncio.wait_for(self.app.update_queue.join(), 8)
                await self.finish_export()
        self.endpoint.assert_not_awaited()

    async def test_repeated_export_while_send_blocks_has_one_worker_and_no_queue(self):
        await self.select()
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(**kwargs):
            entered.set()
            await release.wait()
        self.app.bot.send_document.side_effect = send
        with patch.object(controls, 'build_dialog_export', return_value=self.export_result()) as build:
            try:
                await self.click('DOWNLOAD')
                await asyncio.wait_for(entered.wait(), 5)
                original = self.app.bot_data[controls.EXPORT_KEY]
                for _ in range(5):
                    await self.click('DOWNLOAD')
                self.assertIs(self.app.bot_data[controls.EXPORT_KEY], original)
                self.assertEqual(build.call_count, 1)
                self.app.bot.send_document.assert_awaited_once()
            finally:
                release.set()
                await self.finish_export()
        self.assertNotIn(controls.EXPORT_KEY, self.app.bot_data)

    async def test_memory_preview_is_plain_and_telegram_bounded(self):
        self.store.remember(self.key, 1, 'human', '😀' * 5000)
        await self.select()
        await self.click('MEMORY')
        text = self.texts()[-1]
        self.assertLessEqual(len(text.encode('utf-16-le')) // 2, 4096)
        self.assertIsNone(self.app.bot.send_message.await_args.kwargs.get('parse_mode'))


if __name__ == '__main__':
    unittest.main()
