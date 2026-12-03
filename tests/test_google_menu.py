"""Actual Google menu/state contracts and owner dispatch with synthetic services."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from telegram import Chat, Message, Update, User, Voice

import google_menu as menu
from google_client import Availability, BusyInterval
from google_service import GoogleService
from google_state import GoogleState, GoogleStateError, MailHeader
from owner_context import OwnerContextIdentity
import test_owner_menu as owner_fixture


SENT = datetime(2026, 9, 13, 8, tzinfo=timezone.utc)


class GoogleMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-menu.db"
        self.identity = OwnerContextIdentity(101, 101)
        self.state = GoogleState(lambda: sqlite3.connect(self.path), clock=lambda: 1000.0)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.state.initialize()
        self.account = self.state.configure_account(self.identity, "owner@example.com", verified_email="owner@example.com")
        self.sender = AsyncMock()
        self.client = SimpleNamespace(free_busy=AsyncMock(return_value=Availability(True)),
                                      list_events=AsyncMock(return_value={"items": []}),
                                      get_message=AsyncMock(return_value={"id": "1", "text": "Synthetic body"}),
                                      create_event=AsyncMock(side_effect=self.created),
                                      get_event=AsyncMock())
        self.service = GoogleService(self.client, self.state, self.account,
                                      send_owner=self.sender, current_owner=lambda: 101)
        async def refresh(identity, *, source=None, limit=8, guard=None):
            return tuple(item for item in self.state.recent_mail(self.account, limit=100)
                         if source is None or item.source == source)[:limit]
        async def detail(identity, message_id, *, guard=None):
            message = await self.client.get_message(message_id, format='full')
            header = next(item for item in self.state.recent_mail(self.account, limit=100)
                          if item.message_id == message_id)
            return SimpleNamespace(header=header, text=message.get('text', ''), preview='',
                                   truncated=bool(message.get('bodyTruncated')), unavailable=False)
        self.service.refresh_recent_mail = AsyncMock(side_effect=refresh)
        self.service.mail_detail = AsyncMock(side_effect=detail)
        self.service.summarize_mail = AsyncMock(return_value=SimpleNamespace(
            text='Synthetic explicit summary', cached=False, model='synthetic', truncated=False))
        for target in ("socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Offline test"))
            guard.start()
            self.addCleanup(guard.stop)

    @staticmethod
    def created(event_id, payload):
        return {"id": event_id, "status": "confirmed", **payload}

    def proposal(self):
        return self.state.prepare_calendar(self.account, title="Synthetic meeting",
            start="2026-09-15T10:00:00+03:00", end="2026-09-15T11:00:00+03:00",
            time_zone="Europe/Moscow", confirmation_after_message_id=10)

    async def perform(self, page, text, *, number=11, identity=None, guard=lambda: True):
        return await menu.perform(self.service, identity or self.identity, page, text, bot_id=900,
                                  message_id=number, sent_at=SENT, guard=guard)

    def seed_mail(self, headers):
        self.state.set_cursor(self.account, "100")
        self.state.commit_mail_batch(self.account, expected_cursor="100", next_cursor="200", items=headers)

    async def test_navigation_and_unavailable_home_need_no_network_or_credentials(self):
        self.assertEqual((await self.perform(None, menu.CALENDAR)).mode, "google_calendar")
        self.assertEqual((await self.perform(None, menu.MAIL)).mode, "google_mail")
        self.assertEqual(menu.home("mail", unavailable=True).rows, ())
        self.client.free_busy.assert_not_awaited()
        self.client.get_message.assert_not_awaited()

    async def test_complete_input_previews_free_status_but_never_creates_without_new_confirmation(self):
        page = await self.perform(None, menu.ADD)
        self.assertIn("голосовым", page.text)
        preview = await self.perform(page, "Название: План проекта; завтра с 15:00 до 16:00", number=12)
        self.assertEqual(preview.mode, "google_proposal")
        self.assertIn((menu.CONFIRM,), preview.rows)
        self.assertIn("В календаре это время свободно", preview.text)
        self.assertNotIn("не удаётся проверить календарь", preview.text)
        self.assertEqual(self.state.get_calendar(self.account, preview.proposal_id).status, "awaiting")
        self.client.create_event.assert_not_awaited()
        old = await self.perform(preview, menu.CONFIRM, number=12)
        self.assertIn("устарело", old.text)
        self.client.create_event.assert_not_awaited()
        created = await self.perform(preview, menu.CONFIRM, number=13)
        self.assertIn("добавлено", created.text)
        self.client.create_event.assert_awaited_once()

    async def test_partial_input_collects_details_and_back_discards_draft(self):
        page = await self.perform(None, menu.ADD)
        partial = await self.perform(page, "План проекта")
        self.assertEqual(partial.mode, "google_input")
        self.assertIsNotNone(partial.draft)
        self.assertEqual(self.state.list_calendar(self.identity, self.account), ())
        back = await self.perform(partial, menu.BACK)
        self.assertEqual(back.mode, "google_calendar")
        self.assertIsNone(back.draft)
        stale = await self.perform(back, "завтра в 15:00 на час")
        self.assertEqual(stale.mode, "google_calendar")
        self.assertEqual(self.state.list_calendar(self.identity, self.account), ())

    async def test_named_current_year_date_previews_only_after_explicit_interval(self):
        page = await self.perform(None, menu.ADD)
        partial = await self.perform(page, 'Название: Разбор проекта; 10 октября')
        self.assertEqual(partial.mode, 'google_input')
        self.assertIn('Во сколько удобно?', partial.text)
        self.client.free_busy.assert_not_awaited()
        preview = await self.perform(partial, 'С 15:00 до 16:00', number=12)
        self.assertEqual(preview.mode, 'google_proposal')
        proposal = self.state.get_calendar(self.account, preview.proposal_id)
        self.assertEqual(proposal.start, '2026-10-10T15:00:00+03:00')
        self.assertEqual(proposal.status, 'awaiting')
        self.client.create_event.assert_not_awaited()

    async def test_proposed_duration_owner_preview_preserves_warning_and_requires_fresh_confirmation(self):
        proposal=self.state.prepare_calendar(self.account,title='Встреча',start='2026-10-10T15:00:00+03:00',
            end='2026-10-10T15:30:00+03:00',time_zone='Europe/Moscow',interlocutor_key='dialog-a',
            duration_proposed=True,confirmation_after_message_id=10)
        proposal=self.state.get_calendar(self.account,proposal.proposal_id)
        page=await menu.preview(self.service,self.identity,proposal,lambda:True)
        self.assertIn('Длительность предложена автоматически: 30 минут',page.text)
        self.assertIn('Собеседник её не подтверждал',page.text)
        self.assertIn((menu.CONFIRM,),page.rows)
        self.client.create_event.assert_not_awaited()
        await self.perform(page,menu.CONFIRM,number=10)
        self.client.create_event.assert_not_awaited()
        created=await self.perform(page,menu.CONFIRM,number=11)
        self.assertIn('добавлено',created.text)
        self.client.create_event.assert_awaited_once()

    async def test_busy_preview_cannot_be_confirmed_by_typed_button_label(self):
        proposal = self.proposal()
        self.client.free_busy.return_value = Availability(True, (BusyInterval(proposal.start, proposal.end),))
        preview = await menu.preview(self.service, self.identity, proposal, lambda: True)
        self.assertNotIn((menu.CONFIRM,), preview.rows)
        self.assertIn("занят", preview.text)
        await self.perform(preview, menu.CONFIRM)
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "awaiting")
        self.client.create_event.assert_not_awaited()

    async def test_busy_change_after_preview_returns_reconfirmation_without_insert(self):
        proposal = self.proposal()
        preview = await menu.preview(self.service, self.identity, proposal, lambda: True)
        self.client.free_busy.return_value = Availability(False)
        response = await self.perform(preview, menu.CONFIRM)
        self.assertIn("Событие не создано", response.text)
        stored = self.state.get_calendar(self.account, proposal.proposal_id)
        self.assertEqual((stored.status, stored.revision), ("awaiting", 2))
        self.client.create_event.assert_not_awaited()

    async def test_stale_proposal_list_revision_never_previews_or_confirms_replacement(self):
        proposal = self.proposal()
        listed = await self.perform(None, menu.PROPOSALS)
        self.state.revise_calendar(self.identity, self.account, proposal.proposal_id, 1, bot_id=900,
            message_id=11, title="Revised synthetic", start=proposal.start, end=proposal.end,
            time_zone=proposal.time_zone)
        result = await self.perform(listed, "Встреча 1", number=12)
        self.assertIn("изменилось", result.text)
        self.client.free_busy.assert_not_awaited()

    async def test_private_identity_and_lost_menu_guard_block_all_data_access(self):
        for identity in (OwnerContextIdentity(202, 202), replace(self.identity, chat_type="group"),
                         replace(self.identity, update_kind="business_message")):
            with self.assertRaises((ValueError, GoogleStateError)):
                await self.perform(None, menu.ALL_MAIL, identity=identity)
            with self.assertRaises((ValueError, GoogleStateError)):
                await self.perform(None, menu.AGENDA, identity=identity)
        with self.assertRaisesRegex(ValueError, "google_menu_stale"):
            await self.perform(None, menu.AGENDA, guard=lambda: False)
        self.client.list_events.assert_not_awaited()

    async def test_owner_change_during_mail_read_never_returns_private_body(self):
        self.seed_mail([MailHeader("1", "sender", "subject", "date")])
        listed = await self.perform(None, menu.ALL_MAIL)
        async def full(*args, **kwargs):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
            return {"id": "1", "text": "PRIVATE-SYNTHETIC-BODY"}
        self.client.get_message.side_effect = full
        with self.assertRaises((ValueError, GoogleStateError)):
            await self.perform(listed, "Письмо 1")

    async def test_email_source_filters_bounded_list_and_full_body_stays_ephemeral(self):
        headers = [MailHeader(str(i), "sender", "subject " + str(i), "date",
                              "yandex" if i % 2 else "university") for i in range(20)]
        self.seed_mail(headers)
        listed = await self.perform(None, menu.YANDEX)
        self.assertEqual(len(listed.choices), 8)
        self.assertEqual(listed.source, "yandex")
        self.assertNotIn("[Университет]", listed.text)
        selected_id = dict(listed.choices)["Письмо 1"]
        self.client.get_message.return_value = {"id": selected_id, "text": "First line\nSecond line\tEnd"}
        body = await self.perform(listed, "Письмо 1")
        self.assertIn("First line\nSecond line\tEnd", body.text)
        self.client.get_message.assert_awaited_once_with(selected_id, format="full")
        self.service.summarize_mail.assert_not_awaited()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn("First line", " ".join(db.iterdump()))

    async def test_unicode_lists_and_body_remain_within_telegram_limit(self):
        self.seed_mail([MailHeader(str(i), "😀" * 1000, "😀" * 2000, "date") for i in range(8)])
        listed = await self.perform(None, menu.ALL_MAIL)
        self.assertLessEqual(len(listed.text.encode("utf-16-le")) // 2, 4096)
        self.client.get_message.return_value = {"id": "7", "text": "😀" * 4000}
        body = await self.perform(listed, "Письмо 1")
        self.assertLessEqual(len(body.text.encode("utf-16-le")) // 2, 4096)
        self.assertIn("Показан фрагмент", body.text)
        self.assertEqual(menu.clean("safe\x00\u202eevil\ud800"), "safeevil")

    async def test_undeclared_mail_choice_and_old_grok_buttons_do_not_read_or_create(self):
        listed = menu.GooglePage("google_mail_list", "Synthetic", choices=(("Письмо 1", "known"),))
        await self.perform(listed, "Письмо 8")
        await self.perform(menu.GooglePage("google_input", "Synthetic"), menu.CONFIRM)
        self.client.get_message.assert_not_awaited()
        self.client.create_event.assert_not_awaited()
        self.assertTrue(all("Грок" not in button for button in menu.KEYS))

    async def test_mail_check_uses_actual_ready_status_and_never_claims_success_on_failure(self):
        self.service.poll_mail = AsyncMock(return_value="ready")
        result = await self.perform(menu.home("mail"), menu.CHECK_MAIL)
        self.assertIn("Почта проверена", result.text)
        self.service.poll_mail.return_value = "history_stale"
        result = await self.perform(menu.home("mail"), menu.CHECK_MAIL)
        self.assertIn("не завершена", result.text)

    async def test_mail_body_summary_and_back_preserve_source_and_exact_choices(self):
        self.seed_mail([MailHeader('1', 'sender', 'subject', 'date', 'yandex')])
        listed = await self.perform(None, menu.YANDEX)
        body = await self.perform(listed, 'Письмо 1')
        self.assertIn('subject', body.text)
        self.assertIn('sender', body.text)
        self.assertIn('date', body.text)
        self.service.summarize_mail.assert_not_awaited()
        summary = await self.perform(body, menu.SUMMARIZE_MAIL)
        self.service.summarize_mail.assert_awaited_once()
        call = self.service.summarize_mail.await_args
        self.assertEqual(call.args, (self.identity, '1'))
        self.assertIs(call.kwargs['explicit'], True)
        self.assertIs(await self.perform(summary, menu.BACK), body)
        self.assertIs(await self.perform(body, menu.BACK), listed)
        mail_home = await self.perform(listed, menu.BACK)
        self.assertEqual(mail_home.mode, 'google_mail')
        self.assertIsNone(await self.perform(mail_home, menu.BACK))

    async def test_summary_label_cannot_process_a_message_outside_current_body(self):
        self.seed_mail([MailHeader('1', 'sender', 'subject', 'date')])
        listed = await self.perform(None, menu.ALL_MAIL)
        for page in (menu.home('mail'), listed, menu.home('calendar'),
                     menu.GooglePage('google_mail_body', 'Unavailable', message_id='1')):
            await self.perform(page, menu.SUMMARIZE_MAIL)
        self.service.summarize_mail.assert_not_awaited()

    async def test_owner_changes_during_summary_discard_private_result(self):
        self.seed_mail([MailHeader('1', 'sender', 'subject', 'date')])
        listed = await self.perform(None, menu.ALL_MAIL)
        body = await self.perform(listed, 'Письмо 1')
        async def changed(*args, **kwargs):
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
            return SimpleNamespace(text='PRIVATE', truncated=False)
        self.service.summarize_mail.side_effect = changed
        with self.assertRaises((ValueError, GoogleStateError)):
            await self.perform(body, menu.SUMMARIZE_MAIL)

    async def test_numbered_agenda_choices_open_details_and_back_restores_list(self):
        self.client.list_events.return_value = {'items': [{'summary': 'Synthetic event',
            'description': 'Synthetic details', 'location': 'Synthetic place',
            'start': {'date': '2026-09-15'}, 'end': {'date': '2026-09-16'}}]}
        agenda = await self.perform(None, menu.AGENDA)
        self.assertIn('1️⃣', agenda.text)
        self.assertIn(('Событие 1',), agenda.rows)
        event = await self.perform(agenda, 'Событие 1')
        self.assertIn('Synthetic details', event.text)
        self.assertIs(await self.perform(event, menu.BACK), agenda)
        self.assertEqual((await self.perform(agenda, menu.BACK)).mode, 'google_calendar')


class GoogleOwnerDispatchTests(unittest.IsolatedAsyncioTestCase):
    event = owner_fixture.OwnerMenuTests.event
    emit = owner_fixture.OwnerMenuTests.emit
    until = owner_fixture.OwnerMenuTests.until
    rows = owner_fixture.OwnerMenuTests.rows
    make_application = owner_fixture.OwnerMenuTests.make_application
    label = owner_fixture.OwnerMenuTests.label
    state = owner_fixture.OwnerMenuTests.state
    send = owner_fixture.OwnerMenuTests.send
    click = owner_fixture.OwnerMenuTests.click
    texts = owner_fixture.OwnerMenuTests.texts

    async def asyncSetUp(self):
        await owner_fixture.OwnerMenuTests.asyncSetUp(self)
        self.runtime = owner_fixture.menu_globals["google_runtime"]
        self.google_menu = owner_fixture.menu_globals["google_menu"]
        # Existing discovery fixtures deliberately reload modules under temporary
        # aliases. Bind the retained runtime and the worker's lazy identity import
        # to this fixture's same temporary storage/type; production has one import.
        storage_binding = patch.object(self.runtime.owner_commands, "storage", owner_fixture.storage)
        storage_binding.start()
        self.addCleanup(storage_binding.stop)
        identity_type = self.runtime.GoogleState._identity.__globals__["OwnerContextIdentity"]
        identity_binding = patch("owner_context.OwnerContextIdentity", identity_type)
        identity_binding.start()
        self.addCleanup(identity_binding.stop)
        self.google_state = self.runtime.GoogleState(lambda: sqlite3.connect(self.database))
        self.google_state.initialize()
        identity = self.runtime.OwnerContextIdentity(101, 101)
        self.account = self.google_state.configure_account(identity, "owner@example.com", verified_email="owner@example.com")
        client = SimpleNamespace(list_events=AsyncMock(return_value={"items": []}), close=AsyncMock(),
                                 free_busy=AsyncMock(return_value=Availability(True)))
        self.service = self.runtime.GoogleService(client, self.google_state, self.account,
            send_owner=AsyncMock(), current_owner=lambda: 101)
        self.app.bot_data[self.runtime.RUNTIME_KEY] = self.service
        self.assertIs(self.runtime.current_service(self.app), self.service)

    async def settle(self):
        await owner_fixture.OwnerMenuTests.settle(self)
        tasks = tuple(self.app.bot_data.get("google_menu_tasks", ()))
        if tasks:
            await asyncio.wait_for(asyncio.gather(*tasks), 5)
        await asyncio.sleep(0)

    async def test_only_top_level_google_buttons_can_open_google_from_other_sections(self):
        await self.click("CONTEXT")
        with patch.dict(owner_fixture.menu_globals, {"_google": AsyncMock()}) as patched:
            google = patched["_google"]
            await self.send(self.google_menu.GMAIL)
            google.assert_not_awaited()
        await self.send(self.google_menu.CALENDAR)
        self.assertEqual(self.state().mode, "google_calendar")
        self.endpoint.assert_not_awaited()

    async def test_old_message_id_and_grok_labels_do_not_dispatch_google_work(self):
        await self.send(self.google_menu.CALENDAR, 50)
        await self.send(self.google_menu.AGENDA, 49)
        self.service.client.list_events.assert_not_awaited()
        with patch.dict(owner_fixture.menu_globals, {"_google": AsyncMock()}) as patched:
            await self.click("GROK", 51)
            patched["_google"].assert_not_awaited()
        self.endpoint.assert_not_awaited()

    async def test_back_from_google_roots_reaches_real_main_menu_with_no_network(self):
        for section in (self.google_menu.CALENDAR, self.google_menu.MAIL):
            await self.send(section)
            await self.click('BACK')
            self.assertEqual(self.state().mode, 'home')
            self.assertIsNone(self.state().google_page)
            self.assertIn('Главное меню', self.texts()[-1])
            markup = self.app.bot.send_message.await_args.kwargs['reply_markup']
            labels = {button.text for row in markup.keyboard for button in row}
            self.assertIn(self.label('AI'), labels)
            self.assertIn(self.label('MAIL'), labels)
        self.service.client.list_events.assert_not_awaited()

    async def test_back_from_agenda_returns_calendar_then_main(self):
        await self.send(self.google_menu.CALENDAR)
        await self.send(self.google_menu.AGENDA)
        self.assertEqual(self.state().mode, 'google_agenda')
        await self.click('BACK')
        self.assertEqual(self.state().mode, 'google_calendar')
        await self.click('BACK')
        self.assertEqual(self.state().mode, 'home')
        self.service.client.list_events.assert_awaited_once()

    async def test_back_remains_responsive_while_agenda_is_waiting_and_discards_late_page(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def agenda(*args, **kwargs):
            entered.set()
            await release.wait()
            return {"items": [{"summary": "PRIVATE-LATE-EVENT", "start": {"date": "2026-09-15"},
                               "end": {"date": "2026-09-16"}}]}
        self.service.client.list_events.side_effect = agenda
        await self.send(self.google_menu.CALENDAR)
        await self.send(self.google_menu.AGENDA, settle=False)
        await asyncio.wait_for(entered.wait(), 5)
        try:
            await self.click("BACK", settle=False)
            await self.until(lambda: self.state().mode == "google_calendar")
        finally:
            release.set()
            await self.settle()
        self.assertNotIn("PRIVATE-LATE-EVENT", " ".join(self.texts()))
        self.assertEqual(self.state().mode, "google_calendar")

    async def test_private_and_stopping_gates_prevent_google_open(self):
        await self.send(self.google_menu.CALENDAR, user=202, chat=202)
        self.assertIsNone(self.state())
        self.app.bot_data["owner_stopping"] = True
        await self.send(self.google_menu.CALENDAR)
        self.assertIsNone(self.state())
        self.service.client.list_events.assert_not_awaited()

    def owner_voice(self, number, *, user=101, chat=101, chat_type="private", kind="message"):
        message = Message(number, SENT, Chat(chat, chat_type), from_user=User(user, "Synthetic", False),
            voice=Voice("synthetic-file", f"synthetic-unique-{number}", 1,
                        mime_type="audio/ogg", file_size=1024),
            business_connection_id="synthetic-connection" if kind == "business_message" else None)
        message.set_bot(self.app.bot)
        update = Update(number, **{kind: message})
        update.set_bot(self.app.bot)
        return update

    def voice_context(self):
        return SimpleNamespace(application=self.app, bot=self.app.bot)

    async def voice_input(self):
        await self.send(self.google_menu.CALENDAR)
        await self.send(self.google_menu.ADD)
        self.assertEqual(self.state().mode, "google_input")
        self.assertEqual(self.state().google_generation, self.account.generation)

    async def test_voice_admission_requires_current_input_generation_and_new_message(self):
        hooks = owner_fixture.main
        context = self.voice_context()
        self.assertIsNone(hooks.admit_google_voice(self.owner_voice(20), context))
        await self.voice_input()
        update = self.owner_voice(20)
        state = hooks.admit_google_voice(update, context)
        self.assertIs(self.state(), state)
        self.assertEqual(state.min_message_id, 20)
        self.assertTrue(hooks.current_google_voice(update, context, state))
        self.assertIsNone(hooks.admit_google_voice(update, context))
        self.assertIsNone(hooks.admit_google_voice(self.owner_voice(19), context))
        newer = hooks.admit_google_voice(self.owner_voice(21), context)
        self.assertEqual(newer.min_message_id, 21)
        self.assertFalse(hooks.current_google_voice(update, context, state))

    async def test_voice_expired_mode_generation_owner_or_business_updates_are_rejected(self):
        hooks, context = owner_fixture.main, self.voice_context()
        await self.voice_input()
        for update in (self.owner_voice(20, user=202, chat=202),
                       self.owner_voice(20, chat_type="group"),
                       self.owner_voice(20, kind="business_message"),
                       self.owner_voice(20, kind="edited_message")):
            self.assertIsNone(hooks.admit_google_voice(update, context))
        saved = self.state()
        self.clock = saved.expires_at
        self.assertIsNone(hooks.admit_google_voice(self.owner_voice(20), context))
        self.clock -= 1
        changed = replace(saved, google_generation="different-synthetic-generation")
        self.app.bot_data[owner_fixture.menu_globals["STATE_KEY"]] = changed
        self.assertIsNone(hooks.admit_google_voice(self.owner_voice(20), context))
        self.app.bot_data[owner_fixture.menu_globals["STATE_KEY"]] = replace(saved, mode="google_calendar")
        self.assertIsNone(hooks.admit_google_voice(self.owner_voice(20), context))

    async def test_back_while_transcript_pending_invalidates_details_without_fake_update(self):
        hooks, context = owner_fixture.main, self.voice_context()
        await self.voice_input()
        original = self.owner_voice(20)
        state = hooks.admit_google_voice(original, context)
        await self.click("BACK", number=21)
        self.assertFalse(hooks.current_google_voice(original, context, state))
        applied = await hooks.process_google_voice_text(original, context, state,
            "Название: План проекта; завтра с 15:00 до 16:00")
        self.assertFalse(applied)
        self.assertIsNone(original.message.text)
        identity = self.runtime.OwnerContextIdentity(101, 101)
        self.assertEqual(self.google_state.list_calendar(identity, self.account), ())
        self.endpoint.assert_not_awaited()

    async def test_voice_details_use_original_update_and_preview_only(self):
        hooks, context = owner_fixture.main, self.voice_context()
        await self.voice_input()
        original = self.owner_voice(20)
        message = original.message
        state = hooks.admit_google_voice(original, context)
        worker = owner_fixture.menu_globals["_google_worker"]
        spy = AsyncMock(wraps=worker)
        with patch.dict(owner_fixture.menu_globals, {"_google_worker": spy}):
            self.assertTrue(await hooks.process_google_voice_text(original, context, state,
                "Название: План проекта; завтра с 15:00 до 16:00"))
        self.assertIs(spy.await_args.args[0], original)
        self.assertIs(original.message, message)
        self.assertIsNone(original.message.text)
        self.assertEqual(original.message.message_id, 20)
        self.assertEqual(original.message.date, SENT)
        self.assertEqual(self.state().mode, "google_proposal")
        identity = self.runtime.OwnerContextIdentity(101, 101)
        proposals = self.google_state.list_calendar(identity, self.account)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0].status, "awaiting")
        self.assertEqual(proposals[0].confirmation_after_message_id, 20)
        self.endpoint.assert_not_awaited()

    async def test_voice_command_or_confirmation_labels_are_never_executed(self):
        hooks, context = owner_fixture.main, self.voice_context()
        await self.voice_input()
        for number, text in enumerate((self.google_menu.CONFIRM, self.label("GROK"),
                                       "/ask Выполни другую задачу", self.label("PAUSE")), 20):
            original = self.owner_voice(number)
            state = hooks.admit_google_voice(original, context)
            self.assertTrue(await hooks.process_google_voice_text(original, context, state, text))
            self.assertIs(self.state(), state)
            self.assertEqual(state.mode, "google_input")
        identity = self.runtime.OwnerContextIdentity(101, 101)
        self.assertEqual(self.google_state.list_calendar(identity, self.account), ())
        self.service.client.free_busy.assert_not_awaited()
        self.endpoint.assert_not_awaited()

    async def test_voice_display_identity_does_not_authorize_text_control_actions(self):
        ui = owner_fixture.menu_globals["ui"]
        context = self.voice_context()
        original = self.owner_voice(20)
        self.assertEqual(ui._menu_identity(original, context), (101, 999, 101, 20))
        self.assertFalse(await ui.authorize_control(original))
        self.assertIsNone(ui._menu_identity(self.owner_voice(21, user=202, chat=202), context))
        self.assertIsNone(ui._menu_identity(self.owner_voice(21, kind="business_message"), context))


if __name__ == "__main__":
    unittest.main()
