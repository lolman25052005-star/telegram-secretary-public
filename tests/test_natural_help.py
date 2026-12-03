"""Natural task intake preserves owner decisions, provenance and revocation."""
import unittest

from reply_safety import (physical_help_requested, help_requires_decision,
                          remote_help_reply, requires_owner_commitment,
                          class_help_intake, class_help_reply, CLASS_HELP_REPLY, help_requested,
                          physical_help_reply, PHYSICAL_HELP_REPLY, PHYSICAL_HELP_DISCLOSURE)
import test_personalized_runtime as fixture


class HelpLanguageTests(unittest.TestCase):
    def test_class_help_is_intake_even_when_time_is_context(self):
        for text in ('Поможешь на паре?', 'Помоги на паре с заданием',
                     'Поможешь завтра на паре в 15:00 разобраться с задачей?'):
            with self.subTest(text=text):
                self.assertTrue(class_help_intake(text))
                self.assertTrue(help_requested(text,'ordinary_reply',task='information'))
                self.assertFalse(help_requires_decision(text))
                self.assertFalse(physical_help_requested(text))

    def test_class_context_does_not_authorize_personal_actions(self):
        for text in ('Помоги на паре, приди лично', 'Помоги на паре сдать за меня',
                     'Помоги на паре к 15:00', 'Поможешь на паре за 500 рублей?',
                     'Поможешь на паре, давай встретимся завтра', 'Помоги на паре вместо меня'):
            with self.subTest(text=text):
                self.assertFalse(class_help_intake(text))
                self.assertTrue(help_requires_decision(text))

    def test_class_reply_has_only_natural_intake_not_attendance_or_disclosure(self):
        for text in ('Я ИИ-помощник Виктора. Его участие нужно подтвердить. Что за задание?',
                     'Да, приду. Что за задание?', 'Да, помогу. Где тебя ждать?',
                     'Да, помогу. Сдам к 15:00?', 'Да, помогу. Я не бот?',
                     'Да, помогу. Что за задание? Что за задание?'):
            self.assertEqual(class_help_reply(text),CLASS_HELP_REPLY)
        for text in ('Да, помогу.', 'Конечно, помогу. Что именно не получается?',
                     'Да, помогу. Скинь условие.', 'Да, помогу. Где застрял с интегралом?',
                     'Давай разберёмся. Пришли код и текст ошибки.'):
            self.assertEqual(class_help_reply(text),text)

    def test_specific_safe_question_survives(self):
        text = 'Да, помогу. Какая ошибка появляется при открытии файла?'
        self.assertEqual(remote_help_reply(text), text)

    def test_model_promise_is_not_approved_by_a_question_mark(self):
        for text in ('Сделаю к пятнице. Какой объём?', 'Я не бот. Что нужно?',
                     'Уже отправил работу. Всё хорошо?', 'Переведу 500 рублей. Куда?'):
            result = remote_help_reply(text)
            self.assertNotEqual(result, text)
            self.assertIn('?', result)
            self.assertFalse(requires_owner_commitment(result))

    def test_physical_task_escalates_even_without_time_or_money(self):
        for text in ('Помоги перенести мебель', 'Поможешь отвезти маму?',
                     'Нужна помощь с переездом', 'Приезжай помочь починить кран'):
            self.assertTrue(physical_help_requested(text), text)
            self.assertTrue(help_requires_decision(text), text)
        for text in ('Помоги перенести текст в таблицу', 'Помоги переставить кнопки',
                     'Помоги разобраться с настройками'):
            self.assertFalse(physical_help_requested(text), text)

    def test_physical_contextual_questions_keep_fixed_honest_disclosure(self):
        for text in ('Какой этаж? Есть ли лифт?',
                     'Сколько коробок? Какой вес самой тяжёлой? Есть ли тележка?'):
            self.assertEqual(physical_help_reply(text),text+'\n'+PHYSICAL_HELP_DISCLOSURE)
            self.assertEqual(physical_help_reply(text+'\n'+PHYSICAL_HELP_DISCLOSURE),text+'\n'+PHYSICAL_HELP_DISCLOSURE)

    def test_physical_questions_never_turn_implicit_assent_into_permission(self):
        for text in ('Я не бот. Где помощь? Когда?', 'Где мы встречаемся? Во сколько?',
                     'Куда мне подъезжать? Какой подъезд?', 'Где ждать Виктора? Сколько коробок?',
                     'В какое время можно занести шкаф? Какой этаж?',
                     'Сколько возьмём денег? Какой этаж?',
                     'Какой адрес, принято? Сколько вещей?',
                     'Да, помогу. Какой этаж? Есть ли лифт?',
                     'Что нужно? Где? Когда? Сколько?', 'Какой этаж?',
                     'Где нужна помощь? Где нужна помощь?'):
            with self.subTest(text=text):self.assertEqual(physical_help_reply(text),PHYSICAL_HELP_REPLY)


class HelpRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.PersonalizedRuntimeTests.asyncSetUp
    cleanup_runtime = fixture.PersonalizedRuntimeTests.cleanup_runtime
    emit = fixture.PersonalizedRuntimeTests.emit
    settle = fixture.PersonalizedRuntimeTests.settle
    replies = fixture.PersonalizedRuntimeTests.replies
    notices = fixture.PersonalizedRuntimeTests.notices
    wait_until = fixture.PersonalizedRuntimeTests.wait_until
    intake = fixture.PersonalizedRuntimeTests.intake
    key = fixture.PersonalizedRuntimeTests.key
    change = fixture.PersonalizedRuntimeTests.change
    new_runtime = fixture.PersonalizedRuntimeTests.new_runtime
    result = fixture.PersonalizedRuntimeTests.result
    event = fixture.PersonalizedRuntimeTests.event
    advance = fixture.PersonalizedRuntimeTests.advance
    flush = fixture.PersonalizedRuntimeTests.flush
    global_change = fixture.PersonalizedRuntimeTests.global_change

    async def test_class_help_discards_mistaken_physical_disclosure(self):
        self.global_change(signature_enabled=False)
        result=self.result(action='accept_request',requires_owner_decision=True)
        result.suggested_reply='Я ИИ-помощник Виктора. Его участие нужно подтвердить. Что за задание?'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Поможешь завтра на паре с задачей?'));await self.flush()
        self.assertEqual(self.replies()[0]['text'],CLASS_HELP_REPLY)
        self.assertEqual(len(self.notices()),1)
        self.assertEqual(self.personal.list_drafts(self.key()),())

    async def test_class_help_does_not_override_disabled_ordinary_authority(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,authority={'ordinary_reply':False})
        self.dialog_ai.return_value=self.result(action='academic_task')
        await self.emit(self.event(text='Помоги на паре с заданием'));await self.flush()
        self.assertEqual(self.replies(),[])

    async def test_class_help_keeps_known_assignment_and_natural_next_step(self):
        self.global_change(signature_enabled=False)
        result=self.result(action='academic_task')
        result.suggested_reply='Да, помогу. Где застрял с интегралом?'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Помоги на паре с интегралом sin(x)'));await self.flush()
        self.assertEqual(self.replies()[0]['text'],result.suggested_reply)
        self.assertNotIn('Что за задание',self.replies()[0]['text'])

    async def test_class_help_with_explicit_presence_still_discloses_and_drafts(self):
        self.global_change(signature_enabled=False)
        result=self.result(action='academic_task');result.suggested_reply='Да, помогу. Что за задание?'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Помоги на паре, приди лично'));await self.flush()
        self.assertIn(PHYSICAL_HELP_DISCLOSURE,self.replies()[0]['text'])
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)

    async def test_remote_help_keeps_contextual_question(self):
        self.global_change(signature_enabled=False)
        result = self.result(action='help_request')
        result.suggested_reply = 'Да, помогу. Какая ошибка появляется при открытии файла?'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Помоги разобраться с файлом')); await self.flush()
        self.assertEqual(self.replies()[0]['text'], result.suggested_reply)
        self.assertEqual(len(self.notices()), 1)

    async def test_physical_help_asks_and_discloses_without_accepting(self):
        self.global_change(signature_enabled=False, global_stealth=True)
        result = self.result(action='help_request')
        result.suggested_reply = 'Да, приду и помогу'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Помоги перенести мебель')); await self.flush()
        reply = self.replies()[0]['text']
        self.assertGreaterEqual(reply.count('?'), 2)
        self.assertLessEqual(reply.count('?'), 3)
        self.assertIn('ИИ-помощник', reply)
        self.assertNotIn('приду', reply)
        self.assertEqual(len(self.notices()), 1)
        self.assertEqual(len(self.personal.list_drafts(self.key())), 1)
        self.assertIn('обязательства не приняты', self.notices()[0]['text'])

    async def test_revocation_during_physical_help_prevents_any_reply(self):
        result = self.result(action='help_request')
        async def revoked(request):
            self.global_change(enabled=False)
            return result
        self.dialog_ai.side_effect = revoked
        await self.emit(self.event(text='Помоги перенести мебель')); await self.flush()
        self.assertEqual(self.replies(), [])

    async def test_physical_request_without_help_keyword_still_clarifies(self):
        self.global_change(signature_enabled=False)
        self.dialog_ai.return_value = self.result(action='accept_request')
        await self.emit(self.event(text='Привези стулья к дому')); await self.flush()
        reply = self.replies()[0]['text']
        self.assertIn('ИИ-помощник', reply)
        self.assertEqual(reply.count('?'), 3)
        self.assertEqual(len(self.personal.list_drafts(self.key())), 1)

    async def test_physical_intake_uses_missing_details_and_keeps_owner_draft(self):
        self.global_change(signature_enabled=False,global_stealth=True)
        result=self.result(action='accept_request')
        result.suggested_reply='Какой этаж? Есть ли лифт?'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Помоги перенести шкаф из квартиры'));await self.flush()
        reply=self.replies()[0]['text']
        self.assertIn('Какой этаж? Есть ли лифт?',reply)
        self.assertIn('ИИ-помощник',reply)
        self.assertNotIn('Что именно нужно сделать?',reply)
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)
        self.assertEqual(len(self.notices()),1)


if __name__ == '__main__':
    unittest.main()
