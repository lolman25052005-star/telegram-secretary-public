"""Pure Google fixtures plus real BusinessRuntime/PTB and temporary SQLite checks."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_business_runtime as base_fixture
import test_dialog_business as dialog_fixture
from calendar_business import BusinessCalendar, CalendarReply
from google_state import GoogleState
from owner_context import OwnerContextIdentity


NOW = datetime(2026, 9, 13, 20, 59, tzinfo=timezone.utc)
FULL = 'Название: Обсуждение проекта; завтра с 15:00 до 16:00'
CANARY = 'PRIVATE_EVENT_TITLE_LOCATION_ATTENDEE_CANARY'


def service_for(store, account):
    return SimpleNamespace(state=store, account=account,
        free_busy=AsyncMock(return_value='free'), send_owner=AsyncMock(),
        client=SimpleNamespace(list_events=AsyncMock(side_effect=AssertionError(CANARY)),
            get_event=AsyncMock(side_effect=AssertionError(CANARY)),
            create_event=AsyncMock(side_effect=AssertionError('No contact insertion'))),
        private_calendar_title=CANARY)


class BusinessCalendarTests(unittest.IsolatedAsyncioTestCase):
    async def test_availability_word_order_checks_same_moscow_interval(self):
        self.service.free_busy.return_value = 'busy'
        for question in ('Ты завтра в 11 свободен?', 'Ты свободен завтра в 11?',
                         'Ты завтра в одиннадцать свободен?'):
            with self.subTest(question=question):
                answer = await self.call(question)
                self.assertEqual(answer.text, 'В это время занято — 14.09.2026, 11:00–11:30 по Москве')
                self.assertNotIn(CANARY, answer.text)
                self.service.free_busy.assert_awaited_with(
                    '2026-09-14T11:00:00+03:00', '2026-09-14T11:30:00+03:00')
        self.assertEqual(self.service.free_busy.await_count, 3)
        self.service.send_owner.assert_not_awaited()
        self.assertEqual(self.proposals(), ())

    async def test_actual_synthetic_voice_transcript_checks_eleven_in_moscow(self):
        self.service.free_busy.return_value='busy'
        response = await self.call('Я могу тебе завтра в одиннадцать позвонить.')
        self.assertIn('11:00–11:30',response.text)
        self.assertIn('В это время занято',response.text)
        self.service.free_busy.assert_awaited_once()
        self.service.send_owner.assert_not_awaited()

    async def test_moscow_hour_followup_and_personal_call_use_real_availability_method(self):
        self.service.free_busy.return_value='busy'
        a = await self.call('Ты завтра свободен в 11?')
        self.assertIn('В это время занято',a.text)
        self.assertIn('11:00–11:30',a.text)
        b = await self.call('А в 14?')
        self.assertIn('14:00–14:30',b.text)
        self.assertIn('14.09.2026',b.text)
        self.service.free_busy.return_value='free'
        c = await self.call('Можно тебе позвонить в 19 часов завтра?')
        self.assertIn('В календаре это время свободно',c.text)
        self.assertIn('19:00–19:30',c.text)
        self.assertNotIn(CANARY,a.text+b.text+c.text)
        self.assertEqual(self.service.free_busy.await_count,3)
        self.service.client.create_event.assert_not_awaited()
        self.service.send_owner.assert_not_awaited()

    async def test_phone_asks_for_missing_day_then_handles_busy_and_academic_questions_remain_separate(self):
        self.service.free_busy.return_value='busy'
        missing=await self.call('Я могу тебе позвонить в 11?')
        self.assertIsNotNone(missing)
        self.assertNotIn('свободен',missing.text)
        self.service.free_busy.assert_not_awaited()
        answer=await self.call('Завтра')
        self.assertIn('В это время занято',answer.text)
        self.assertIsNone(await self.call('Что у нас завтра по парам?'))
        self.assertIsNone(await self.call('Можно позвонить преподавателю по поводу пары?'))
        self.service.free_busy.assert_awaited_once()

    async def test_disconnected_calendar_gives_unknown_for_personal_question_only(self):
        route=BusinessCalendar(lambda:None)
        source=self.message()
        params=dict(message=source,owner_id=101,key=('connection-a',202))
        q='Сможешь завтра встретиться со мной в 21:30?'
        self.assertTrue(route.wants(q,**params))
        response=await route(q,**params,generation=(1,),guard=lambda:True)
        self.assertIn('не удаётся проверить',response.text)
        self.assertNotIn('свободен',response.text)
        self.assertFalse(route.wants('Что у нас завтра по парам?',**params))

    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'calendar.sqlite'
        self.now = NOW.timestamp()
        self.tick = 100.0
        self.connect = lambda: sqlite3.connect(self.path, timeout=1)
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.store = GoogleState(self.connect, clock=lambda: self.now)
        self.store.initialize()
        self.identity = OwnerContextIdentity(101, 101)
        self.account = self.store.configure_account(self.identity, 'synthetic@example.test', verified_email='synthetic@example.test')
        self.service = service_for(self.store, self.account)
        self.route = BusinessCalendar(lambda: self.service, clock=lambda: self.tick)
        self.valid = True
        self.counter = 0

    def message(self, number=None, sent_at=None):
        self.counter += 1
        return SimpleNamespace(message_id=number or self.counter, date=sent_at or NOW + timedelta(seconds=self.counter),
                               chat=SimpleNamespace(id=202))

    async def call(self, text=FULL, *, key=('connection-a', 202), message=None, generation=(0, 0, 1, 1), **extra):
        return await self.route(text, message=message or self.message(), owner_id=101, key=key,
            generation=generation, guard=lambda: self.valid, **extra)

    def proposals(self):
        return self.store.list_calendar(self.identity, self.account)

    async def test_complete_draft_does_not_capture_following_unrelated_talk(self):
        result = await self.call()
        self.assertIn('ещё не подтверждена', result.text)
        self.assertEqual(len(self.proposals()), 1)
        self.assertFalse(self.route.wants('Расскажи анекдот про программиста', message=self.message(), owner_id=101, key=('connection-a', 202)))
        self.assertIsNone(await self.call('Расскажи анекдот про программиста'))
        self.assertEqual(self.service.free_busy.await_count, 1)
        self.assertEqual(self.service.send_owner.await_count, 1)
        self.service.client.create_event.assert_not_awaited()

    async def test_request_for_regulation_on_classes_leaves_calendar_route(self):
        await self.call('Ты завтра свободен?')
        for text in ('Пришли положение о режиме занятий', 'Пришли положение об организации занятий'):
            with self.subTest(text=text):
                self.assertFalse(self.route.wants(text, message=self.message(), owner_id=101, key=('connection-a', 202)))
                self.assertIsNone(await self.call(text))
        self.service.free_busy.assert_not_awaited()
        self.service.send_owner.assert_not_awaited()
        self.assertEqual(self.proposals(), ())

    async def test_academic_timetable_never_uses_owners_freebusy(self):
        for text in ('По расписанию лекция завтра в 10:00?',
                     'Завтра в 10:00 лекция?', 'Где опубликован календарь пересдач?',
                     'На когда перенесли экзамен?', 'Аудитория свободна завтра в 10:00?',
                     'Ты знаешь, свободен ли кабинет для лекции завтра в 15:00?'):
            with self.subTest(text=text):
                await self.call('Ты свободен завтра?')
                self.assertFalse(self.route.wants(text, message=self.message(), owner_id=101, key=('connection-a', 202)))
                self.assertIsNone(await self.call(text))
        self.service.free_busy.assert_not_awaited()
        reply = await self.call('Ты завтра свободен в 12:00 после лекции?')
        self.assertIn('12:00', reply.text)
        self.service.free_busy.assert_awaited_once()
        self.assertEqual(self.proposals(), ())

    async def test_word_date_followup_preserves_draft_then_checks_only_full_interval(self):
        first = await self.call('Встреча «Разбор»')
        self.assertIn('На какую дату', first.text)
        result = await self.call('10 октября')
        self.assertIn('Во сколько удобно?', result.text)
        self.assertEqual(result.text.count('?'), 1)
        await self.call('В 15:00')
        self.assertEqual(self.service.free_busy.await_count, 1)
        self.assertEqual(len(self.proposals()), 1)
        self.assertTrue(self.proposals()[0].duration_proposed)
        result = await self.call('На час')
        self.assertIn('10.10.2026, 15:00–16:00', result.text)
        self.assertEqual(len(self.proposals()), 1)
        self.assertEqual(self.proposals()[0].title, 'Разбор')
        self.assertFalse(self.proposals()[0].duration_proposed)
        self.service.client.create_event.assert_not_awaited()

    async def test_explicit_future_year_reaches_check_but_never_creates_for_contact(self):
        result = await self.call('Встреча «Разбор» 10 октября 2027 в 15:00 на час')
        self.assertIn('10.10.2027', result.text)
        self.assertEqual(self.service.free_busy.await_count, 1)
        self.assertEqual(len(self.proposals()), 1)
        self.service.client.create_event.assert_not_awaited()

    async def test_explicit_correction_supersedes_only_same_contact_proposal(self):
        await self.call()
        first = self.proposals()[0]
        await self.call('Название: Другой контакт; завтра с 13:00 до 14:00', key=('connection-a', 303))
        result = await self.call('Нет, в 17:00 на час')
        self.assertIn('17:00–18:00', result.text)
        self.assertEqual(self.store.get_calendar(self.account, first.proposal_id).status, 'cancelled')
        remaining = self.proposals()
        self.assertEqual(len(remaining), 2)
        self.assertEqual({p.title for p in remaining}, {'Обсуждение проекта', 'Другой контакт'})
        self.assertEqual(self.service.send_owner.await_count, 3)

    async def test_cancel_stops_local_collection_and_cancels_exact_unstarted_proposal(self):
        await self.call()
        proposal = self.proposals()[0]
        reply = await self.call('Передумал')
        self.assertIn('снято', reply.text)
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, 'cancelled')
        self.assertEqual(self.proposals(), ())
        self.assertFalse(self.route.wants('Что думаешь о фильме?', message=self.message(), owner_id=101, key=('connection-a', 202)))
        self.assertEqual(self.service.free_busy.await_count, 1)

    async def test_busy_session_can_accept_alternative_or_exit_to_regular_talk(self):
        self.service.free_busy.return_value = 'busy'
        first = await self.call()
        self.assertIn('В это время занято', first.text)
        self.assertEqual(self.proposals(), ())
        second = await self.call('С 17:00 до 18:00')
        self.assertIn('17:00–18:00', second.text)
        self.assertFalse(self.route.wants('Лучше обсудим фильм', message=self.message(), owner_id=101, key=('connection-a', 202)))

    async def test_topic_change_inside_burst_does_not_resume_old_meeting(self):
        await self.call()
        old = self.proposals()[0]
        first, second = self.message(), self.message()
        turns = (('Обсудим новый фильм', first), ('В 17:00 на час', second))
        self.assertFalse(self.route.wants('unused', message=second, owner_id=101,
                                         key=('connection-a', 202), turns=turns))
        self.assertIsNone(await self.call('unused', message=second, turns=turns))
        self.assertEqual(self.proposals()[0].proposal_id, old.proposal_id)
        self.assertEqual(self.service.free_busy.await_count, 1)

    async def test_explicit_cancel_works_after_context_was_cleared(self):
        await self.call()
        proposal = self.proposals()[0]
        self.assertFalse(self.route.wants('Обсудим фильм', message=self.message(),
                                         owner_id=101, key=('connection-a', 202)))
        self.assertFalse(self.route.wants('Отмена', message=self.message(),
                                         owner_id=101, key=('connection-a', 202)))
        reply = await self.call('Отмени встречу')
        self.assertIn('снято', reply.text)
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, 'cancelled')
        self.assertEqual(self.service.free_busy.await_count, 1)

    async def test_each_turn_uses_its_own_timestamp_across_moscow_midnight(self):
        before = self.message(1, NOW)
        after = self.message(2, NOW + timedelta(minutes=2))
        turns = (('Свободен завтра с 15:00 до 16:00?', before), ('Название: Разбор проекта', after))
        result = await self.call('combined text is not the extraction source', message=after, turns=turns)
        self.assertEqual(result.message_ids, (1, 2))
        self.assertEqual(datetime.fromisoformat(self.proposals()[0].start), datetime(2026, 9, 14, 12, tzinfo=timezone.utc))
        self.assertIn('14.09.2026', result.text)

    async def test_real_correction_after_midnight_uses_new_messages_relative_day(self):
        before = self.message(1, NOW)
        after = self.message(2, NOW + timedelta(minutes=2))
        turns = ((FULL, before), ('Нет, завтра', after))
        result = await self.call(FULL, message=after, turns=turns)
        self.assertEqual(datetime.fromisoformat(self.proposals()[0].start), datetime(2026, 9, 15, 12, tzinfo=timezone.utc))
        self.assertIn('15.09.2026', result.text)

    async def test_same_second_details_are_not_treated_as_duplicate_messages(self):
        first, second = self.message(1, NOW), self.message(2, NOW)
        result = await self.call(FULL, message=second, turns=(('Свободен завтра с 15:00 до 16:00?', first), ('Название: Проект', second)))
        self.assertEqual(result.message_ids, (1, 2))
        self.assertEqual(self.proposals()[0].title, 'Проект')

    async def test_unrelated_burst_message_is_not_consumed_by_calendar(self):
        first, second = self.message(1), self.message(2)
        result = await self.call(FULL, message=second, turns=((FULL, first), ('Расскажи анекдот', second)))
        self.assertEqual(result.message_ids, (1,))

    async def test_missing_or_ambiguous_interval_does_not_query_google(self):
        for text in ('Давай встретимся', 'Встреча 15.09', 'Встреча завтра вечером', 'Встреча завтра в 15:00 или 16:00 на час'):
            self.route.sessions.clear()
            reply = await self.call(text)
            self.assertNotIn('Можно ответить голосовым', reply.text)
            self.assertEqual(reply.text.count('?'), 1)
        self.service.free_busy.assert_not_awaited()
        self.assertEqual(self.proposals(), ())

    async def test_class_task_does_not_become_calendar_availability_or_query(self):
        for text in ('Сможешь помочь на паре завтра?', 'Помоги на паре завтра в 15:00',
                     'Сможешь помочь на паре, приди лично завтра'):
            with self.subTest(text=text):
                self.route.sessions.clear()
                self.assertIsNone(await self.call(text))
        # A new help topic must also leave an unfinished calendar conversation.
        await self.call('Ты завтра свободен?')
        self.assertIsNone(await self.call('Сможешь помочь на паре завтра?'))
        self.service.free_busy.assert_not_awaited()
        self.assertEqual(self.proposals(), ())

    async def test_free_invitation_checks_visible_thirty_minutes_then_awaits_owner(self):
        result = await self.call('Встреча 10 октября в 15:00')
        self.assertNotIn('?', result.text)
        self.assertIn('В календаре это время свободно', result.text)
        self.assertIn('15:00–15:30', result.text)
        self.assertEqual(result.text.count('15:00–15:30'), 1)
        self.assertIn('ещё не подтверждена', result.text)
        proposal = self.proposals()[0]
        self.assertEqual(proposal.title, 'Встреча')
        self.assertEqual(proposal.start, '2026-10-10T15:00:00+03:00')
        self.assertEqual(proposal.end, '2026-10-10T15:30:00+03:00')
        self.assertTrue(proposal.duration_proposed)
        self.assertEqual(proposal.status, 'awaiting')
        notice = self.service.send_owner.call_args.args[0]
        self.assertIn('Длительность предложена автоматически: 30 минут', notice)
        self.assertIn('Собеседник её не подтверждал', notice)
        self.service.client.create_event.assert_not_awaited()

    async def test_screenshot_questions_return_actual_verdict_and_never_propose_busy_or_unknown(self):
        for invitation, text, start in (
            (False, 'Ты завтра свободен в 11:00?', '11:00'),
            (True, 'Сможешь завтра встретиться со мной в21:30?', '21:30'),
        ):
            for index, verdict in enumerate(('free', 'busy', 'unknown')):
                with self.subTest(invitation=invitation, verdict=verdict):
                    key = ('connection-a', 400 + 10 * invitation + index)
                    self.service.free_busy.return_value = verdict
                    self.service.send_owner.reset_mock()
                    reply = await self.call(text, key=key)
                    self.service.free_busy.assert_awaited_with(
                        '2026-09-14T' + start + ':00+03:00',
                        '2026-09-14T' + ('11:30' if start == '11:00' else '22:00') + ':00+03:00')
                    own = [p for p in self.proposals() if p.interlocutor_key == json.dumps((101, *key), separators=(',', ':'))]
                    self.assertEqual(len(own), int(invitation and verdict == 'free'))
                    self.assertEqual(self.service.send_owner.await_count, int(invitation and verdict == 'free'))
                    self.assertNotIn(CANARY, reply.text)
                    self.assertNotIn('весь день', reply.text)
                    self.assertNotIn('?', reply.text)
                    if verdict == 'unknown':
                        self.assertIn('не удаётся проверить календарь', reply.text)
                        self.assertNotIn(start, reply.text)
                        self.assertNotIn('свободно', reply.text)
                    else:
                        self.assertIn('14.09.2026', reply.text)
                        self.assertIn(start, reply.text)
                        self.assertEqual(reply.text.count(start+'–'+('11:30' if start == '11:00' else '22:00')), 1)
                        self.assertIn('В календаре это время свободно' if verdict == 'free' else 'В это время занято', reply.text)
                    if not invitation or verdict != 'free':
                        self.assertNotIn('Предложение сохранил', reply.text)
        self.service.client.create_event.assert_not_awaited()
        self.service.client.list_events.assert_not_awaited()
        self.service.client.get_event.assert_not_awaited()

    async def test_availability_missing_time_asks_one_short_question_then_checks_no_proposal(self):
        first = await self.call('Ты завтра свободен?')
        self.assertEqual(first.text.count('?'), 1)
        self.assertEqual(first.text, 'Во сколько проверить?')
        self.assertNotIn('часовом поясе', first.text)
        self.service.free_busy.assert_not_awaited()
        reply = await self.call('В 11:00')
        self.assertIn('11:00–11:30', reply.text)
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()
        self.service.client.create_event.assert_not_awaited()

    async def test_availability_explicit_interval_does_not_require_meeting_title(self):
        reply = await self.call('Завтра с 11:00 до 12:00 ты занят?')
        self.assertIn('11:00–12:00', reply.text)
        self.assertNotIn('назвать', reply.text)
        self.assertNotIn('30 минут', reply.text)
        self.assertNotIn('?', reply.text)
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()

    async def test_availability_can_become_explicit_invitation_after_separate_check(self):
        await self.call('Ты завтра свободен в 11:00?')
        self.assertEqual(self.proposals(), ())
        reply = await self.call('Давай встретимся')
        self.assertIn('Предложение сохранил', reply.text)
        self.assertEqual(len(self.proposals()), 1)
        self.assertEqual(self.proposals()[0].start, '2026-09-14T11:00:00+03:00')
        self.service.client.create_event.assert_not_awaited()

    async def test_availability_followup_keeps_source_date_across_moscow_midnight(self):
        before, after = self.message(1, NOW), self.message(2, NOW + timedelta(minutes=2))
        reply = await self.call('unused', message=after,
            turns=(('Ты завтра свободен?', before), ('В 11:00', after)))
        self.assertIn('14.09.2026', reply.text)
        self.service.free_busy.assert_awaited_once_with('2026-09-14T11:00:00+03:00', '2026-09-14T11:30:00+03:00')
        self.assertEqual(reply.message_ids, (1, 2))
        self.assertEqual(self.proposals(), ())

    async def test_changed_time_cancels_old_proposal_even_when_replacement_busy_or_unknown(self):
        for index, verdict in enumerate(('busy', 'unknown')):
            with self.subTest(verdict=verdict):
                key = ('connection-a', 500 + index)
                self.service.free_busy.return_value = 'free'
                await self.call(key=key)
                old = next(p for p in self.proposals() if p.interlocutor_key == json.dumps((101, *key), separators=(',', ':')))
                self.service.free_busy.return_value = verdict
                reply = await self.call('Нет, в 17:00 на час', key=key)
                self.assertEqual(self.store.get_calendar(self.account, old.proposal_id).status, 'cancelled')
                self.assertNotIn('Предложение сохранил', reply.text)
                self.assertFalse(self.store.confirm_calendar(self.identity, self.account, old.proposal_id,
                    old.revision, bot_id=900, message_id=50 + index))
        self.service.client.create_event.assert_not_awaited()

    async def test_readonly_availability_preserves_previous_proposal_even_when_other_time_busy(self):
        await self.call()
        old = self.proposals()[0]
        self.service.free_busy.return_value = 'busy'
        reply = await self.call('А завтра в 17:00 ты свободен?')
        self.assertIn('В это время занято', reply.text)
        self.assertEqual(self.proposals()[0].proposal_id, old.proposal_id)
        self.assertEqual(self.proposals()[0].status, 'awaiting')
        self.assertEqual(self.service.send_owner.await_count, 1)

    async def test_correction_cancellation_requires_fresh_authorization(self):
        await self.call()
        old = self.proposals()[0]
        reply = await self.call('Нет, в 17:00 на час', authorize=AsyncMock(return_value=False))
        self.assertEqual(reply.text, '')
        self.assertEqual(self.store.get_calendar(self.account, old.proposal_id).status, 'awaiting')
        self.assertEqual(self.service.free_busy.await_count, 1)

    async def test_correction_preserves_other_dialog_and_creation_already_started(self):
        await self.call()
        old = self.proposals()[0]
        self.assertTrue(self.store.confirm_calendar(self.identity, self.account, old.proposal_id,
            old.revision, bot_id=900, message_id=10))
        self.assertIsNotNone(self.store.claim_calendar_creation(self.account, old.proposal_id, old.revision))
        await self.call(key=('connection-a', 303))
        other = next(p for p in self.proposals() if p.proposal_id != old.proposal_id)
        self.service.free_busy.return_value = 'busy'
        await self.call('Нет, в 17:00 на час')
        self.assertEqual(self.store.get_calendar(self.account, old.proposal_id).status, 'creating')
        self.assertEqual(self.store.get_calendar(self.account, other.proposal_id).status, 'awaiting')

    async def test_explicit_duration_is_never_replaced_with_proposed_thirty_minutes(self):
        await self.call('Встреча «Разбор» 10 октября в 15:00 на 2 часа')
        proposal=self.proposals()[0]
        self.assertEqual(proposal.end,'2026-10-10T17:00:00+03:00')
        self.assertFalse(proposal.duration_proposed)
        self.assertNotIn('предложена автоматически',self.service.send_owner.call_args.args[0])

    async def test_rate_limit_survives_completed_drafts_topic_changes_and_is_per_contact(self):
        for index in range(3):
            await self.call(f'Название: Встреча {index}; завтра с 15:00 до 16:00')
            self.route.wants('Поговорим про фильм', message=self.message(), owner_id=101, key=('connection-a', 202))
        fourth = await self.call()
        self.assertIn('Попробуй чуть позже', fourth.text)
        self.assertEqual(self.service.free_busy.await_count, 3)
        await self.call(key=('connection-a', 303))
        self.assertEqual(self.service.free_busy.await_count, 4)
        self.tick += 601
        await self.call()
        self.assertEqual(self.service.free_busy.await_count, 5)

    async def test_only_one_check_per_contact_and_two_global_checks_without_queue(self):
        entered = asyncio.Queue()
        release = asyncio.Event()
        async def blocked(start, end):
            await entered.put(True)
            await release.wait()
            return 'busy'
        self.service.free_busy.side_effect = blocked
        first = asyncio.create_task(self.call())
        await entered.get()
        same_contact = await self.call('С 17:00 до 18:00')
        self.assertIn('Попробуй чуть позже', same_contact.text)
        other = asyncio.create_task(self.call(key=('connection-a', 303)))
        await entered.get()
        third_contact = await self.call(key=('connection-a', 404))
        self.assertIn('Попробуй чуть позже', third_contact.text)
        self.assertEqual(self.service.free_busy.await_count, 2)
        release.set()
        first_result, other_result = await asyncio.gather(first, other)
        self.assertEqual(first_result.text, '')
        self.assertIn('занят', other_result.text)
        self.assertEqual(self.route.active, set())

    async def test_untrusted_error_verdict_cannot_leak_calendar_metadata(self):
        self.service.free_busy.return_value = {'verdict': 'busy', 'summary': CANARY, 'location': CANARY, 'attendees': [CANARY]}
        reply = await self.call()
        self.assertNotIn(CANARY, reply.text)
        self.assertIn('не удаётся проверить календарь', reply.text)
        self.assertEqual(self.proposals(), ())
        self.service.client.list_events.assert_not_awaited()
        self.service.client.get_event.assert_not_awaited()
        self.service.send_owner.assert_not_awaited()

    async def test_stale_account_or_guard_after_google_prevents_proposal_and_notice(self):
        async def stale(start, end):
            self.valid = False
            return 'free'
        self.service.free_busy.side_effect = stale
        self.assertEqual((await self.call()).text, '')
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()

    async def test_fresh_authorization_denial_after_google_prevents_preparation(self):
        authorize = AsyncMock(return_value=False)
        self.assertEqual((await self.call(authorize=authorize)).text, '')
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()

    async def test_cancellation_requires_fresh_business_authorization(self):
        await self.call()
        proposal = self.proposals()[0]
        reply = await self.call('Отмени встречу', authorize=AsyncMock(return_value=False))
        self.assertEqual(reply.text, '')
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, 'awaiting')
        self.assertEqual(self.service.free_busy.await_count, 1)

    async def test_owner_notification_failure_does_not_duplicate_proposal_or_retry(self):
        self.service.send_owner.side_effect = RuntimeError(CANARY)
        result = await self.call()
        self.assertEqual(len(self.proposals()), 1)
        self.assertNotIn(CANARY, result.text)
        self.assertIsNone(await self.call('Да, подтверждаю'))
        self.assertEqual(self.service.send_owner.await_count, 1)


class BusinessCalendarRuntimeTests(unittest.IsolatedAsyncioTestCase):
    deleted_event = base_fixture.BusinessDispatchTests.deleted_event
    emit = base_fixture.BusinessDispatchTests.emit
    settle = base_fixture.BusinessDispatchTests.settle
    replies = base_fixture.BusinessDispatchTests.replies
    notices = base_fixture.BusinessDispatchTests.notices
    cleanup_runtime = base_fixture.BusinessDispatchTests.cleanup_runtime
    wait_until = base_fixture.BusinessDispatchTests.wait_until
    new_runtime = dialog_fixture.DialogBusinessTests.new_runtime
    key = dialog_fixture.DialogBusinessTests.key
    intake = dialog_fixture.DialogBusinessTests.intake
    advance = dialog_fixture.DialogBusinessTests.advance
    flush = dialog_fixture.DialogBusinessTests.flush
    change = dialog_fixture.DialogBusinessTests.change

    async def asyncSetUp(self):
        await dialog_fixture.DialogBusinessTests.asyncSetUp(self)
        self.now = NOW.timestamp()
        self.google_state = GoogleState(lambda: sqlite3.connect(self.database, timeout=1), clock=lambda: self.now)
        self.google_state.initialize()
        self.owner_identity = OwnerContextIdentity(101, 101)
        self.account = self.google_state.configure_account(self.owner_identity, 'synthetic@example.test', verified_email='synthetic@example.test')
        self.service = service_for(self.google_state, self.account)
        self.calendar = BusinessCalendar(lambda: self.service, clock=lambda: self.tick)
        self.runtime.calendar_reply = self.calendar

    def event(self, *args, **kwargs):
        kwargs.setdefault('date', NOW)
        return dialog_fixture.DialogBusinessTests.event(self, *args, **kwargs)

    def proposals(self):
        return self.google_state.list_calendar(self.owner_identity, self.account)

    async def start_check(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def blocked(start, end):
            started.set()
            await release.wait()
            return 'free'
        self.service.free_busy.side_effect = blocked
        await self.emit(self.event(text=FULL))
        await self.intake()
        self.advance()
        await asyncio.wait_for(started.wait(), 5)
        return release

    async def test_calendar_uses_no_ai_semaphore_and_no_normal_or_grok_provider(self):
        class ForbiddenSlot:
            async def __aenter__(self):
                raise AssertionError('Calendar tried to acquire AI slot')
            async def __aexit__(self, *args):
                return False
        self.runtime.ai_slots = ForbiddenSlot()
        await self.emit(self.event(text=FULL))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.analyze.assert_not_called()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('ещё не подтверждена', self.replies()[0]['text'])

    async def test_calendar_is_neutral_in_every_grok_style_and_later_talk_keeps_grok(self):
        for index, style in enumerate(('mock', 'aggressive', 'aggressive_mock')):
            chat = 202 + index
            self.memory.ensure_dialog(self.key(chat), 'Synthetic')
            self.change(chat, style=style)
            await self.emit(self.event(index * 2 + 1, FULL, chat_id=chat))
            await self.flush()
            reply = self.replies()[-1]['text']
            self.assertIn('ещё не подтверждена', reply)
            self.assertNotIn(CANARY, reply)
            await self.emit(self.event(index * 2 + 2, 'Расскажи анекдот про программиста', chat_id=chat, date=NOW + timedelta(seconds=1)))
            await self.flush()
            self.assertEqual(self.dialog_ai.await_args.args[0].grok_mode, style)
        self.assertEqual(self.service.free_busy.await_count, 3)
        self.assertEqual(self.dialog_ai.await_count, 3)

    async def test_burst_preserves_pre_midnight_relative_date_and_leaves_other_topic_for_ai(self):
        await self.emit(self.event(1, 'Свободен завтра с 15:00 до 16:00?', date=NOW))
        await self.emit(self.event(2, 'Название: Разбор проекта', date=NOW + timedelta(minutes=2)))
        await self.emit(self.event(3, 'Расскажи анекдот', date=NOW + timedelta(minutes=2)))
        await self.flush()
        self.assertEqual(datetime.fromisoformat(self.proposals()[0].start), datetime(2026, 9, 14, 12, tzinfo=timezone.utc))
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Расскажи анекдот')
        self.assertEqual(len(self.replies()), 2)

    async def test_mixed_academic_and_availability_questions_get_both_routes(self):
        for index, text in enumerate((
                'Когда лекция? Ты свободен завтра в 15:00?',
                'Ты свободен завтра в 15:00? Когда лекция?')):
            with self.subTest(text=text):
                before = len(self.replies())
                await self.emit(self.event(index + 1, text, chat_id=202 + index))
                await self.flush()
                self.assertEqual(len(self.replies()), before + 2)
                self.assertIn('15:00', self.replies()[before]['text'])
                self.assertEqual(self.dialog_ai.await_args.args[0].text, 'Когда лекция?')
        self.assertEqual(self.service.free_busy.await_count, 2)
        self.assertEqual(self.proposals(), ())

    async def test_private_calendar_canary_never_enters_reply_memory_summary_or_ai(self):
        self.service.free_busy.return_value = 'busy'
        await self.emit(self.event(text=FULL))
        await self.flush()
        await self.emit(self.event(2, 'Объясни термин', date=NOW + timedelta(seconds=1)))
        await self.flush()
        self.service.client.list_events.assert_not_awaited()
        snapshot = self.memory.snapshot(self.key())
        self.assertNotIn(CANARY, repr(snapshot))
        self.assertNotIn(CANARY, repr(self.dialog_ai.await_args))
        self.assertNotIn(CANARY, repr(self.bot.send_message.await_args_list))
        self.assertNotIn(CANARY, snapshot.summary)

    async def test_owner_pause_during_google_suppresses_reply_proposal_and_notice(self):
        release = await self.start_check()
        await self.emit(self.event(2, 'Я отвечу сам', owner=True, date=NOW + timedelta(seconds=1)))
        release.set()
        await self.settle()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()

    async def test_exclusion_and_control_revision_during_google_suppress_stale_data(self):
        release = await self.start_check()
        self.change(excluded=True)
        release.set()
        await self.settle()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())

    async def test_connection_change_event_during_google_suppresses_stale_result(self):
        release = await self.start_check()
        self.runtime.connection_changed(self.connection)
        release.set()
        await self.settle()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())

    async def test_reconnected_google_account_during_request_drops_old_result(self):
        release = await self.start_check()
        self.account = self.google_state.configure_account(self.owner_identity,
            'synthetic@example.test', verified_email='synthetic@example.test')
        release.set()
        await self.settle()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()

    async def test_real_contact_cancels_only_its_unstarted_proposal(self):
        await self.emit(self.event(text=FULL))
        await self.flush()
        proposal = self.proposals()[0]
        await self.emit(self.event(2, 'Передумал', date=NOW + timedelta(seconds=1)))
        await self.flush()
        self.assertEqual(self.google_state.get_calendar(self.account, proposal.proposal_id).status, 'cancelled')
        self.assertIn('снято', self.replies()[-1]['text'])
        self.assertEqual(self.service.free_busy.await_count, 1)
        self.assertEqual(self.service.send_owner.await_count, 1)
        self.service.client.create_event.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()

    async def test_rights_revoked_without_change_update_are_rechecked_after_google(self):
        async def revoked(start, end):
            self.connection.rights.can_reply = False
            return 'free'
        self.service.free_busy.side_effect = revoked
        await self.emit(self.event(text=FULL))
        await self.flush()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())
        self.service.send_owner.assert_not_awaited()

    async def test_rights_change_during_owner_notice_prevents_contact_delivery(self):
        async def notice(text):
            self.connection.rights.can_reply = False
        self.service.send_owner.side_effect = notice
        await self.emit(self.event(text=FULL))
        await self.flush()
        self.assertEqual(self.replies(), [])
        self.assertEqual(len(self.proposals()), 1)

    async def test_stale_freebusy_result_is_not_delivered_after_slow_notice(self):
        async def notice(text):
            self.tick += 31
        self.service.send_owner.side_effect = notice
        await self.emit(self.event(text=FULL))
        await self.flush()
        self.assertEqual(self.replies(), [])

    async def test_google_failure_never_falls_through_to_grok_guess(self):
        self.service.free_busy.side_effect = RuntimeError(CANARY)
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.change(style='aggressive')
        await self.emit(self.event(text=FULL))
        await self.flush()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.proposals(), ())
        self.dialog_ai.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
