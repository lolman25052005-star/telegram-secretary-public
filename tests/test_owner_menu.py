"""Actual main/PTB button dispatch with synthetic SQLite and denied external I/O."""
import asyncio
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telegram.ext import CommandHandler
import test_owner_integration as fixture
import test_summary_dispatch as bootstrap


main, commands, storage = fixture.main, fixture.owner_commands, fixture.storage
menu_globals = main.register_menu_handler.__globals__
context_globals = main.register_context_handler.__globals__


class OwnerMenuTests(unittest.IsolatedAsyncioTestCase):
    event = fixture.OwnerDispatchTests.event
    emit = fixture.OwnerDispatchTests.emit
    until = fixture.OwnerDispatchTests.until
    rows = fixture.OwnerDispatchTests.rows

    async def asyncSetUp(self):
        self.clock = 1000.0
        self.next_id = 10
        # Discovery imports main under temporary module aliases. Bind the
        # retained UI control to the same temporary database as its callbacks.
        binding = patch.object(menu_globals['ui'].secretary_control, 'storage', storage)
        binding.start()
        self.addCleanup(binding.stop)
        memory_binding = patch.object(menu_globals['dialog_commands'].dialog_memory, 'storage', storage)
        memory_binding.start()
        self.addCleanup(memory_binding.stop)
        clock = patch.dict(menu_globals, {"monotonic": lambda: self.clock})
        clock.start()
        self.addCleanup(clock.stop)
        await fixture.OwnerDispatchTests.asyncSetUp(self)

    async def make_application(self):
        app = await bootstrap.SummaryDispatchTests.make_application(self)
        handlers = app.handlers.get(-1, ())
        self.assertEqual(sum(h.callback is menu_globals["owner_menu_message"] for h in handlers), 1)
        self.assertIsInstance(app.bot_data['dialog_store'], main.DialogStore)
        return app

    async def test_actual_main_connects_dialog_store_analysis_and_voice_retention(self):
        old = self.app.bot_data.pop('business_runtime')
        await old.close()
        runtime = main.business_runtime(SimpleNamespace(application=self.app))
        self.assertIs(runtime.memory, self.app.bot_data['dialog_store'])
        self.assertIs(runtime.analyze_dialog, main.analyze_business_dialog)
        self.assertIsInstance(runtime.voice_retention, main.VoiceTextRetention)

    async def settle(self):
        await fixture.OwnerDispatchTests.settle(self)
        runtime = self.app.bot_data.get("summary_runtime")
        if runtime is not None and runtime.task is not None:
            await asyncio.wait_for(asyncio.shield(runtime.task), 5)
        await asyncio.sleep(0)  # Completion callback checkpoint, not a timed deadline.

    def label(self, name):
        return menu_globals[name]

    def state(self):
        return self.app.bot_data.get(menu_globals["STATE_KEY"])

    async def send(self, text, number=None, *, settle=True, **changes):
        if number is None:
            number = self.next_id
        self.next_id = max(self.next_id, number + 1)
        await self.emit(self.event(number, text, **changes))
        if settle:
            await self.settle()
        return number

    async def click(self, name, number=None, **options):
        return await self.send(self.label(name), number, **options)

    def saved(self, owner_id=101):
        request = fixture.owner_module.OwnerRequest(999, owner_id, owner_id, 1, "")
        return commands.context_store().get(commands.context_identity(request))

    def watermark(self):
        with closing(sqlite3.connect(self.database)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_context_commands'").fetchone():
                return None
            return db.execute("SELECT message_id FROM owner_context_commands WHERE owner_id=101 AND bot_id=999 AND chat_id=101").fetchone()[0]

    def texts(self):
        return [call.kwargs.get("text", "") for call in self.app.bot.send_message.await_args_list]

    async def enter_context_edit(self):
        await self.click("CONTEXT")
        await self.click("EDIT")

    async def test_start_shows_open_and_pause_then_opens_full_menu(self):
        await self.send("/start")
        collapsed = self.app.bot.send_message.await_args.kwargs['reply_markup']
        self.assertEqual([[button.text for button in row] for row in collapsed.keyboard],
                     [[self.label('OPEN_MENU')], [self.label('PAUSE')]])
        await self.click('OPEN_MENU')
        markups = [c.kwargs.get("reply_markup") for c in self.app.bot.send_message.await_args_list]
        keyboards = [m for m in markups if m is not None and getattr(m, "keyboard", None)]
        self.assertTrue(keyboards)
        keyboard = keyboards[-1]
        self.assertTrue(keyboard.is_persistent)
        self.assertTrue(all(len(row) <= 2 for row in keyboard.keyboard))
        visible = {button.text for row in keyboard.keyboard for button in row}
        self.assertEqual(visible, {self.label(name) for name in
                                  ("AI", "CONTEXT", "SUMMARIES", "NOTIFICATIONS", "DIALOGS", "SETTINGS", "GROK", "CALENDAR", "MAIL", "STATUS", "HELP", "COLLAPSE_MENU", "PAUSE")}
                                  | {menu_globals['ui'].BUTTON_CONTACTS, menu_globals['ui'].BUTTON_DRAFTS})
        self.assertFalse(self.rows())
        self.endpoint.assert_not_awaited()

    async def test_plain_text_without_selected_action_never_becomes_a_task(self):
        await self.send("Составь фиктивный список из двух пунктов")
        await self.send("Посмотреть")
        await self.send("Да, удалить")
        await self.send("Изменить")
        await self.send("Не сохранять произвольный ввод")
        self.assertEqual(self.rows(), [])
        self.assertIsNone(self.saved())
        self.endpoint.assert_not_awaited()

    async def test_collapse_from_context_input_cancels_pending_and_keeps_open_and_pause(self):
        await self.send('/context set Сохранённая синтетическая справка')
        await self.enter_context_edit()
        panel = self.app.bot.send_message.await_args.kwargs['reply_markup']
        self.assertIn(self.label('COLLAPSE_MENU'),{button.text for row in panel.keyboard for button in row})
        await self.click('COLLAPSE_MENU')
        self.assertEqual(self.state().mode,'home')
        self.assertIsNone(self.state().dialog_key)
        self.assertIsNone(self.state().pending_style)
        collapsed = self.app.bot.send_message.await_args.kwargs['reply_markup']
        self.assertEqual([[button.text for button in row] for row in collapsed.keyboard],
                     [[self.label('OPEN_MENU')], [self.label('PAUSE')]])
        await self.send('Не заменять справку после сворачивания')
        self.assertEqual(self.saved(),'Сохранённая синтетическая справка')
        self.assertIsNone(self.app.bot.send_message.await_args.kwargs.get('reply_markup'))
        self.endpoint.assert_not_awaited()

    async def test_status_help_plain_text_expiry_and_lost_ui_state_do_not_expand(self):
        await self.click('OPEN_MENU')
        await self.click('COLLAPSE_MENU')
        self.app.bot.send_message.reset_mock()
        await self.send('/status')
        await self.send('/help')
        await self.send('Обычный текст после сворачивания')
        self.clock += 601
        await self.send('Текст после истечения времени меню')
        self.app.bot_data.pop(menu_globals['STATE_KEY'])
        await self.send('Текст после потери состояния панели')
        self.assertTrue(self.app.bot.send_message.await_args_list)
        self.assertTrue(all(call.kwargs.get('reply_markup') is None
                            for call in self.app.bot.send_message.await_args_list))
        self.endpoint.assert_not_awaited()
        await self.send('/menu')
        expanded = self.app.bot.send_message.await_args.kwargs['reply_markup']
        self.assertIn(self.label('AI'),{button.text for row in expanded.keyboard for button in row})
        self.assertIn(self.label('COLLAPSE_MENU'),{button.text for row in expanded.keyboard for button in row})

    async def test_old_collapse_cannot_cancel_newer_explicit_task_selection(self):
        await self.click('COLLAPSE_MENU',40)
        await self.click('OPEN_MENU',41)
        await self.click('AI',42)
        selected = self.state()
        self.app.bot.send_message.reset_mock()
        await self.click('COLLAPSE_MENU',40)
        self.assertIs(self.state(),selected)
        self.app.bot.send_message.assert_not_awaited()
        number = await self.send('Явная задача после нового выбора',43)
        self.assertEqual([row['message_id'] for row in self.rows()],[number])
        self.endpoint.assert_awaited_once()

    async def test_forbidden_collapse_cannot_change_owner_pending_context(self):
        await self.enter_context_edit()
        selected = self.state()
        forbidden = (dict(user=202,chat=202),dict(chat=-1,chat_type='group'),
                     dict(sender_bot=True),dict(kind='edited_message'),
                     dict(kind='business_message'),dict(kind='edited_business_message'))
        for changes in forbidden:
            await self.click('COLLAPSE_MENU',**changes)
        self.assertIs(self.state(),selected)
        await self.send('Справка от настоящего владельца')
        self.assertEqual(self.saved(),'Справка от настоящего владельца')
        self.endpoint.assert_not_awaited()

    async def test_button_task_uses_original_message_id_and_existing_provider_policy(self):
        await self.click("AI", 20)
        number = await self.send("Составь короткий план условной задачи", 21)
        self.endpoint.assert_awaited_once()
        rows = self.rows()
        self.assertEqual([(r["bot_id"], r["owner_id"], r["chat_id"], r["message_id"]) for r in rows],
                         [(999, 101, 101, number)])
        payload = self.endpoint.await_args.kwargs
        self.assertEqual(payload["input"][-1]["content"][0]["text"], "Составь короткий план условной задачи")
        self.assertEqual((payload["model"], payload["max_output_tokens"], payload["store"], payload["tools"]),
                         (fixture.LUNA, 1024, False, []))
        self.assertTrue(any(text.endswith(fixture.SIGNATURE) for text in self.texts()))
        self.assertNotIn("Составь короткий план условной задачи", repr(self.state()))
        await self.send("Второе незапрошенное задание", 22)
        self.endpoint.assert_awaited_once()

    async def test_ai_page_reports_configured_sol_availability_without_starting_ai(self):
        for setting, expected in (
                ('', 'автоматический выбор Sol для личных задач выключен'),
                (fixture.SOL, 'автоматический выбор Luna или Sol')):
            with self.subTest(setting=setting), patch.dict('os.environ', {
                    'SECRETARY_OWNER_ASK_ENABLED': '1', 'SECRETARY_OWNER_COMPLEX_MODEL': setting}):
                await self.click('AI')
                self.assertIn(expected, self.texts()[-1])
                self.assertIn('«Контекста» используется и Luna, и Sol', self.texts()[-1])
                self.assertEqual(self.state().mode, 'await_ai')
        self.assertEqual(self.rows(), [])
        self.endpoint.assert_not_awaited()

    async def test_ai_page_handles_disabled_or_invalid_policy_without_claiming_sol(self):
        for values, expected in (
                ({'SECRETARY_OWNER_ASK_ENABLED': '0'}, 'Личные AI-задачи сейчас выключены'),
                ({'SECRETARY_OWNER_COMPLEX_MODEL': 'not-an-allowed-model'},
                 'Настройка моделей личных задач сейчас недоступна')):
            with self.subTest(values=values), patch.dict('os.environ', values):
                await self.click('AI')
                self.assertIn(expected, self.texts()[-1])
                self.assertNotIn('Настроен автоматический выбор Luna или Sol', self.texts()[-1])
        self.assertEqual(self.rows(), [])
        self.endpoint.assert_not_awaited()

    async def test_context_page_explains_shared_models_and_private_scope_without_loading_context(self):
        with patch.object(commands, 'context_store', side_effect=AssertionError('No reference read for help')):
            await self.click('CONTEXT')
        self.assertIn('Одна справка используется и Luna, и Sol', self.texts()[-1])
        self.assertIn('Собеседникам эта личная справка не передаётся', self.texts()[-1])
        self.endpoint.assert_not_awaited()

    async def test_buttons_create_first_reference_and_supply_same_text_to_luna_and_sol(self):
        with closing(sqlite3.connect(self.database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_context'").fetchone())
        reference = 'Синтетическая личная справка: встречи только после десяти.\n  Сохранить пробелы. '
        await self.enter_context_edit()
        await self.send(reference)
        self.assertEqual(self.saved(), reference)
        await self.click('SHOW')
        self.assertTrue(any(reference in text for text in self.texts()))
        self.endpoint.assert_not_awaited()
        with patch.dict('os.environ', {'SECRETARY_OWNER_COMPLEX_MODEL': fixture.SOL}):
            for task in ('Напиши короткую заметку.', 'Подробная задача. ' + 'x' * 2200):
                await self.click('AI')
                await self.send(task)
        calls = [call.kwargs for call in self.endpoint.await_args_list]
        self.assertEqual([call['model'] for call in calls], [fixture.LUNA, fixture.SOL])
        for call in calls:
            self.assertEqual(json.loads(call['input'][0]['content'][0]['text']),
                             {'owner_reference_context': reference})
        self.assertEqual([row['model'] for row in self.rows()], [fixture.LUNA, fixture.SOL])

    async def test_invalid_task_keeps_input_mode_until_valid_text(self):
        await self.click("AI")
        await self.send(" " * 2)
        await self.send("x" * 3501)
        self.assertEqual(self.rows(), [])
        self.endpoint.assert_not_awaited()
        valid_id = await self.send("Короткая синтетическая задача")
        self.assertEqual([r["message_id"] for r in self.rows()], [valid_id])
        self.endpoint.assert_awaited_once()

    async def test_duplicate_task_and_old_input_after_new_prompt_do_not_repeat_ai(self):
        await self.click("AI", 30)
        await self.send("Первая условная задача", 31)
        await self.send("Первая условная задача", 31)
        await self.click("AI", 33)
        await self.send("Старый input не новая задача", 32)
        self.endpoint.assert_awaited_once()
        await self.send("Вторая условная задача", 34)
        self.assertEqual(self.endpoint.await_count, 2)
        self.assertEqual([r["message_id"] for r in self.rows()], [31, 34])

    async def test_forbidden_events_cannot_use_or_replace_owner_input_mode(self):
        await self.click("AI", 40)
        original = self.state()
        forbidden = (dict(user=202, chat=202), dict(chat=-1, chat_type="group"),
                     dict(chat=-2, chat_type="supergroup"), dict(sender_bot=True),
                     dict(kind="edited_message"), dict(kind="business_message"),
                     dict(kind="edited_business_message"),
                     dict(kind="channel_post", chat=-3, chat_type="channel"))
        for number, changes in enumerate(forbidden, 41):
            await self.send("Постороннее задание", number, **changes)
        self.assertIs(self.state(), original)
        self.assertEqual(self.rows(), [])
        self.endpoint.assert_not_awaited()
        await self.send("Задание настоящего владельца", 49)
        self.endpoint.assert_awaited_once()

    async def test_owner_change_drops_old_pending_and_does_not_retarget(self):
        await self.click("AI", 50)
        storage.set_setting("owner_user_id", 202)
        await self.send("Старая задача", 51)
        await self.send("Новый владелец ещё не выбирал действие", 52, user=202, chat=202)
        self.assertEqual(self.rows(), [])
        self.endpoint.assert_not_awaited()
        await self.click("AI", 53, user=202, chat=202)
        await self.send("Новая явная задача", 54, user=202, chat=202)
        self.assertEqual([(r["owner_id"], r["chat_id"], r["message_id"]) for r in self.rows()],
                         [(202, 202, 54)])

    async def test_ttl_clears_pending_but_preserves_old_message_watermark(self):
        self.assertEqual(menu_globals["TTL_SECONDS"], 600)
        await self.click("AI", 60)
        self.clock += 601
        await self.send("Просроченное задание", 61)
        self.endpoint.assert_not_awaited()
        await self.click("AI", 60)  # Old menu press must not reopen expired input.
        await self.send("Задание без нового выбора", 62)
        self.assertEqual(self.rows(), [])
        await self.click("AI", 63)
        await self.send("Задание после нового выбора", 64)
        self.assertEqual([r["message_id"] for r in self.rows()], [64])

    async def test_back_home_cancel_and_navigation_remove_pending_task(self):
        for action in ("BACK", "HOME", "CANCEL", "CONTEXT", "HELP", "STATUS", "GROK"):
            with self.subTest(action=action):
                await self.click("AI")
                await self.click(action)
                await self.send("Это уже не ожидавшийся task")
                self.assertEqual(self.rows(), [])
                self.endpoint.assert_not_awaited()

    async def test_commands_cancel_pending_and_existing_ask_still_works(self):
        registered = {name for group in self.app.handlers.values() for handler in group
                      if isinstance(handler, CommandHandler) for name in handler.commands}
        self.assertTrue({"start", "ask", "context", "status", "help", "summary"}.issubset(registered))
        for command in ("/status", "/help", "/unknownsynthetic"):
            await self.click("AI")
            await self.send(command)
            await self.send("Не выполнять после команды")
        self.endpoint.assert_not_awaited()
        await self.click("AI")
        message_id = await self.send("/ask Явная прежняя команда")
        self.assertEqual([r["message_id"] for r in self.rows()], [message_id])
        await self.send("Не повторять команду обычным текстом")
        self.endpoint.assert_awaited_once()

    async def test_context_set_uses_actual_input_id_and_blocks_legacy_old_set(self):
        await self.click("CONTEXT", 100)
        await self.click("EDIT", 101)
        text = "  Фиктивная справка владельца.\nПункт Б.  "
        await self.send(text, 105)
        self.assertEqual(self.saved(), text)
        self.assertEqual(self.watermark(), 105)
        await self.send("/context set Устаревшая замена", 104)
        self.assertEqual(self.saved(), text)
        self.assertEqual(self.watermark(), 105)
        self.endpoint.assert_not_awaited()

    async def test_context_show_is_read_only_without_ai(self):
        await self.send("/context set Синтетическая справка")
        before = self.watermark()
        self.app.bot.send_message.reset_mock()
        await self.click("CONTEXT")
        await self.click("SHOW")
        self.assertTrue(any("Синтетическая справка" in text for text in self.texts()))
        self.assertEqual(self.watermark(), before)
        self.endpoint.assert_not_awaited()
        self.assertEqual(self.rows(), [])

    async def test_context_clear_requires_confirmation_and_cancel_preserves_value(self):
        await self.send("/context set Сохранить до подтверждения")
        await self.click("CONTEXT")
        await self.click("CLEAR")
        self.assertEqual(self.saved(), "Сохранить до подтверждения")
        await self.click("CANCEL")
        await self.click("CONFIRM_CLEAR")
        self.assertEqual(self.saved(), "Сохранить до подтверждения")
        await self.click("CONTEXT")
        await self.click("CLEAR")
        confirmation_id = await self.click("CONFIRM_CLEAR")
        self.assertIsNone(self.saved())
        self.assertEqual(self.watermark(), confirmation_id)
        self.endpoint.assert_not_awaited()

    async def test_confirmation_cannot_survive_navigation_or_owner_change(self):
        await self.send("/context set Старая справка")
        await self.click("CONTEXT")
        await self.click("CLEAR")
        await self.click("HOME")
        await self.click("CONFIRM_CLEAR")
        self.assertEqual(self.saved(), "Старая справка")
        await self.click("CONTEXT")
        await self.click("CLEAR")
        storage.set_setting("owner_user_id", 202)
        await self.click("CONFIRM_CLEAR", user=202, chat=202)
        storage.set_setting("owner_user_id", 101)
        self.assertEqual(self.saved(), "Старая справка")

    async def test_context_input_limit_preserves_original_then_accepts_3000_emoji(self):
        await self.send("/context set Исходная справка")
        before = self.watermark()
        await self.enter_context_edit()
        await self.send("x" * 3001)
        await self.send(" \t\n")
        self.assertEqual(self.saved(), "Исходная справка")
        self.assertEqual(self.watermark(), before)
        text = "😀" * 3000
        message_id = await self.send(text)
        self.assertEqual(self.saved(), text)
        self.assertEqual(self.watermark(), message_id)
        self.endpoint.assert_not_awaited()

    async def test_context_edit_cancel_does_not_store_next_plain_message(self):
        await self.send("/context set Старое")
        await self.enter_context_edit()
        await self.click("BACK")
        await self.send("Не сохранять после отмены")
        self.assertEqual(self.saved(), "Старое")
        self.endpoint.assert_not_awaited()

    async def test_summary_schedule_and_create_buttons_do_not_call_ai(self):
        await self.click("SUMMARIES")
        self.app.bot.send_message.reset_mock()
        await self.click("SCHEDULE")
        text = "\n".join(self.texts())
        for expected in ("06:00", "15:00", "21:00"):
            self.assertIn(expected, text)
        await self.click("SUMMARIES")
        await self.click("NOW")
        self.assertTrue(any("сообщен" in text.casefold() for text in self.texts()))
        self.endpoint.assert_not_awaited()
        self.assertEqual(self.rows(), [])

    async def test_notification_connect_and_test_buttons_use_private_owner(self):
        storage.set_setting("notification_chat_id", 202)
        await self.click("NOTIFICATIONS")
        await self.click("CONNECT")
        self.assertEqual(storage.get_setting("notification_chat_id"), "101")
        await self.click("NOTIFICATIONS")
        self.app.bot.send_message.reset_mock()
        await self.click("TEST")
        self.assertTrue(self.app.bot.send_message.await_args_list)
        self.assertTrue(all(c.kwargs["chat_id"] == 101 for c in self.app.bot.send_message.await_args_list))
        self.endpoint.assert_not_awaited()

    async def test_show_context_task_factory_failure_closes_coroutine(self):
        await self.send("/context set Синтетическая справка")
        await self.click("CONTEXT")
        original, failed = asyncio.create_task, []
        def refuse(coroutine, *args, **kwargs):
            if kwargs.get("name") == "secretary-owner-context-notice":
                failed.append(coroutine)
                raise RuntimeError("Synthetic scheduling failure")
            return original(coroutine, *args, **kwargs)
        try:
            with patch.object(asyncio, "create_task", refuse):
                await self.click("SHOW")
            self.assertEqual(len(failed), 1)
            self.assertIsNone(failed[0].cr_frame)
            self.assertFalse(self.errors)
            self.assertEqual(self.saved(), "Синтетическая справка")
            self.endpoint.assert_not_awaited()
        finally:
            for coroutine in failed:
                coroutine.close()

    async def test_action_exception_returns_home_without_hidden_pending_input(self):
        for mode in ("task", "context"):
            with self.subTest(mode=mode):
                if mode == "task":
                    await self.click("AI")
                    target, name = menu_globals["owner_commands"], "submit_owner_text"
                else:
                    await self.enter_context_edit()
                    target, name = menu_globals["owner_context_commands"], "perform_owner_context"
                async def fail(*args, **kwargs):
                    raise RuntimeError("Synthetic private action failure")
                with patch.object(target, name, fail):
                    await self.send("Синтетический input с ошибкой")
                self.assertEqual(self.state().mode, "home")
                self.assertFalse(any("private action failure" in text for text in self.texts()))
                await self.send("Не выполнять после ошибки и главного меню")
                self.assertEqual(self.rows(), [])
                self.assertIsNone(self.saved())
                self.endpoint.assert_not_awaited()

    async def test_unconfirmed_action_preserves_effect_without_advising_or_repeating_it(self):
        await self.click('NOTIFICATIONS')
        attempts=[]
        async def completed_but_unconfirmed(update,context):
            attempts.append(update.message.message_id)
            storage.set_setting('notification_chat_id','101')
            raise TimeoutError('Synthetic confirmation timeout')
        callbacks=self.app.bot_data[menu_globals['CALLBACKS_KEY']]
        storage.set_setting('notification_chat_id','202')
        with patch.dict(callbacks,{'start':completed_but_unconfirmed}):
            await self.click('CONNECT')
            await self.send('Не повторять завершённое действие')
        self.assertEqual(len(attempts),1)
        self.assertEqual(storage.get_setting('notification_chat_id'),'101')
        notice=next(text for text in self.texts() if 'Не удалось подтвердить результат' in text)
        self.assertIn('Оно могло уже выполниться',notice)
        self.assertIn('Автоматического повтора нет',notice)
        self.assertNotIn('Выберите его снова',notice)
        self.assertEqual(self.state().mode,'home')
        self.endpoint.assert_not_awaited()

    async def test_start_rechecks_owner_after_await_before_binding_or_reply(self):
        storage.set_setting("notification_chat_id", 303)
        ui = menu_globals["ui"]
        original = ui.check_owner
        calls = 0
        async def change_owner_on_action_gate(update):
            nonlocal calls
            calls += 1
            allowed = await original(update)
            if calls == 2:  # First is menu's gate, second is actual /start's UI gate.
                storage.set_setting("owner_user_id", 202)
            return allowed
        self.app.bot.send_message.reset_mock()
        with patch.object(ui, "check_owner", change_owner_on_action_gate):
            await self.send("/start")
        self.assertEqual(calls, 2)
        self.assertEqual(storage.get_setting("notification_chat_id"), "303")
        self.app.bot.send_message.assert_not_awaited()
        self.endpoint.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
