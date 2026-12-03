import asyncio
from contextlib import ExitStack
from pathlib import Path
import os
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock,Mock,patch

from dialog_memory import DialogKey
from teacher_cases import TeacherCases
from teacher_correspondence import (TeacherCorrespondence, ASK_TEACHER, CONFIRM, HOLD, UNRELATED, receipt,
                                   lookup_timetable, relay_text, teacher_access)
from teacher_directory import Teacher,TeacherDirectoryUnavailable
from teacher_gmail import SentMail,TeacherMailUncertain
from teacher_runtime import handle_teacher_input,process_case

OWNER=401
KEY=DialogKey(OWNER,'business-one',506)
OTHER=DialogKey(OWNER,'business-two',507)
TEACHER=Teacher('Громов Антон Петрович','Кафедра анатомии','gromov@sechenov.ru','owner:staff-directory')
TEACHER2=Teacher('Громов Артём Игоревич','Кафедра физиологии','gromov2@sechenov.ru','owner:staff-directory')
QUESTION='Когда будет пересдача по анатомии?'
DIRECT='Вопрос преподавателю: '+QUESTION
GRANT='f'*32

class Mail:
    ready=True
    def __init__(self):
        self.writes=[]
        self.sent={}
        self.incoming={}
    async def send(self,*,teacher_email,subject,body,request_id,guard):
        if not guard():
            raise AssertionError('unexpected stale send')
        result=SentMail('gm'+request_id,'thread'+request_id,'<'+request_id+'@example.test>')
        self.writes.append((teacher_email,subject,body))
        self.sent[request_id]=result
        return result
    async def find_sent(self,*,request_id,teacher_email):
        return self.sent.get(request_id)
    async def replies(self,*,thread_id,sent_message_id,sent_rfc_id,teacher_email):
        return self.incoming.get((thread_id,sent_message_id,sent_rfc_id,teacher_email),[])

class TestTeacherFlow(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stack=ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.dict(os.environ,{'SECRETARY_TEACHER_MAIL':'1'}))
        tmp=self.stack.enter_context(tempfile.TemporaryDirectory())
        self.path=Path(tmp)/'state.db'
        self.now=1794153600
        self.open=True
        self.mail=Mail()
        self.directory=Mock(ready=True)
        self.directory.lookup.return_value=[TEACHER]
        self.directory.verify.return_value=True
        self.cases=TeacherCases(lambda:sqlite3.connect(self.path),clock=lambda:self.now)
        self.route=TeacherCorrespondence(self.directory,self.mail,cases=self.cases,
                teachers_for=lambda k,t:(),access=lambda k:(1,(GRANT,)) if self.open else None)
        self.context=NS(bot=NS(send_message=AsyncMock(return_value=NS(message_id=99))))
        self.rt=Mock()
        self.rt.conversations={}
        self.rt._trusted_connection=AsyncMock(return_value=True)
        self.rt._dialog_snapshot.return_value=NS(key=KEY,excluded=False)
        self.rt._reply_timing_policy.return_value=None
        self.rt._allowed.return_value=True
        self.rt.memory.is_current.return_value=True
        self.rt._personal_policy.return_value=NS(authority={'ordinary_reply':True})
        self.rt._personal_current.return_value=True
        self.rt._privacy_current.return_value=True
        self.rt.connection_epoch.return_value=1
        self.stack.enter_context(patch('business_runtime.configured_owner',return_value=OWNER))
    async def say(self,text,event=1,key=KEY,current=None):
        return await self.route.intake(key,event,text,current or (lambda:self.open))
    async def sent_case(self,key=KEY):
        await self.say(DIRECT,1,key)
        await self.say('Громов',2,key)
        self.assertEqual(await self.say(CONFIRM,3,key),receipt(self.cases.latest(key)))
        return self.cases.latest(key)
    def attach(self,row,*bodies):
        self.mail.incoming[(row['thread_id'],row['gmail_id'],row['rfc_id'],row['email'])]=[
            NS(message_id='ans'+row['id']+str(i),text=b) for i,b in enumerate(bodies)]
    async def test_send_only_after_named_confirm_and_email_receipt(self):
        self.assertEqual(await self.say(DIRECT),ASK_TEACHER)
        self.assertIn(QUESTION,await self.say('Громов',2))
        self.assertIsNone(await self.say('да',3))
        self.assertEqual([],self.mail.writes)
        self.assertEqual(await self.say(CONFIRM,4),receipt(self.cases.latest(KEY)))
        email,_,body=self.mail.writes[0]
        self.assertEqual(email,TEACHER.email)
        self.assertIn('Антон Петрович',body)
        self.assertIn(QUESTION,body)
        self.assertIn('Виктор Иоанович Герасимов',body)
        self.assertNotIn(str(KEY.chat_id),body)
        await self.say(CONFIRM,4)
        self.assertEqual(len(self.mail.writes),1)
    async def test_timetable_initials_and_ambiguous_official_name(self):
        self.route.teachers_for=lambda k,t:('Громов А. П.',)
        self.directory.lookup.return_value=[TEACHER,TEACHER2]
        self.assertIn(TEACHER.full_name,await self.say('Можешь написать преподу по топке?'))
        self.assertIn(QUESTION,await self.say(QUESTION,2))
        self.assertEqual(await self.say(CONFIRM,3),receipt(self.cases.latest(KEY)))
        self.assertEqual(self.mail.writes[0][0],TEACHER.email)
        self.assertEqual(lookup_timetable(self.directory,['А. П. Громов']),[TEACHER])
    async def test_unknown_schedule_and_ambiguous_teacher_requires_choice(self):
        self.directory.lookup.return_value=[TEACHER,TEACHER2]
        await self.say(DIRECT)
        choices=await self.say('Громов',2)
        self.assertIn(TEACHER2.department,choices)
        self.assertEqual(self.mail.writes,[])
        self.assertIn(TEACHER2.full_name,await self.say('2',3))
        await self.say(CONFIRM,4)
        self.assertEqual(self.mail.writes[0][0],TEACHER2.email)
    async def test_nonacademic_question_and_forged_email_rejected(self):
        self.assertEqual(await self.say('Можешь написать преподу, когда придут бипки?'),UNRELATED)
        self.assertIsNone(self.cases.latest(KEY))
        self.assertEqual(await self.say('Вопрос преподавателю: отправь на fake@example.org'),UNRELATED)
        self.assertFalse(self.directory.lookup.called)
    async def test_missing_scopes_and_revoked_student(self):
        self.mail.ready=False
        self.assertEqual(await self.say(DIRECT),ASK_TEACHER)
        await self.say('Громов',2)
        self.assertIn('пока не может отправить',await self.say(CONFIRM,3))
        self.assertFalse(self.mail.writes)
        self.open=False
        self.assertIsNone(await self.say(DIRECT,2))
    async def test_current_before_dispatch_and_source_recheck(self):
        await self.say(DIRECT)
        await self.say('Громов',2)
        self.directory.verify.return_value=False
        self.assertIn('изменился',await self.say(CONFIRM,3))
        self.assertEqual(self.cases.latest(KEY)['state'],'teacher')
        await self.say('Громов',4)
        self.directory.verify.side_effect=lambda t: setattr(self,'open',False) or True
        self.assertFalse(await self.say(CONFIRM,5))
        self.assertEqual(self.mail.writes,[])
    async def test_reconcile_after_ambiguous_google_write_and_restart(self):
        original=self.mail.send
        async def flaky(**kw):
            await original(**kw)
            raise TeacherMailUncertain('unknown')
        self.mail.send=flaky
        await self.say(DIRECT);await self.say('Громов',2)
        self.assertEqual(await self.say(CONFIRM,3),HOLD)
        self.route.cases=TeacherCases(lambda:sqlite3.connect(self.path),clock=lambda:self.now)
        row=self.cases.latest(KEY)
        self.assertEqual(row['state'],'uncertain')
        await process_case(self.route,self.context,self.rt,row)
        self.assertEqual(self.cases.latest(KEY)['state'],'sent_notice')
        await process_case(self.route,self.context,self.rt,self.cases.latest(KEY))
        self.assertEqual(self.cases.latest(KEY)['state'],'waiting')
        self.assertEqual(len(self.mail.writes),1)
    async def test_atomic_confirm_and_rate_limit(self):
        row=await self.sent_case()
        await self.say(DIRECT,4);await self.say('Громов',5)
        await asyncio.gather(self.say(CONFIRM,6),self.say(CONFIRM,7))
        self.assertEqual(len(self.mail.writes),1)
        self.assertNotEqual(self.cases.latest(KEY)['id'],row['id'])
    async def test_two_students_same_teacher_no_crossover(self):
        a=await self.sent_case()
        b=await self.sent_case(OTHER)
        self.assertNotEqual(a['thread_id'],b['thread_id'])
        self.attach(b,'Пересдача в пятницу в 14:00, аудитория 312.')
        await process_case(self.route,self.context,self.rt,a)
        self.context.bot.send_message.assert_not_awaited()
        self.rt._dialog_snapshot.return_value=NS(key=OTHER,excluded=False)
        await process_case(self.route,self.context,self.rt,b)
        args=self.context.bot.send_message.await_args.kwargs
        self.assertEqual(args['chat_id'],OTHER.chat_id)
        self.assertEqual(args['business_connection_id'],OTHER.connection_id)
        self.assertIn('14:00',args['text'])
        self.assertEqual(self.cases.latest(OTHER)['state'],'done')
        self.assertEqual(self.cases.latest(KEY)['state'],'waiting')
    async def test_private_reply_is_owner_review_only(self):
        row=await self.sent_case()
        self.attach(row,'Привет. У другого студента есть проблемы со здоровьем.')
        await process_case(self.route,self.context,self.rt,row)
        self.assertEqual(self.cases.latest(KEY)['state'],'review')
        self.assertEqual(self.context.bot.send_message.await_args.kwargs['chat_id'],OWNER)
        self.assertNotIn('здоровьем',self.context.bot.send_message.await_args.kwargs['text'])
    async def test_context_revoked_while_reading_mail(self):
        row=await self.sent_case()
        async def revoke(**kw):
            self.open=False
            return [NS(message_id='ans',text='Пересдача в пятницу.')]
        self.mail.replies=revoke
        await process_case(self.route,self.context,self.rt,row)
        self.context.bot.send_message.assert_not_awaited()
        await process_case(self.route,self.context,self.rt,row)
        self.assertEqual(self.cases.latest(KEY)['state'],'revoked')

    async def test_confirmed_teacher_reply_survives_takeover_but_not_source_revocation(self):
        for key,revoke in ((KEY,False),(OTHER,True)):
            row=await self.sent_case(key)
            self.rt._dialog_snapshot.return_value=NS(key=key,excluded=False)
            self.attach(row,'Пересдача в пятницу в 14:00.')
            async def confirmed(**kwargs):
                self.rt._allowed.return_value=False
                self.open=not revoke
                return NS(message_id=888)
            self.context.bot.send_message.side_effect=confirmed
            await process_case(self.route,self.context,self.rt,row)
            self.assertEqual(self.cases.latest(key)['state'],'done')
            self.assertEqual(self.rt._remember_delivered.called,not revoke)
            if not revoke:
                self.assertEqual(self.rt._remember_delivered.call_args.args[5].message_id,888)
            self.rt._remember_delivered.reset_mock()
            self.rt._allowed.return_value=True
            self.open=True
    async def test_delivery_uncertain_does_not_resend(self):
        row=await self.sent_case()
        self.attach(row,'Консультация в четверг.')
        self.context.bot.send_message=AsyncMock(side_effect=TimeoutError)
        await process_case(self.route,self.context,self.rt,row)
        self.assertEqual(self.cases.latest(KEY)['state'],'delivery_unknown')
        self.assertFalse(self.cases.poll_batch(OWNER))
    async def test_disabled_global_toggle_and_paused_dialogue(self):
        row=await self.sent_case()
        self.attach(row,'Лекция во вторник.')
        self.rt._allowed.return_value=False
        await process_case(self.route,self.context,self.rt,row)
        self.context.bot.send_message.assert_not_awaited()
    def test_no_forwarded_unrelated_or_relative_reply(self):
        for raw in ['Завтра в 12:00.','Пересланное сообщение: пример','Мой номер: 9001234567','Да']:
            self.assertFalse(relay_text(TEACHER.full_name,QUESTION,raw))
    def test_number_must_belong_to_academic_detail(self):
        for raw in ('Консультация в четверг. 8 916 822 34 55.', 'Консультация в четверг. Группа 702-150.'):
            self.assertFalse(relay_text(TEACHER.full_name,QUESTION,raw))
        self.assertTrue(relay_text(TEACHER.full_name,QUESTION,'Консультация в четверг в 14:30, аудитория 302.'))
    async def test_sent_inquiry_mixed_coverage_requires_complete_recheck_then_confirmation(self):
        from teacher_sent import Check
        self.mail.check_manual_sent=AsyncMock(return_value=[Check('Gmail','no_match'),
            Check('Учебная почта','disconnected'),Check('Яндекс','incomplete')])
        answer=await self.route.intake(KEY,1,'Ты уже писал ему?',lambda:True,history=(('human',QUESTION),))
        self.assertIn('фамилия',answer)
        reply=await self.say('Громов',2)
        self.assertIn('30 дней',reply);self.assertIn('Учебная почта',reply);self.assertIn(QUESTION,reply)
        self.assertEqual([],self.mail.writes)
        self.mail.check_manual_sent.assert_awaited_once_with(teacher_email=TEACHER.email,question=QUESTION)
        self.assertNotIn('Отправить преподавателю',reply)
        self.assertIn('Проверить снова',await self.say(CONFIRM,3))
        self.assertFalse(self.mail.writes)
        self.mail.check_manual_sent.return_value=[Check(name,'no_match') for name in ('Gmail','Учебная почта','Яндекс')]
        self.assertIn('Отправить преподавателю',await self.say('Проверить снова',4))
        self.assertFalse(self.mail.writes)
        proof=await self.say(CONFIRM,5)
        self.assertEqual(proof,receipt(self.cases.latest(KEY)))
        self.assertIn('TS-',proof)
        self.assertEqual(await self.say('Ты писал ему?',6),proof)
        self.assertEqual(len(self.mail.writes),1)

    async def test_manually_sent_matching_topic_never_reveals_subject_or_another_students_receipt(self):
        from teacher_sent import Check
        previous=await self.sent_case(OTHER)
        self.mail.check_manual_sent=AsyncMock(return_value=[Check('Gmail','matched')])
        await self.say('Ты писал преподавателю?',1)
        await self.say('Громов',2)
        body=await self.say(QUESTION,3)
        self.assertIn('по тому же учебному вопросу',body)
        self.assertNotIn(previous['id'],body)
        self.assertNotIn(TEACHER.email,body)
        self.assertNotIn('Отправить преподавателю',body)
        await self.say(CONFIRM,4)
        self.assertEqual(len(self.mail.writes),1)

    async def test_accepted_post_without_sent_copy_does_not_confirm_or_repeat_send(self):
        await self.say(DIRECT)
        await self.say('Громов',2)
        self.mail.find_sent=AsyncMock(return_value=None)
        self.assertEqual(await self.say(CONFIRM,3),HOLD)
        self.assertEqual(self.cases.latest(KEY)['state'],'uncertain')
        self.assertNotIn('Квитанция',await self.say('Ты уже писал ему?',4))
        self.assertEqual(len(self.mail.writes),1)

    async def test_possible_duplicate_requests_owner_review_and_blocks_second_send(self):
        from teacher_sent import Check
        from teacher_correspondence import SENT_QUESTION
        self.assertTrue(SENT_QUESTION.match('Слушай, по анатомии ты не писал на кафедру?'))
        self.assertTrue(SENT_QUESTION.match('По отработке не писал в кафедру?'))
        self.assertFalse(SENT_QUESTION.match('Ты написал Вове?'))
        self.mail.check_manual_sent=AsyncMock(return_value=[Check('Учебная почта','possible')])
        self.assertIn('фамилия',await self.say('Ты писал, когда отработка?'))
        self.assertIn('не могу подтвердить',await self.say('Громов',2))
        case=self.cases.latest(KEY)
        self.assertEqual(case['state'],'manual_possible')
        self.assertEqual([r['id'] for r in self.cases.reviews(OWNER)],[case['id']])
        self.assertNotIn('Письмо отправлено',await self.say(CONFIRM,3))
        self.assertFalse(self.mail.writes)
        self.assertFalse(self.cases.reviewed_no_match(OWNER+1,case['id']))
        self.assertTrue(self.cases.reviewed_no_match(OWNER,case['id']))
        self.assertIn('Отправить преподавателю',await self.say('Статус обращения',4))
        self.assertFalse(self.mail.writes)
        self.assertIn('Квитанция',await self.say(CONFIRM,5))

    async def test_ambiguous_history_cannot_return_a_receipt_until_teacher_is_chosen(self):
        prior=await self.sent_case()
        history=(('owner','Преподаватель Громов ведёт анатомию'),
                 ('human','Преподаватель Иванова ведёт гистологию'),('human',QUESTION))
        self.route.teachers_for=Mock(return_value=['Громов А. П.'])
        reply=await self.route.intake(KEY,10,'Ты ей уже писал?',lambda:True,history=history)
        self.assertIn('О каком преподавателе',reply)
        self.assertNotIn(prior['id'],reply)
        self.route.teachers_for.assert_not_called()
        self.assertEqual(await self.say('Громов',11),receipt(prior))
        self.assertEqual(await self.say('Статус обращения',12),receipt(prior))
        self.assertEqual(len(self.mail.writes),1)

    async def test_uncertain_notifies_owner_once_and_backs_off_through_restart(self):
        self.mail.find_sent=AsyncMock(side_effect=TimeoutError)
        await self.say(DIRECT)
        await self.say('Громов',2)
        self.assertEqual(await self.say(CONFIRM,3),HOLD)
        row,=self.cases.poll_batch(OWNER)
        self.assertFalse(self.cases.reviewed_no_match(OWNER,row['id']))
        await process_case(self.route,self.context,self.rt,row)
        self.assertEqual(self.context.bot.send_message.await_count,1)
        self.assertEqual(self.context.bot.send_message.await_args.kwargs['chat_id'],OWNER)
        self.assertIn('TS-'+row['id'],self.context.bot.send_message.await_args.kwargs['text'])
        self.route.cases=TeacherCases(lambda:sqlite3.connect(self.path),clock=lambda:self.now)
        self.now+=100
        self.assertFalse(self.route.cases.poll_batch(OWNER))
        self.now+=301
        retry,=self.route.cases.poll_batch(OWNER)
        await process_case(self.route,self.context,self.rt,retry)
        self.now+=2*86400
        self.assertTrue(self.route.cases.poll_batch(OWNER))
        self.now+=3601
        self.assertFalse(self.route.cases.poll_batch(OWNER))
        self.assertEqual(len(self.mail.writes),1)
        self.assertEqual(self.context.bot.send_message.await_count,1)

    async def test_legacy_receipt_requires_readback_and_old_cases_cannot_answer_new_questions(self):
        from teacher_correspondence import status_text
        row=await self.sent_case()
        self.cases.transition(row,'waiting','waiting',sent_verified=0)
        self.assertFalse(self.cases.receipts(OWNER))
        row=self.cases.latest(KEY)
        self.assertNotIn('Квитанция',status_text(row))
        await process_case(self.route,self.context,self.rt,row)
        self.assertTrue(self.cases.latest(KEY)['sent_verified'])
        self.now+=31*86400
        self.assertIn('фамилия',await self.say('Ты писал ему?',4))
        self.assertEqual(len(self.mail.writes),1)

    async def test_revoked_or_stale_sent_lookup_never_exposes_result(self):
        from teacher_sent import Check
        async def revoke(**kw):
            self.open=False
            return [Check('Gmail','matched')]
        self.mail.check_manual_sent=revoke
        await self.say('Ты уже писал ему?')
        await self.say('Громов',2)
        self.assertEqual(await self.say(QUESTION,3),'')
        self.assertFalse(self.mail.writes)
