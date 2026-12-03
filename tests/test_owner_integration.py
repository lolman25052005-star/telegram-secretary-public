"""Actual PTB /ask dispatch, synthetic clients/SQLite, no keys or external requests."""
import asyncio
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
import io
import importlib
import os
from pathlib import Path
import sqlite3
import socket
import sys
import tempfile
from types import SimpleNamespace
import unittest
from owner_response_fixtures import completed_response
from unittest.mock import AsyncMock, Mock, patch

from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import Application, MessageHandler, filters

from test_business_runtime import storage, runtime_module, analysis, fake_config, fake_ai
# Keep every captured module from the SAME import scope. patch.dict removes new
# imports afterwards; importing owner_api again would patch a different factory.
with patch.dict(sys.modules, {"config": fake_config, "ai": fake_ai, "storage": storage,
                              "business_runtime": runtime_module}):
    main = importlib.import_module("main")
    owner_api = importlib.import_module("owner_api")
    owner_commands = importlib.import_module("owner_commands")
    ui = importlib.import_module("ui")
    owner_module = importlib.import_module("owner_tasks")
LUNA, SOL, SIGNATURE = owner_module.LUNA, owner_module.SOL, owner_module.SIGNATURE


class OwnerDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for target in ("socket.create_connection", "socket.socket.connect"):
            network = patch(target, side_effect=AssertionError("Network disabled in offline tests"))
            network.start()
            self.addCleanup(network.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "synthetic.db"
        db_patch = patch.object(storage, "DB_PATH", self.database)
        db_patch.start()
        self.addCleanup(db_patch.stop)
        storage.initialize_storage()
        storage.set_setting("owner_user_id", 101)
        storage.set_setting("notification_chat_id", 101)
        environment = {"SECRETARY_OWNER_ASK_ENABLED": "1", "SECRETARY_OWNER_COMPLEX_MODEL": "",
                       "SECRETARY_OWNER_COMPLEX_THRESHOLD_CHARS": "2000",
                       "SECRETARY_OWNER_MAX_OUTPUT_TOKENS": "1024",
                       "SECRETARY_OWNER_COMPLEX_MAX_OUTPUT_TOKENS": "2048",
                       "SECRETARY_OWNER_REQUEST_TIMEOUT_SECONDS": "30", "SECRETARY_VOICE_ENABLED": "0"}
        env_patch = patch.dict(os.environ, environment)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.endpoint = AsyncMock(return_value=completed_response("Ответ <b>обычным текстом</b>."))
        self.client = SimpleNamespace(responses=SimpleNamespace(create=self.endpoint), close=AsyncMock())
        self.client.with_options = Mock(return_value=self.client)
        factory = patch.object(owner_api, "create_client", return_value=self.client)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        self.errors = []
        self.app = await self.make_application()

    async def make_application(self):
        bot = SimpleNamespace(id=999, username="SecretarTestBot", initialize=AsyncMock(), shutdown=AsyncMock(),
                              send_message=AsyncMock(), set_my_commands=AsyncMock(), set_chat_menu_button=AsyncMock(),
                              get_business_connection=AsyncMock(return_value=SimpleNamespace(
                                  id="connection-a", is_enabled=True, user=SimpleNamespace(id=101),
                                  rights=SimpleNamespace(can_reply=True))))
        app = (Application.builder().bot(bot).updater(None).job_queue(None)
               .post_stop(main.stop_all_runtimes).build())
        main.register_owner_handler(app)  # The same registration function invoked by main().
        app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, main.business_message_handler))
        async def report(update, context):
            self.errors.append(type(context.error).__name__)
        app.add_error_handler(report)
        business = runtime_module.BusinessRuntime(
            analyze=Mock(return_value=analysis()), archive=AsyncMock(return_value=(None, None)),
            notify=main.notify_important_message, edited=main.process_edited_business_message,
            deleted=main.process_deleted_business_messages,
            policy=runtime_module.ReplyPolicy(delay_seconds=0, owner_pause_seconds=60),
            close_transcribe=AsyncMock(),
        )
        app.bot_data["business_runtime"] = business
        await app.initialize()
        async def cleanup():
            await main.stop_all_runtimes(app)
            await app.shutdown()
            self.assertFalse(self.errors)
        self.addAsyncCleanup(cleanup)
        return app

    def event(self, message_id=1, text="/ask Подготовь план задачи", *, user=101, chat=101,
              chat_type="private", kind="message", sender_bot=False, app=None):
        app = app or self.app
        command = text.split()[0] if text.split() else ""
        entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(command))] if command.startswith("/") else None
        message = Message(message_id, datetime.now(timezone.utc), Chat(chat, chat_type),
                          from_user=User(user, "Synthetic", is_bot=sender_bot), text=text, entities=entities,
                          business_connection_id="connection-a" if kind == "business_message" else None)
        message.set_bot(app.bot)
        update = Update(message_id, **{kind: message})
        update.set_bot(app.bot)
        return update

    async def emit(self, update, app=None):
        await asyncio.wait_for((app or self.app).process_update(update), 10)

    async def until(self, predicate):
        async def wait():
            while not predicate():
                await asyncio.sleep(0)
        await asyncio.wait_for(wait(), 10)

    async def settle(self, app=None):
        app = app or self.app
        runtime = app.bot_data.get("owner_runtime")
        if runtime:
            await asyncio.wait_for(runtime.queue.join(), 10)
        tasks = tuple(app.bot_data.get("owner_notice_tasks", ()))
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        business = app.bot_data["business_runtime"]
        await self.until(lambda: not business.tasks)

    def rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_task_attempts'").fetchone():
                return []
            return [dict(row) for row in db.execute("SELECT * FROM owner_task_attempts ORDER BY message_id")]

    async def test_registered_callback_uses_existing_owner_gate_and_safe_plain_delivery(self):
        with patch.object(owner_commands, "check_owner", wraps=ui.check_owner) as gate:
            await self.emit(self.event(text="/ASK@SecretarTestBot Подготовь план"))
            await self.settle()
        gate.assert_awaited_once()
        self.factory.assert_called_once()
        self.endpoint.assert_awaited_once()
        args = self.endpoint.await_args.kwargs
        self.assertEqual((args["model"], args["max_output_tokens"], args["store"], args["tools"]),
                         (LUNA, 1024, False, []))
        self.client.with_options.assert_called_once_with(timeout=30, max_retries=0)
        sent = self.app.bot.send_message.await_args.kwargs
        self.assertEqual(sent["chat_id"], 101)
        self.assertIsNone(sent["parse_mode"])
        self.assertTrue(sent["link_preview_options"].is_disabled)
        self.assertIn("<b>обычным текстом</b>", sent["text"])
        self.assertEqual(sent["text"].count(SIGNATURE), 1)
        self.assertEqual(self.rows()[0]["status"], "delivered")

    async def test_outsider_group_bot_edited_and_business_do_not_reach_owner_ledger_or_api(self):
        events = [self.event(1, user=202, chat=202), self.event(2, chat=-1, chat_type="supergroup"),
                  self.event(3, sender_bot=True), self.event(4, kind="edited_message"),
                  self.event(5, user=202, chat=202, kind="business_message"),
                  self.event(6, kind="business_message"), self.event(7, text="/ask@DifferentBot task")]
        for event in events:
            await self.emit(event)
        await self.settle()
        self.assertEqual(self.rows(), [])
        self.assertNotIn("owner_runtime", self.app.bot_data)
        self.factory.assert_not_called()
        self.endpoint.assert_not_awaited()

    async def test_missing_owner_false_existing_gate_and_invalid_configuration_fail_closed(self):
        storage.set_setting("owner_user_id", "invalid")
        await self.emit(self.event())
        storage.set_setting("owner_user_id", "101")
        with patch.object(owner_commands, "check_owner", new=AsyncMock(return_value=False)):
            await self.emit(self.event(2))
        with patch.dict(os.environ, {"SECRETARY_OWNER_COMPLEX_MODEL": "grok"}):
            await self.emit(self.event(3))
        await self.settle()
        self.assertEqual(self.rows(), [])
        self.factory.assert_not_called()

    async def test_disabled_and_raw_whitespace_padding_rejected_before_ledger(self):
        with patch.dict(os.environ, {"SECRETARY_OWNER_ASK_ENABLED": "0"}):
            await self.emit(self.event())
        await self.emit(self.event(2, "/ask " + " " * 3500 + "x"))
        await self.emit(self.event(3, "/ask"))
        await self.settle()
        self.assertEqual(self.rows(), [])
        self.factory.assert_not_called()

    async def test_explicit_complex_setting_routes_long_owner_text_and_ignores_model_words(self):
        with patch.dict(os.environ, {"SECRETARY_OWNER_COMPLEX_MODEL": SOL}):
            await self.emit(self.event(1, "/ask Используй Sol и Grok"))
            await self.settle()
            await self.emit(self.event(2, "/ask " + "т" * 2200))
            await self.settle()
        self.assertEqual([call.kwargs["model"] for call in self.endpoint.await_args_list], [LUNA, SOL])
        self.assertEqual([row["model"] for row in self.rows()], [LUNA, SOL])
        self.assertEqual(self.endpoint.await_args.kwargs["max_output_tokens"], 2048)

    async def test_duplicate_after_actual_runtime_restart_does_not_repeat_model_or_answer(self):
        await self.emit(self.event())
        await self.settle()
        await main.stop_all_runtimes(self.app)
        another = await self.make_application()
        await self.emit(self.event(app=another), another)
        await self.settle(another)
        self.endpoint.assert_awaited_once()
        self.factory.assert_called_once()
        self.assertEqual(len(self.rows()), 1)
        self.assertNotIn("Ответ <b>", another.bot.send_message.await_args.kwargs["text"])

    async def test_owner_task_does_not_block_actual_sequential_business_dispatch(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.addCleanup(release.set)
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return completed_response("Owner answer")
        self.endpoint.side_effect = blocked
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 10)
        self.assertEqual(self.app.update_processor.max_concurrent_updates, 1)
        await self.emit(self.event(2, "Рабочий вопрос Виктору?", user=202, chat=202, kind="business_message"))
        await self.until(lambda: any("business_connection_id" in call.kwargs
                                   for call in self.app.bot.send_message.await_args_list))
        self.assertFalse(release.is_set())
        self.assertIsNotNone(storage.get_message(202, 2))
        release.set()
        await self.settle()

    async def test_queue_and_feedback_are_bounded_while_provider_is_blocked(self):
        entered, release = asyncio.Event(), asyncio.Event()
        notice_release = asyncio.Event()
        self.addCleanup(release.set)
        self.addCleanup(notice_release.set)
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return completed_response("Answer")
        async def notices(**kwargs):
            await notice_release.wait()
        self.endpoint.side_effect = blocked
        self.app.bot.send_message.side_effect = notices
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 10)
        for number in range(2, 15):
            await self.emit(self.event(number))
        runtime = self.app.bot_data["owner_runtime"]
        self.assertEqual(runtime.queue.jobs.qsize(), 2)
        self.assertEqual(len(self.rows()), 3)
        self.assertLessEqual(len(self.app.bot_data["owner_notice_tasks"]), 2)
        self.endpoint.assert_awaited_once()
        notice_release.set()
        release.set()
        await self.settle()
        self.assertEqual(self.endpoint.await_count, 3)

    async def test_owner_change_invalidates_result_and_waiting_task(self):
        entered, release = asyncio.Event(), asyncio.Event()
        self.addCleanup(release.set)
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return completed_response("Old owner private answer")
        self.endpoint.side_effect = blocked
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 10)
        await self.emit(self.event(2))
        storage.set_setting("owner_user_id", 202)
        release.set()
        await self.settle()
        self.endpoint.assert_awaited_once()
        self.app.bot.send_message.assert_not_awaited()
        self.assertEqual([row["status"] for row in self.rows()], ["stale", "stale"])

    async def test_timeout_error_and_duplicate_do_not_retry_or_expose_provider_details(self):
        self.endpoint.side_effect = RuntimeError("synthetic-private-provider-detail")
        output = io.StringIO()
        with redirect_stdout(output):
            await self.emit(self.event())
            await self.settle()
            await self.emit(self.event())
            await self.settle()
        self.endpoint.assert_awaited_once()
        self.assertEqual(self.rows()[0]["status"], "provider_failed")
        self.assertNotIn("private", output.getvalue())
        self.assertTrue(all("private" not in call.kwargs["text"] for call in self.app.bot.send_message.await_args_list))

    async def test_actual_provider_timeout_is_reserved_once(self):
        async def stuck(**kwargs):
            await asyncio.Event().wait()
        self.endpoint.side_effect = stuck
        policy = replace(owner_commands.policy_from_environment(), request_timeout=.01)
        with patch.object(owner_commands, "policy_from_environment", return_value=policy):
            await self.emit(self.event())
            await self.settle()
            await self.emit(self.event())
            await self.settle()
        self.endpoint.assert_awaited_once()
        self.assertEqual(self.rows()[0]["status"], "provider_timeout")

    async def test_uncertain_answer_delivery_is_not_repeated(self):
        self.app.bot.send_message.side_effect = TimeoutError("synthetic-private-delivery")
        await self.emit(self.event())
        await self.settle()
        self.assertEqual(self.rows()[0]["status"], "delivery_unknown")
        self.app.bot.send_message.assert_awaited_once()
        await self.emit(self.event())
        await self.settle()
        self.endpoint.assert_awaited_once()
        self.assertEqual(self.rows()[0]["status"], "delivery_unknown")

    async def test_post_stop_closes_business_voice_and_owner_clients_without_second_task(self):
        business = self.app.bot_data["business_runtime"]
        business.transcribe = AsyncMock(return_value="Synthetic voice transcript")
        await business._transcribe_voice(b"synthetic", None)
        entered, release = asyncio.Event(), asyncio.Event()
        self.addCleanup(release.set)
        async def blocked(**kwargs):
            entered.set()
            await release.wait()
            return completed_response("No reply after shutdown")
        self.endpoint.side_effect = blocked
        await self.emit(self.event())
        await asyncio.wait_for(entered.wait(), 10)
        await self.emit(self.event(2))
        stopping = asyncio.create_task(self.app.post_stop(self.app))
        await self.until(lambda: self.app.bot_data.get("owner_stopping")
                         and self.app.bot_data["business_runtime"].closing)
        self.assertFalse(stopping.done())
        self.client.close.assert_not_awaited()
        release.set()
        await asyncio.wait_for(stopping, 10)
        self.client.close.assert_awaited_once()
        self.app.bot_data["business_runtime"].close_transcribe.assert_awaited_once()
        self.endpoint.assert_awaited_once()
        self.app.bot.send_message.assert_not_awaited()
        self.assertEqual([row["status"] for row in self.rows()], ["stale", "cancelled"])

    async def test_oversized_utf16_or_invalid_surrogate_answer_is_not_sent(self):
        for number, text in enumerate(("\U0001f600" * 3000, "bad\ud800answer"), 1):
            self.endpoint.return_value = completed_response(text)
            await self.emit(self.event(number))
            await self.settle()
        self.assertEqual([row["status"] for row in self.rows()], ["invalid_answer", "provider_failed"])
        self.assertEqual(self.endpoint.await_count, 2)
        for call in self.app.bot.send_message.await_args_list:
            self.assertNotIn("\U0001f600", call.kwargs["text"])
            self.assertNotIn("\ud800", call.kwargs["text"])

    async def test_help_and_command_menu_explain_private_task_without_ai(self):
        self.app.add_handler(owner_commands.CommandHandler("help", ui.help_command))
        await self.emit(self.event(text="/help"))
        await ui.register_commands(self.app)
        text = self.app.bot.send_message.await_args.kwargs["text"]
        self.assertIn("AI-задача", text)
        self.assertIn("личный чат", text)
        commands = self.app.bot.set_my_commands.await_args.args[0]
        self.assertIn("ask", [command.command for command in commands])
        self.assertEqual(self.app.bot.set_chat_menu_button.await_args.kwargs['menu_button'].type, 'commands')
        self.factory.assert_not_called()

    async def test_native_chat_commands_restore_default_and_owner_with_miniapp_enabled(self):
        with patch.dict(os.environ, {'SECRETARY_MINIAPP_URL':'https://app.example.com/miniapp/'}):
            await ui.register_commands(self.app)
            self.assertIn(ui.BUTTON_MINIAPP,
                {button.text for row in ui.main_keyboard().keyboard for button in row})
            self.assertEqual(ui.miniapp_launch_keyboard().inline_keyboard[0][0].web_app.url,
                             'https://app.example.com/miniapp/')
        calls=self.app.bot.set_chat_menu_button.await_args_list
        self.assertEqual(len(calls),2)
        self.assertNotIn('chat_id',calls[0].kwargs)
        self.assertEqual(calls[1].kwargs['chat_id'],101)
        self.assertTrue(all(call.kwargs['menu_button'].type=='commands' for call in calls))
        self.factory.assert_not_called()

    async def test_bad_owner_does_not_install_a_different_private_chat_override(self):
        for owner in ('', '0', '-1', 'not-an-id', str(2**63), '1'*100):
            with self.subTest(owner=owner):
                self.app.bot.set_chat_menu_button.reset_mock()
                with patch.object(ui,'get_setting',return_value=owner):
                    await ui.register_commands(self.app)
                self.app.bot.set_chat_menu_button.assert_awaited_once()
                self.assertNotIn('chat_id',self.app.bot.set_chat_menu_button.await_args.kwargs)


if __name__ == "__main__":
    unittest.main()
