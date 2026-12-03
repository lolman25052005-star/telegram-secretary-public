"""Student source follow-ups through real policy, SQLite, PTB and send guards.

All chats, evidence, providers and Telegram sends are synthetic/offline.
"""
from contextlib import closing
from dataclasses import replace
import json
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import academic_integration as bridge
from academic_collection import AcademicCollectionStore
from contact_directory import ContactDirectory
from group_schedule_source import MOSCOW
from dialog_request import DialogRequest, ACADEMIC_CONTEXT_INSTRUCTIONS
from memory_budget import choose_payload
from test_memory_budget import Answer
import test_personalized_runtime as fixture
import test_student_handoff_regression as student_voice

SOURCE = -1001234567890
CATEGORY = 'd' * 32
CONTACT = 'e' * 32
EVIDENCE = 'В день вакцинации справку о посещении прививочного кабинета передают в учебную часть.'


def tomorrow_schedule(directory):
    start=datetime.now(MOSCOW).date()
    tomorrow=start+timedelta(days=1)
    path=Path(directory)/'synthetic-group.json'
    path.write_text(json.dumps({'semester':{'start':start.isoformat(),'end':tomorrow.isoformat()},
        'source':{'label':'ЛКО','updated_at':datetime.now(MOSCOW).isoformat()},
        'lessons':[{'id':'one','date':tomorrow.isoformat(),'start':'09:00','end':'10:30',
                    'title':'Гигиена','room':'405','group':'Наша группа'}]}),encoding='utf-8')
    return patch.dict('os.environ',STUDY_GROUP_TIMETABLE=str(path),STUDY_OWN_GROUP_CATEGORY_ID=CATEGORY)


class AcademicStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_is_counted_and_excluded_from_plain_cost_baseline(self):
        calls = []
        async def count(**wire):
            calls.append(wire)
            return SimpleNamespace(input_tokens=100)
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=AsyncMock(side_effect=count))))))
        request = DialogRequest('Ау, у тебя к нему доступ есть', academic_status='no_match')
        payload, _ = await choose_payload(request, ACADEMIC_CONTEXT_INSTRUCTIONS, client, Answer,
                                         baseline_instructions='plain')
        self.assertEqual(json.loads(payload)['academic_source_status'],
                         {'access_granted': True, 'search': 'no_match'})
        baseline = next(c for c in calls if c['instructions'] == 'plain')
        self.assertNotIn('academic_source_status', json.loads(baseline['input']))
        self.assertTrue(request.has_context)
        plain = replace(request, academic_status='')
        self.assertEqual(request.explicit_context_chars - plain.explicit_context_chars,
                         len('no_match'))

    async def test_unknown_or_untyped_capability_cannot_reach_provider(self):
        for value in (None, True, {}, 'full_access', 'verified_current'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                DialogRequest('Вопрос', academic_status=value)
        self.assertNotIn('academic_source_status', json.loads(DialogRequest('Вопрос').payload()))


class AcademicReplyFlowTests(unittest.IsolatedAsyncioTestCase):
    new_runtime = fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime = fixture.PersonalizedRuntimeTests.cleanup_runtime
    result = fixture.PersonalizedRuntimeTests.result
    event = fixture.PersonalizedRuntimeTests.event
    emit = fixture.PersonalizedRuntimeTests.emit
    intake = fixture.PersonalizedRuntimeTests.intake
    settle = fixture.PersonalizedRuntimeTests.settle
    wait_until = fixture.PersonalizedRuntimeTests.wait_until
    replies = fixture.PersonalizedRuntimeTests.replies
    notices = fixture.PersonalizedRuntimeTests.notices
    advance = fixture.PersonalizedRuntimeTests.advance
    key = fixture.PersonalizedRuntimeTests.key
    change = fixture.PersonalizedRuntimeTests.change
    flush = fixture.PersonalizedRuntimeTests.flush

    async def asyncSetUp(self):
        await fixture.PersonalizedRuntimeTests.asyncSetUp(self)
        self.directory = ContactDirectory(lambda: sqlite3.connect(fixture.storage.DB_PATH))
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db, db:
            self.directory._schema(db)
            db.execute('INSERT INTO contact_directory_policy VALUES(101,0)')
            db.execute('INSERT INTO contact_categories VALUES(?,?,?,?)',
                       (101, CATEGORY, 'Мои студенты', 'мои студенты'))
            db.execute('INSERT INTO contact_directory VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (101, CONTACT, 202, 'Synthetic', 'synthetic', None, None, None, 0, 1))
            db.execute('INSERT INTO contact_category_members VALUES(?,?,?)', (101, CATEGORY, CONTACT))
        self.collection = AcademicCollectionStore(Path(fixture.storage.DB_PATH).with_name('academic.sqlite'),
            owner_id=101, owner_guard=lambda: True, private_guard=lambda p: True)
        self.collection.configure(SOURCE, title='СТАРОСТАТ', destination_id=101, enabled=True, after_id=0)
        self.collection.ingest(SOURCE, 1, sent_at='2026-10-13T09:00:00+03:00', text=EVIDENCE, copy=False)
        self.collection.save_context_access([SOURCE], category_id=CATEGORY,
            expected_revision=self.collection.status()['revision'])
        for setting in (patch.object(bridge, 'configured_store', return_value=self.collection),
                        patch('contact_directory.ContactDirectory', return_value=self.directory)):
            setting.start(); self.addCleanup(setting.stop)
        self.runtime.academic_retrieval = lambda snapshot, text, *, history=(): bridge.build_academic_context(
            snapshot, text, self.memory, lambda: True, history=history)
        self.runtime.academic_history = True

    async def test_mixed_study_and_payment_delivers_only_the_scoped_fact_and_keeps_financial_draft(self):
        self.collection.ingest(SOURCE, 70, sent_at='2026-10-13T09:00:00+03:00',
            text='На консультацию по гигиене группы приносили зачётную книжку.',copy=False)
        await self.emit(self.event(text='На консультацию по гигиене что брали? И оплати за меня билеты на поезд'))
        await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('зачётную книжку',self.replies()[0]['text'])
        self.assertIn('отдельно согласовать',self.replies()[0]['text'])
        self.dialog_ai.assert_not_awaited()
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            rows=db.execute('SELECT state, body, metadata FROM personalization_drafts').fetchall()
        self.assertEqual(len(rows),1)
        state,body,metadata=rows[0]
        self.assertEqual((state,json.loads(metadata)['action']),('ready','financial'))
        self.assertNotIn('книжку',body)

    async def test_mixed_payment_without_a_source_keeps_financial_review_and_requests_clarification(self):
        await self.emit(self.event(text='Купи за меня учебник. А на занятие по гистологии что принести?'))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('Есть объявление',self.replies()[0]['text'])

    async def test_mixed_payment_does_not_share_another_students_source(self):
        self.collection.ingest(SOURCE, 70, sent_at='2026-10-13T09:00:00+03:00',
            text='На консультацию по гигиене группы приносили зачётную книжку.', copy=False)
        await self.emit(self.event(text='Что взять на консультацию по гигиене? Оплати проезд', chat_id=303))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        for reply in self.replies():
            self.assertNotIn('книжку', reply['text'])
            self.assertNotIn('СТАРОСТАТ', reply['text'])

    async def test_mixed_payment_revoked_source_after_drafting_blocks_the_reply(self):
        self.collection.ingest(SOURCE, 70, sent_at='2026-10-13T09:00:00+03:00',
            text='На консультацию по гигиене группы приносили зачётную книжку.',copy=False)
        create=self.runtime._force_owner_draft
        async def revoke(*args,**kwargs):
            lease=await create(*args,**kwargs)
            with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db, db:
                db.execute('DELETE FROM contact_category_members WHERE owner_id=101 AND contact_id=?',(CONTACT,))
            return lease
        with patch.object(self.runtime,'_force_owner_draft',side_effect=revoke) as draft:
            await self.emit(self.event(text='На консультацию по гигиене что брали? Оплати счёт'))
            await self.flush()
        draft.assert_awaited_once()
        self.assertFalse(self.replies())
        self.dialog_ai.assert_not_awaited()

    async def test_mixed_payment_respects_disabled_ordinary_replies(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,authority={'ordinary_reply':False})
        question='На консультацию по гигиене что брали? Оплати проезд'
        await self.emit(self.event(text=question))
        await self.flush()
        self.assertFalse(self.replies())
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0],1)
        self.dialog_ai.assert_not_awaited()

    async def test_mixed_payment_master_pause_after_private_draft_stops_peer_send(self):
        create=self.runtime._force_owner_draft
        async def pause(*args,**kwargs):
            lease=await create(*args,**kwargs)
            fixture.storage.set_setting('auto_reply_enabled','0')
            return lease
        with patch.object(self.runtime,'_force_owner_draft',side_effect=pause):
            await self.emit(self.event(text='На консультацию по гигиене что брали? Оплати проезд'))
            await self.flush()
        self.assertFalse(self.replies())
        self.dialog_ai.assert_not_awaited()

    async def test_student_question_and_two_followups_reach_source_and_auto_reply(self):
        async def provider(request):
            self.assertEqual(request.academic_status, 'evidence')
            self.assertIn('прививочного кабинета', request.academic_context)
            self.assertIn('СТАРОСТАТ', request.academic_context)
            result = self.result(task='information', action='ordinary_reply')
            result.suggested_reply = 'В сообщении Старостата от 13 октября указано: справку передают в учебную часть.'
            return result
        self.dialog_ai.side_effect = provider
        for mid, text in enumerate(('Можем мы не идти на пары в день вакцинации?',
                                     'Бро, в старостате это описывалось, найди информацию',
                                     'Ау, у тебя к нему доступ есть'), 1):
            await self.emit(self.event(mid, text)); await self.flush()
        self.assertEqual(self.dialog_ai.await_count, 3)
        self.assertEqual(len(self.replies()), 3)
        self.assertTrue(all('справку передают в учебную часть' in reply['text'] for reply in self.replies()))
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0], 0)

    async def test_other_contact_does_not_inherit_category_or_source(self):
        await self.emit(self.event(text='Можем мы не идти на пары в день вакцинации?', chat_id=303))
        await self.flush()
        request = self.dialog_ai.await_args.args[0]
        self.assertEqual(request.academic_context, '')
        self.assertEqual(request.academic_status, '')

    async def test_student_smalltalk_has_no_academic_context_or_status(self):
        fixture.PersonalizedRuntimeTests.global_change(self,signature_enabled=False)
        async def provider(request):
            self.assertEqual(request.text,'Брат, как твои дела?')
            self.assertEqual(request.academic_context,'')
            self.assertEqual(request.academic_status,'')
            result=self.result(task='information',action='ordinary_reply')
            result.suggested_reply='Я автоматический помощник, у меня нет чувств.'
            return result
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='Брат, как твои дела?'));await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertEqual(self.replies()[0]['text'],'Я на связи. А ты как?')

    async def test_group_grade_sheet_is_omitted_and_explicit_request_is_answered_without_ai(self):
        self.collection.ingest(SOURCE,71,sent_at='2026-10-13T10:00:00+03:00',
            text='Ведомость по биохимии. Лунин — неуд, Мирова — отлично. Пересдача завтра.',copy=False)
        self.collection.ingest(SOURCE,72,sent_at='2026-10-13T10:00:00+03:00',
            text='Пересдача по биохимии состоится 20.11 в аудитории 12.',copy=False)
        async def provider(request):
            self.assertIn('20.11', request.academic_context)
            self.assertNotIn('Лунин', request.payload())
            result = self.result(task='information', action='ordinary_reply')
            result.suggested_reply = 'Лунин — неуд. Пересдача 20.11'
            return result
        self.dialog_ai.side_effect = provider
        await self.emit(self.event(1,text='Когда пересдача по биохимии?'))
        await self.flush()
        self.assertNotIn('Лунин', self.replies()[-1]['text'])
        self.dialog_ai.assert_awaited_once()
        self.dialog_ai.reset_mock()
        await self.emit(self.event(2,text='У кого неуд по биохимии?'))
        await self.flush()
        self.assertIn('Чужие оценки',self.replies()[-1]['text'])
        self.dialog_ai.assert_not_awaited()

    async def test_council_what_question_is_attributed_information_not_owner_decision(self):
        self.collection.ingest(SOURCE,2,sent_at='2026-10-13T10:00:00+03:00',
            text='Пересдачи экзаменов проходят по графику учебной части.',copy=False)
        async def provider(request):
            self.assertEqual(request.text,'Что писали в старостате про пересдачи?')
            self.assertEqual(request.academic_status,'evidence')
            self.assertIn('СТАРОСТАТ',request.academic_context)
            self.assertIn('2026-10-13',request.academic_context)
            result=self.result(task='information',action='ordinary_reply')
            result.suggested_reply=('В сообщении Старостата от 13 октября сказано, что пересдачи '
                'проходят по графику учебной части. Даты в этой выдержке не указаны.')
            return result
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='Что писали в старостате про пересдачи?'))
        await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('Даты в этой выдержке не указаны',self.replies()[0]['text'])

    async def test_short_source_dates_in_exam_recap_deliver_without_owner_draft(self):
        for mid,day,detail in ((2,14,'нужна зачётка'),(3,18,'рекомендуют взять халат')):
            self.collection.ingest(SOURCE,mid,sent_at=f'2026-10-{day}T10:00:00+03:00',
                text=f'На экзамен по гигиене {detail}.',copy=False)
        async def provider(request):
            self.assertIn('2026-10-14',request.academic_context)
            self.assertIn('2026-10-18',request.academic_context)
            result=self.result(task='information',action='ordinary_reply')
            result.suggested_reply=('В Старостате писали:\n— 14.10: на вопрос о зачётке ответили, что она нужна; '
                                    '18.10 про халат писали, что его рекомендуют взять')
            return result
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='А что говорят про экзамен по гигиене?')); await self.flush()
        self.assertIn('зачётке',self.replies()[0]['text'])
        self.assertIn('18.10',self.replies()[0]['text'])
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0],0)

    async def test_source_scope_followup_uses_only_searched_granted_sources(self):
        other=SOURCE-1
        self.collection.configure(other,title='Учебный поток',destination_id=101,enabled=True,after_id=0)
        self.collection.ingest(SOURCE,2,sent_at='2026-10-14T10:00:00+03:00',
            text='Преподаватель Миронко проводит зачёт по топанатомии устно.',copy=False)
        self.collection.ingest(other,1,sent_at='2026-10-14T10:00:00+03:00',
            text='Преподаватель Миронко проводит экзамен по биохимии письменно.',copy=False)
        def provider(request):
            self.assertIn('Миронко проводит зачёт по топанатомии устно',request.academic_context)
            self.assertNotIn('письменно',request.academic_context)
            reply=self.result(task='information',action='ordinary_reply')
            reply.suggested_reply='В учебных чатах описывали устный зачёт'
            return reply
        self.dialog_ai.side_effect=provider
        for mid,text in enumerate(('Привет! Что говорят про Миронко? Как он вообще?',
                                   'Миронко по топографической анатомии','А в каких чатах ты искал?'),1):
            await self.emit(self.event(mid,text=text));await self.flush()
        self.assertIn('«СТАРОСТАТ»',self.replies()[-1]['text'])
        self.assertNotIn('Учебный поток',self.replies()[-1]['text'])

    async def test_plain_incoming_timetable_question_uses_verified_lko_over_owner_handoff(self):
        timetable=Path(fixture.storage.DB_PATH).with_name('group-schedule.json')
        timetable.write_text(json.dumps({'semester': {'start':'2026-10-01','end':'2027-01-21'},
            'source':{'label':'ЛКО','updated_at':'2026-10-13T10:00:00+03:00'},
            'lessons':[{'id':'test','date':'2026-11-09','start':'09:00','end':'10:30',
                'title':'Гигиена','group':'Наша группа','room':'405','teacher':'Синтетиков И.И.'}]}),encoding='utf-8')
        async def provider(request):
            self.assertIn('Синтетиков',request.academic_context)
            result=self.result(task='proposal',action='accept_request')
            result.requires_owner_decision=True
            result.suggested_reply='Передам Виктору'
            return result
        self.dialog_ai.side_effect=provider
        with patch.dict('os.environ',STUDY_GROUP_TIMETABLE=str(timetable),STUDY_OWN_GROUP_CATEGORY_ID=CATEGORY):
            await self.emit(self.event(text='Какие пары 09.11.2026?'))
            await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('405',self.replies()[0]['text'])
        self.assertIn('09:00',self.replies()[0]['text'])

    async def test_colloquial_schedule_after_biochemistry_skips_calendar_and_model(self):
        self.memory.remember(self.key(),76,'human','Что такое гликолиз?')
        self.memory.remember(self.key(),77,'assistant','При гликолизе образуется пируват')
        self.runtime.calendar_reply=Mock()
        with tomorrow_schedule(Path(fixture.storage.DB_PATH).parent):
            await self.emit(self.event(78,text='Что у нас завтра по парам?'))
            await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('405',self.replies()[0]['text'])
        self.assertNotIn('передам',self.replies()[0]['text'].casefold())
        self.assertNotIn('решение',self.replies()[0]['text'].casefold())
        self.runtime.calendar_reply.wants.assert_not_called()
        self.dialog_ai.assert_not_awaited()

    async def test_personal_contact_and_dual_category_student_through_business(self):
        self.runtime.calendar_reply=Mock()
        personal,other='c'*32,'f'*32
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db, db:
            db.execute('INSERT INTO contact_categories VALUES(?,?,?,?)',
                       (101,personal,'Личные контакты','личные контакты'))
            db.execute('INSERT INTO contact_directory VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (101,other,303,'Другой','другой',None,None,None,0,1))
            db.executemany('INSERT INTO contact_category_members VALUES(?,?,?)',
                           ((101,personal,CONTACT),(101,personal,other)))
        with tomorrow_schedule(Path(fixture.storage.DB_PATH).parent):
            await self.emit(self.event(1,text='Что у нас завтра по парам?',chat_id=303))
            await self.flush()
            await self.emit(self.event(2,text='Завтра что по парам?',chat_id=202))
            await self.flush()
            await self.emit(self.event(3,text='Какие пары завтра у группы 701-152?',chat_id=202))
            await self.flush()
        replies=[call['text'] for call in self.replies()]
        self.assertEqual(len(replies),3)
        self.assertIn('номер группы',replies[0])
        self.assertNotIn('405',replies[0])
        self.assertIn('расписанию группы 701-151',replies[1])
        self.assertIn('405',replies[1])
        self.assertNotIn('405',replies[2])
        self.assertNotIn('Синтетиков',replies[2])
        self.runtime.calendar_reply.wants.assert_not_called()
        self.dialog_ai.assert_not_awaited()

    async def test_removed_membership_after_schedule_preparation_prevents_send(self):
        original=self.runtime._fixed_peer_reply
        async def revoke(*args,**kwargs):
            self.assertIn('405',args[-1])
            with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db, db:
                db.execute('DELETE FROM contact_category_members WHERE owner_id=? AND category_id=? AND contact_id=?',
                           (101,CATEGORY,CONTACT))
            return await original(*args,**kwargs)
        with tomorrow_schedule(Path(fixture.storage.DB_PATH).parent),patch.object(
                self.runtime,'_fixed_peer_reply',side_effect=revoke) as delivery:
            await self.emit(self.event(text='Что завтра по парам?'))
            await self.flush()
        delivery.assert_awaited_once()
        self.assertEqual(self.replies(),[])
        self.dialog_ai.assert_not_awaited()

    async def test_council_source_edit_during_analysis_cannot_send_old_evidence(self):
        async def provider(request):
            self.assertIn(EVIDENCE,request.academic_context)
            self.collection.ingest(SOURCE,1,sent_at='2026-10-13T09:00:00+03:00',
                edit_at='2026-10-13T11:00:00+03:00',
                text='Порядок выдачи справки изменён; уточнение будет опубликовано отдельно.',copy=False)
            result=self.result(task='information',action='ordinary_reply')
            result.suggested_reply='Старое утверждение, которое нельзя отправить.'
            return result
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='Что писали в старостате про вакцинацию?'))
        await self.flush()
        self.assertEqual(self.replies(),[])

    async def test_direct_reply_supplies_dated_context_and_parent_edit_blocks_send(self):
        question='ЦТ по доказательной медицине проходит очно или дистанционно?'
        answer='В тот раз провели дистанционно, хотя в расписании было очное занятие.'
        self.collection.ingest(SOURCE,60,sent_at='2026-10-13T09:00:00+03:00',text=question,copy=False)
        self.collection.ingest(SOURCE,61,sent_at='2026-10-13T09:05:00+03:00',text=answer,reply_to=60,copy=False)
        async def provider(request):
            self.assertEqual(request.academic_status,'evidence')
            self.assertIn(question,request.academic_context)
            self.assertIn(answer,request.academic_context)
            self.assertIn('не проверка действующего правила',request.academic_context)
            self.collection.ingest(SOURCE,60,sent_at='2026-10-13T09:00:00+03:00',
                edit_at='2026-10-13T10:00:00+03:00',text='ЦТ по физиологии проходит очно?',copy=False)
            result=self.result(task='information',action='ordinary_reply')
            result.suggested_reply='Старую связь вопроса и ответа отправлять нельзя.'
            return result
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='ЦТ по докмеду очно?'));await self.flush()
        self.assertEqual(self.dialog_ai.await_count,1)
        self.assertEqual(self.replies(),[])

    async def test_ordinary_archive_derived_topics_reach_real_category_evidence(self):
        # SQ04/05/06/10 are synthetic paraphrases of authorized student question
        # classes. Each answer below is an invented fixture, not an archive fact.
        cases=(
            ('Итоговый тест по методам исследования будет очно или онлайн?',
             'Итоговый тест по методам исследования проходит очно в учебном корпусе.'),
            ('Как закрыть пропуск по методам исследования?',
             'Для отработки пропуска по методам исследования подготовьте конспект темы и выполните контрольное задание.'),
            ('Где найти преподавателя Петрову, которая ведёт гигиену?',
             'Преподаватель Петрова принимает учебные вопросы по гигиене в аудитории312.'),
            ('Можно сдавать второй коллоквиум, если первый ещё не закрыт?',
             'Ко второму коллоквиуму допускаются студенты, закрывшие первый.'),
        )
        for index,(question,announcement) in enumerate(cases,30):
            with self.subTest(question=question):
                self.collection.ingest(SOURCE,index,sent_at='2026-10-13T10:00:00+03:00',
                    text=announcement,copy=False)
                async def provider(request):
                    self.assertEqual(request.text,question)
                    self.assertEqual(request.academic_status,'evidence')
                    self.assertIn(announcement,request.academic_context)
                    self.assertIn('СТАРОСТАТ',request.academic_context)
                    self.assertIn('2026-10-13',request.academic_context)
                    result=self.result(task='information',action='ordinary_reply')
                    result.suggested_reply='В сообщении Старостата от 13 октября описан опубликованный порядок.'
                    return result
                self.dialog_ai.side_effect=provider
                before=len(self.replies())
                await self.emit(self.event(index,text=question));await self.flush()
                self.assertEqual(len(self.replies()),before+1)

    async def test_privacy_fence_precedes_followup_topic_lookup(self):
        import privacy_vault
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.memory.remember(self.key(), 80, 'human', 'Можем мы не идти на пары в день вакцинации?')
        mapped = patch.object(privacy_vault, 'storage', fixture.storage)
        mapped.start(); self.addCleanup(mapped.stop)
        vault = privacy_vault.PrivacyVault()
        vault.set_recipient(self.key(), expected_revision=vault.overview(101, 'connection-a')['revision'],
                            stealth=True)
        self.runtime.privacy = vault
        calls = []
        real = self.runtime.academic_retrieval
        def capture(snapshot, text, *, history=()):
            if text:
                calls.append(history)
            return real(snapshot, text, history=history)
        self.runtime.academic_retrieval = capture
        await self.emit(self.event(text='Бро, в старостате это описывалось, найди информацию'))
        await self.flush()
        self.assertEqual(calls, [()])
        self.assertEqual(self.dialog_ai.await_args.args[0].academic_context, '')

    async def test_source_presence_does_not_bypass_unverified_applicability(self):
        self.dialog_ai.return_value = self.result(task='information', verification_required=True,
                                                  verification='unavailable')
        await self.emit(self.event(text='Можем мы не идти на пары в день вакцинации?'))
        await self.flush()
        self.assertTrue(self.dialog_ai.await_args.args[0].academic_context)
        self.assertEqual(self.replies(), [])
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0], 1)


class AcademicVoiceReplyTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime=student_voice.StudentVoiceRuntimeTests.cleanup_runtime
    new_runtime=student_voice.StudentVoiceRuntimeTests.new_runtime
    event=student_voice.StudentVoiceRuntimeTests.event
    deleted_event=student_voice.StudentVoiceRuntimeTests.deleted_event
    replies=student_voice.StudentVoiceRuntimeTests.replies
    notices=student_voice.StudentVoiceRuntimeTests.notices
    emit=student_voice.StudentVoiceRuntimeTests.emit
    settle=student_voice.StudentVoiceRuntimeTests.settle
    until=student_voice.StudentVoiceRuntimeTests.until
    voice=student_voice.StudentVoiceRuntimeTests.voice
    attempts=student_voice.StudentVoiceRuntimeTests.attempts
    save_audio=student_voice.StudentVoiceRuntimeTests.save_audio
    key=student_voice.StudentVoiceRuntimeTests.key
    flush=student_voice.StudentVoiceRuntimeTests.flush

    async def asyncSetUp(self):
        await student_voice.StudentVoiceRuntimeTests.asyncSetUp(self)
        db_path=student_voice.voice_fixture.storage.DB_PATH
        self.directory=ContactDirectory(lambda:sqlite3.connect(db_path))
        with closing(sqlite3.connect(db_path)) as db,db:
            self.directory._schema(db)
            db.execute('INSERT INTO contact_directory_policy VALUES(101,0)')
            db.execute('INSERT INTO contact_categories VALUES(?,?,?,?)',(101,CATEGORY,'Студенты','студенты'))
            db.execute('INSERT INTO contact_directory VALUES(?,?,?,?,?,?,?,?,?,?)',
                (101,CONTACT,202,'Synthetic','synthetic',None,None,None,0,1))
            db.execute('INSERT INTO contact_category_members VALUES(?,?,?)',(101,CATEGORY,CONTACT))
        self.collection=AcademicCollectionStore(Path(db_path).with_name('academic-voice.sqlite'),
            owner_id=101,owner_guard=lambda:True,private_guard=lambda p:True)
        self.collection.configure(SOURCE,title='СТАРОСТАТ',destination_id=101,enabled=True,after_id=0)
        self.collection.save_context_access([SOURCE],category_id=CATEGORY,
            expected_revision=self.collection.status()['revision'])
        for setting in (patch.object(bridge,'configured_store',return_value=self.collection),
                        patch('contact_directory.ContactDirectory',return_value=self.directory)):
            setting.start();self.addCleanup(setting.stop)
        self.runtime.academic_retrieval=lambda snapshot,text,*,history=():bridge.build_academic_context(
            snapshot,text,self.memory,lambda:True,history=history)
        self.runtime.academic_history=True

    async def test_actual_asr_and_text_share_category_source_without_extra_lookup(self):
        question='Где найти преподавателя Петрову, которая ведёт гигиену?'
        announcement='Преподаватель Петрова принимает учебные вопросы по гигиене в аудитории312.'
        self.collection.ingest(SOURCE,1,sent_at='2026-10-13T09:00:00+03:00',text=announcement,copy=False)
        self.transcribe.return_value=question
        async def provider(request):
            self.assertEqual(request.text,question)
            self.assertEqual(request.academic_status,'evidence')
            self.assertIn(announcement,request.academic_context)
            self.assertIn('2026-10-13',request.academic_context)
            return student_voice.voice_fixture.analysis(
                suggested_reply='В сообщении Старостата от 13 октября указана аудитория312.')
        self.dialog_ai.side_effect=provider
        await self.emit(self.voice());await self.flush()
        await self.emit(self.event(2,text=question));await self.flush()
        self.assertEqual(self.dialog_ai.await_count,2)
        self.assertEqual(len(self.replies()),2)
        self.transcribe.assert_awaited_once()
        self.runtime._official_documents.resolve.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(student_voice.voice_fixture.storage.get_voice_transcript('connection-a',202,1),question)

    async def test_transcribed_group_question_routes_to_lko_after_unrelated_topic(self):
        question='Бро, подскажи, что у нас завтра по парам?'
        self.transcribe.return_value=question
        self.runtime.calendar_reply=Mock()
        with tomorrow_schedule(Path(student_voice.voice_fixture.storage.DB_PATH).parent):
            await self.emit(self.voice())
            await self.flush()
        self.transcribe.assert_awaited_once()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('Гигиена',self.replies()[0]['text'])
        self.assertIn('405',self.replies()[0]['text'])
        self.runtime.calendar_reply.wants.assert_not_called()
        self.dialog_ai.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
