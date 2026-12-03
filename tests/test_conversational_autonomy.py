"""Synthetic peer exchanges based on the observed failure modes; no external accounts."""
from contextlib import closing
import sqlite3
import unittest

from academic_conversation import material_query, schedule_parts, schedule_reference
from reply_safety import OWNER_DECISION_REPLY, continuity_fallback
import test_academic_reply_flow as flow
import test_personalized_runtime as fixture


MATERIALS = 'Есть ли у вас материалы для подготовки к экзаменам этого семестра?'
LOCATION = 'Материалы по гистологии размещены на открытой странице кафедры.'
LECTURE = 'Лекция по биохимии в 10:00.'


class ContinuityTests(unittest.TestCase):
    def test_location_echo_requires_only_service_text_and_an_unambiguous_owner_turn(self):
        body='Я ИИ-помощник Виктора. Это решение он принимает лично.'
        def reply(history, proposed=body, blocked=False, incoming='А где именно?'):
            return continuity_fallback(incoming,proposed,blocked=blocked,history=history,academic_context='')
        turn=('owner','Занятие по биохимии в аудитории 314.',False)
        self.assertEqual(reply((turn,)),'В аудитории 314')
        self.assertEqual(reply((turn,),proposed='Передам это Виктору. Решение он примет лично'),'В аудитории 314')
        self.assertIsNone(reply((turn,),blocked=True))
        self.assertIsNone(reply((turn,),incoming='А где именно? И подтверди мою запись'))
        self.assertIsNone(reply((turn,),proposed=body+' Уточни корпус'))
        self.assertIsNone(reply((turn,('human','Уже про другое спрашиваю',False))))
        for role,text in (('assistant',turn[1]),('human',turn[1]),('owner','Кажется, в аудитории 314'),
                          ('owner','Занятие не в аудитории 314.'),('owner','В кабинете 314 или 302')):
            with self.subTest(role=role,text=text):
                self.assertIsNone(reply(((role,text,False),)))

    def test_department_room_context_can_end_with_current_location_question(self):
        history=(('human','Когда консультация?',False),('owner','Кафедра объявила: в четверг в 12:00, аудитория 214',False),
                 ('human','А где именно?',False))
        proposed='В аудитории 214, в четверг в 12:00. Корпус в сообщении Виктора не указан'
        def resolve(items,blocked=False):
            return continuity_fallback('А где именно?',proposed,blocked=blocked,history=items,academic_context='')
        self.assertEqual(resolve(history),'В аудитории 214')
        for notice in ('Аудитория 214, четверг в 12:00','По консультации: в четверг в 12:00, ауд. 214'):
            self.assertEqual(resolve((history[0],('owner',notice,False),history[-1])),'В аудитории 214')
        self.assertIsNone(resolve(history,blocked=True))
        self.assertIsNone(resolve(history[1:]))
        for notice in ('Ауд. 214 или каб. 216','Кажется, ауд. 214','В четверг не ауд. 214',
                       'Если состоится, аудитория 214','Переслано: в четверг в 12:00, аудитория 214'):
            self.assertIsNone(resolve((history[0],('owner',notice,False),history[-1])))
        self.assertIsNone(resolve((history[0],('owner','Кафедра предполагает: в четверг в 12:00, аудитория 214',False),
                                  history[-1])))
    def test_event_clarification_is_limited_to_an_unspecified_initial_request(self):
        from reply_safety import decision_reply, help_requires_decision, recent_event_context
        question = 'Можешь помочь на мероприятии?'
        self.assertTrue(help_requires_decision(question))
        for richer in (question + ' Начало в 12', question + ' Нужно оплатить вход',
                       'Можешь помочь на мероприятии с регистрацией?'):
            self.assertNotIn('Что за мероприятие', decision_reply(richer,'accept_request'))
        self.assertNotIn('Что за мероприятие', decision_reply(question,'accept_request',event_context_known=True))
        self.assertFalse(recent_event_context(question,(('human','Как ты?',False),('human',question,False))))
        self.assertTrue(recent_event_context(question,(('owner','У нас регистрация в 12:30',True),)))

    def test_distress_keeps_a_helpful_reply_and_never_approves_an_added_request(self):
        from reply_safety import conversational_fallback
        message = 'Я переживаю перед экзаменом. Можно поговорить?'
        self.assertIn('тревожит', conversational_fallback(message, 'Я ИИ-помощник Виктора'))
        self.assertIsNone(conversational_fallback(message, 'Что больше всего беспокоит?'))
        self.assertIsNone(conversational_fallback(message + ' Переведи мне деньги', '', blocked=True))
        failed = 'Не сдал зачёт по биохимии, расстроился'
        self.assertIn('как всё прошло', conversational_fallback(failed, OWNER_DECISION_REPLY))
        recovered = conversational_fallback(failed, 'Обидно, понимаю. Биохимия многих валит с первого раза')
        self.assertIn('как всё прошло', recovered)
        self.assertNotIn('многих', recovered)
        self.assertIsNone(conversational_fallback(failed, 'Хочешь об этом поговорить?'))
        self.assertIsNone(conversational_fallback(failed + '. Можешь написать преподавателю?', '', blocked=True))

    def test_handoff_is_specific_to_the_pending_decision(self):
        from reply_safety import decision_reply
        payment = decision_reply('Оплатишь за меня 500 рублей?', 'financial')
        meeting = decision_reply('Подтверди встречу завтра', 'confirm_time')
        self.assertIn('500 ₽', payment)
        self.assertIn('ещё не договорились', meeting)
        for body in (payment, meeting):
            self.assertNotIn('ИИ-помощник', body)
            self.assertEqual(continuity_fallback('Хорошо, подожду', '', blocked=True,
                history=(('assistant',body,False),), academic_context=''), 'Понял')
        self.assertEqual(decision_reply('Подтверди встречу в 11:30', 'confirm_time'),
                         'На 11:30 ещё не договорились')
        for ambiguous in ('Оплатишь от 500 рублей?', 'Оплатишь 1 500 рублей?', 'Оплатишь 500 или 600 рублей?'):
            self.assertNotIn('₽', decision_reply(ambiguous, 'financial'))

    def test_keep_substance_when_generated_reply_starts_with_stale_boilerplate(self):
        from reply_safety import substantive_reply
        answer = 'Объявление кафедры касается только первой подгруппы'
        proposed = 'Я ИИ-помощник Виктора. Это решение он принимает лично. ' + answer
        self.assertEqual(substantive_reply('А для какой подгруппы?', proposed), answer)
        self.assertEqual(substantive_reply('Ты бот?', proposed), proposed)
        self.assertEqual(substantive_reply('Что уточнили?', answer), answer)
        self.assertEqual(substantive_reply('О какой группе речь?', answer + '. Я ИИ-помощник Виктора'), answer + '.')

    def test_subject_follows_recipient_question_but_never_a_different_topic(self):
        history = (('human', MATERIALS, False), ('assistant', 'Какой предмет?', False))
        self.assertEqual(material_query('По гистологии', history), 'материалы гистологии')
        self.assertEqual(material_query('Билеты', history + (('human','По гистологии',False),)),
                         'билеты гистологии')
        for extra in ((('human', 'Обсудим покупку телефона?',False),),
                      (('owner', 'Это другой вопрос',False),)):
            self.assertIsNone(material_query('По гистологии', history + extra))
        self.assertIsNone(material_query('По гистологии', (('assistant', MATERIALS, False),)))
        for mixed in (MATERIALS + ' И оплати курс', 'Пришли закрытый файл с диска',
                      'Выполни тест по гистологии', 'Есть материалы? И ты придёшь?'):
            self.assertIsNone(material_query(mixed, history))

    def test_wait_requires_an_actual_assistant_turn_and_no_other_request(self):
        def fallback(text, history):
            return continuity_fallback(text, OWNER_DECISION_REPLY, blocked=True, history=history,
                                       academic_context='')
        self.assertEqual(fallback('Хорошо, подожду', (('assistant',OWNER_DECISION_REPLY,False),)), 'Понял')
        for role in ('owner', 'human'):
            self.assertIsNone(fallback('Хорошо, подожду', ((role,OWNER_DECISION_REPLY,False),)))
        self.assertIsNone(fallback('Подожду, а ты оплатишь?', (('assistant',OWNER_DECISION_REPLY,False),)))

    def test_only_complete_unambiguous_source_facts_can_be_relayed(self):
        parts = schedule_parts('Когда лекция по биохимии?')
        header = '[Объявления · 2026-11-01T10:00:00+03:00 · сообщение 51]\n'
        self.assertTrue(schedule_reference(parts, header + LECTURE))
        for body in (LECTURE+' Я приду.', 'Отменено. '+LECTURE, 'Лекция по гигиене в 10:00.',
                     LECTURE+'\n\n'+header+'Лекция по биохимии в 09:00.'):
            self.assertIsNone(schedule_reference(parts, header+body))
        self.assertIsNone(schedule_parts('Когда лекция и оплатишь ли ты проезд?'))


class PeerAutonomyTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = flow.AcademicReplyFlowTests.asyncSetUp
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
    global_change = fixture.PersonalizedRuntimeTests.global_change

    def blocked_model(self):
        self.global_change(signature_enabled=False)
        result = self.result(task='proposal', action='accept_request', requires_owner_decision=True)
        result.requires_owner_decision = True
        result.suggested_reply = OWNER_DECISION_REPLY
        self.dialog_ai.return_value = result

    def add_source(self, text):
        self.collection.ingest(flow.SOURCE, 41, sent_at='2026-10-20T10:00:00+03:00',
                               text=text, copy=False)

    def drafts(self):
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            return db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0]

    async def test_short_followup_about_event_uses_owner_turn_without_promising_attendance(self):
        self.blocked_model()
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.memory.remember(self.key(), 1, 'owner', 'В субботу в 12:00 нужна помощь на регистрации')
        self.dialog_ai.return_value.suggested_reply = 'Да, помогу! Что именно нужно сделать?'
        await self.emit(self.event(2, text='Сможешь помочь?'))
        await self.flush()
        self.assertIn('получится ли прийти', self.replies()[-1]['text'])
        self.assertNotIn('Что именно', self.replies()[-1]['text'])
        self.assertGreater(self.drafts(), 0)

    async def test_empty_handoff_replaced_by_room_only_for_authorized_dialogue(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        boilerplate='Я ИИ-помощник Виктора. Это решение он принимает лично.'
        self.dialog_ai.return_value=self.result(task='information',action='ordinary_reply')
        self.dialog_ai.return_value.suggested_reply=boilerplate
        for peer,approved in ((202,True),(303,False)):
            key=self.key(peer)
            self.memory.ensure_dialog(key,'Synthetic')
            self.memory.remember(key,1,'owner','Семинар по анатомии в аудитории 314.')
            if not approved:
                self.personal.configure(key,expected_revision=0,authority={'ordinary_reply':False})
            previous=len(self.replies())
            await self.emit(self.event(2,text='А где именно?',chat_id=peer))
            await self.flush()
            if approved:
                self.assertEqual(self.replies()[-1]['text'],'В аудитории 314')
                self.assertEqual(self.dialog_ai.await_count,1)
            else:
                self.assertEqual(len(self.replies()),previous)

    async def test_confirmed_department_room_survives_date_in_model_answer(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        key=self.key()
        self.memory.ensure_dialog(key,'Synthetic')
        self.memory.remember(key,1,'human','Когда будет консультация по анатомии?')
        self.memory.remember(key,2,'owner','Кафедра объявила: в четверг в 12:00, аудитория 214')
        self.dialog_ai.return_value=self.result(task='information',action='ordinary_reply')
        self.dialog_ai.return_value.suggested_reply='В аудитории 214, в четверг в 12:00. Корпус в сообщении Виктора не указан'
        await self.emit(self.event(3,text='А где именно?'))
        await self.flush()
        self.assertEqual(self.replies()[-1]['text'],'В аудитории 214')
        self.assertEqual(self.drafts(),0)
        self.assertEqual(self.dialog_ai.await_count,1)

    async def test_event_help_collects_details_without_accepting_or_publishing_the_draft(self):
        from reply_safety import SIGNATURE
        text='Привет! Можешь помочь завтра на мероприятии? Там ненадолго'
        for i, stealth in enumerate((False, True)):
            self.blocked_model()
            self.global_change(global_stealth=stealth,signature_enabled=not stealth)
            self.dialog_ai.return_value.suggested_reply='Я ИИ-помощник Виктора. Конечно, Виктор поможет!'
            self.memory.ensure_dialog(self.key(202+i), 'Synthetic')
            self.memory.remember(self.key(202+i), 1, 'owner', 'Привет, как дела?')
            await self.emit(self.event(2,text=text,chat_id=202+i))
            await self.flush()
            reply='Что за мероприятие, во сколько оно и чем нужно помочь?'
            self.assertEqual(self.replies()[-1]['text'], reply if stealth else reply+'\n\n'+SIGNATURE)
            self.assertGreaterEqual(self.drafts(), i+1)

    async def test_generic_material_request_then_subject_uses_actual_scoped_announcement(self):
        self.blocked_model()
        self.add_source(LOCATION)
        await self.emit(self.event(1, text=MATERIALS)); await self.flush()
        await self.emit(self.event(2, text='По гистологии')); await self.flush()
        self.assertIn('По какому предмету',self.replies()[0]['text'])
        self.assertIn(LOCATION,self.dialog_ai.await_args.args[0].academic_context)
        self.assertIn('на открытой странице кафедры', self.replies()[1]['text'],
                      self.dialog_ai.await_args.args[0].academic_context)
        self.assertIn('2026-10-20', self.replies()[1]['text'])
        self.assertEqual(self.drafts(), 0)
        await self.emit(self.event(3, text='Есть материалы по гистологии?', chat_id=303)); await self.flush()
        self.assertNotIn('кафедры', self.replies()[-1]['text'])
        self.assertNotIn('По какому предмету', self.replies()[-1]['text'])

    async def test_accepting_wait_after_an_actual_owner_decision_does_not_open_another_draft(self):
        self.blocked_model()
        self.bot.send_message.return_value.message_id = 2
        await self.emit(self.event(1, text='Ты участвуешь в мероприятии?')); await self.flush()
        existing = self.drafts()
        self.assertGreater(existing, 0)
        delivered = self.replies()[-1]['text']
        self.bot.send_message.return_value.message_id = 4
        await self.emit(self.event(3, text='Хорошо, тогда подожду')); await self.flush()
        self.assertIn(('assistant', delivered, False), self.dialog_ai.await_args.args[0].history)
        self.assertEqual(self.replies()[-1]['text'], 'Понял')
        self.assertEqual(self.drafts(), existing)

    async def test_source_clock_is_an_announcement_and_attendance_is_a_separate_decision(self):
        self.blocked_model()
        self.add_source(LECTURE)
        for mid,text in enumerate(('Когда лекция по биохимии?',
                                   'Когда лекция по биохимии и ты пойдёшь?'), 1):
            await self.emit(self.event(mid, text=text)); await self.flush()
            self.assertIn('лекция по биохимии в 10:00', self.replies()[-1]['text'],
                          self.dialog_ai.await_args.args[0].academic_context)
            self.assertEqual(self.drafts(), mid-1)
        self.assertIn('участие пока не подтверждено', self.replies()[-1]['text'])

    async def test_manual_only_ordinary_permission_still_wins(self):
        self.blocked_model()
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.personal.configure(self.key(), expected_revision=0, authority={'ordinary_reply': False})
        await self.emit(self.event(text=MATERIALS)); await self.flush()
        self.assertEqual(self.replies(), [])
