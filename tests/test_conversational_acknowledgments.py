"""Ordinary conversation does not approve a model's proposed external action.

Synthetic messages, SQLite, providers and sends only; incoming links are inert.
"""
from contextlib import closing
import sqlite3
import unittest

import test_personalized_runtime as fixture
from reply_safety import conversational_fallback, help_requested, requires_owner_commitment


SHARED = ('У меня тоже только гостищев https://disk.yandex.ru/d/synthetic-example\n'
          'Тут есть презентации всякие с ЭОРа и студентов')
PROMISED = ('Спасибо, посмотрю материалы. Если среди них найдутся подходящие по вывихам '
            'и переломам, возьмём их за основу презентации')


class ConversationBoundaryTests(unittest.TestCase):
    def test_conversational_punctuation_gratitude_and_checkins_skip_study_search(self):
        from academic_retrieval import resolve_academic_query
        from reply_style import short_social_intent
        for message, intent in (('Приветик)) 👋','greeting'), ('Бро, привет!)','greeting'),
                ('Спасибо огромное) 🙏🏻','thanks'), ('Огромное спасибо ❤️','thanks'),
                ('Брат, привет! Как твоё настроение?)','checkin'), ('Как у тебя дела?))','checkin'),
                ('ПРИВЕТ 👋 КАК ТЫ?','checkin'), ('Спасибо большое ☺️🫶🏻','thanks'),
                ('Доброе утро ☀️','greeting')):
            with self.subTest(intent=intent):
                self.assertEqual(short_social_intent(message), intent)
                self.assertFalse(resolve_academic_query(message, [('human','Когда будет экзамен?',False)]).text)
                self.assertTrue(conversational_fallback(message, 'Это решение он принимает лично'))
                self.assertIsNone(conversational_fallback(message, 'Рад тебя слышать'))
        self.assertEqual(conversational_fallback('Приветик!)','Это решение он принимает лично'), 'Привет!')
        self.assertEqual(conversational_fallback('Добрый день!','Это решение он принимает лично'), 'Здравствуйте!')

    def test_greeting_never_consumes_an_added_question_link_or_task(self):
        from reply_style import short_social_intent
        for message in ('Привет) когда экзамен по гигиене?', 'Спасибо, а во сколько встречаемся?',
                'Бро, можешь оплатить?', 'Приветик https://example.org', 'Спасибо! Пришли файл',
                '🙏🙂', 'https://example.org/привет', 'при.вет', 'Спасибо 2️⃣', 'Как ты решил этот тест?'):
            with self.subTest(message=message):
                self.assertIsNone(short_social_intent(message))
                self.assertIsNone(conversational_fallback(message, 'Это решение он принимает лично', blocked=True))

    def test_material_receipt_replaces_promised_work_not_just_its_flag(self):
        reply = conversational_fallback(SHARED, PROMISED, blocked=True)
        self.assertIn('Спасибо за ссылку', reply)
        self.assertNotIn('возьмём', reply)
        self.assertNotIn('посмотрю', reply)
        self.assertFalse(requires_owner_commitment(reply))
        self.assertIsNotNone(conversational_fallback(SHARED, PROMISED, blocked=False))

    def test_natural_safe_response_is_preserved_and_read_claim_is_not(self):
        self.assertIsNone(conversational_fallback(SHARED, 'Спасибо! Это полезная подборка.'))
        self.assertIsNotNone(conversational_fallback(SHARED, 'Я открыл ссылку и изучил материалы.'))

    def test_substantive_requests_do_not_get_reclassified_as_receipts(self):
        for incoming in ('Вот материалы https://example.invalid/file, сделай презентацию.',
                         'Вот материалы https://example.invalid/file, оплати 500 рублей.',
                         'Вот материалы https://example.invalid/file, встреча завтра в 10:00.',
                         'Вот материалы https://example.invalid/file, это правило действует?',
                         'Вот материалы https://example.invalid/file, отправь их другому человеку.',
                         'Объясни, какой срок у меня для сдачи задолженности?'):
            with self.subTest(incoming=incoming):
                self.assertIsNone(conversational_fallback(incoming, PROMISED, blocked=True))

    def test_explanation_is_reply_not_future_help_but_work_and_terms_remain(self):
        for text in ('Объясни положение о пересдаче', 'Помоги понять расписание пары завтра',
                     'Поможешь разобраться, что написано в этом пункте?'):
            with self.subTest(text=text):
                self.assertFalse(help_requested(text, 'ordinary_reply', task='information'))
        for text in ('Помоги подготовить презентацию', 'Помоги с курсовой к следующей пятнице',
                     'Помоги, оплати 500 рублей'):
            with self.subTest(text=text):
                self.assertTrue(help_requested(text, 'ordinary_reply', task='information'))
        self.assertTrue(help_requested('Помоги с задачей', 'academic_task', task='information'))


class ConversationRuntimeTests(unittest.IsolatedAsyncioTestCase):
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

    def draft_count(self):
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            return db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0]

    async def test_screenshot_share_material_metadata_sends_ack_without_draft(self):
        result = self.result(task='information', action='share_material', suggested_style='business',
                             requires_owner_decision=True, verification_required=False,
                             verification='not_needed')
        result.requires_owner_decision = True
        result.suggested_reply = PROMISED
        self.dialog_ai.return_value = result
        await self.emit(self.event(text=SHARED)); await self.flush()
        self.assertEqual(len(self.replies()), 1)
        self.assertIn('Спасибо за ссылку', self.replies()[0]['text'])
        self.assertNotIn('посмотрю', self.replies()[0]['text'])
        self.assertNotIn('за основу', self.replies()[0]['text'])
        self.assertEqual(self.draft_count(), 0)
        self.assertEqual(self.notices(), [])
        # Provider result itself remains unchanged; no action or truth flag was granted.
        self.assertEqual(result.suggested_reply, PROMISED)
        self.assertTrue(result.requires_owner_decision)

    async def test_no_owner_draft_for_mistaken_greeting_and_no_canned_normal_reply(self):
        result = self.result(task='chat', action='ordinary_reply', requires_owner_decision=True)
        result.requires_owner_decision = True; result.suggested_reply = 'Привет!'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Привет, как дела?')); await self.flush()
        self.assertIn('Я на связи', self.replies()[0]['text'])
        natural = self.result(); natural.suggested_reply = 'Спасибо за подборку! А какая тебе понравилась?'
        self.dialog_ai.return_value = natural
        await self.emit(self.event(2, text=SHARED)); await self.flush()
        self.assertIn(natural.suggested_reply, self.replies()[1]['text'])
        self.assertEqual(self.draft_count(), 0)

    async def test_explanation_answer_survives_help_word_without_owner_notice(self):
        result = self.result(task='information', action='ordinary_reply')
        result.suggested_reply = 'В указанном пункте отдельно описаны порядок пересдачи и исключения.'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Помоги понять, что означает это сообщение')); await self.flush()
        self.assertIn(result.suggested_reply.rstrip('.'), self.replies()[0]['text'])
        self.assertNotIn('да, помогу', self.replies()[0]['text'])
        self.assertEqual(self.notices(), [])
        self.assertEqual(self.draft_count(), 0)

    async def test_real_owner_money_and_time_conditions_remain_guarded(self):
        for mid, (incoming, proposed) in enumerate((
                ('Помоги, оплати 500 рублей', 'Оплачу 500 рублей'),
                ('Поможешь с курсовой к следующей пятнице?', 'Сделаю к пятнице'),
                ('Встретимся завтра в 10:00?', 'Да, приду завтра в 10:00')), 1):
            with self.subTest(incoming=incoming):
                result = self.result(task='information', action='ordinary_reply')
                result.suggested_reply = proposed
                self.dialog_ai.return_value = result
                await self.emit(self.event(mid, text=incoming)); await self.flush()
                self.assertNotIn(proposed, self.replies()[-1]['text'])
                self.assertNotIn('да, помогу', self.replies()[-1]['text'])
                self.assertEqual(self.draft_count(), mid)

    async def test_authority_disabled_and_mid_model_revocation_still_win(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.personal.configure(self.key(), expected_revision=0, authority={'ordinary_reply':False})
        result = self.result(action='share_material', requires_owner_decision=True)
        result.suggested_reply = PROMISED; self.dialog_ai.return_value = result
        await self.emit(self.event(text=SHARED)); await self.flush()
        self.assertEqual(self.replies(), [])
        current = self.personal.snapshot(self.key())
        self.personal.configure(self.key(), expected_revision=current.revision, authority={'ordinary_reply':True})
        async def revoked(request):
            self.global_change(signature_enabled=False)
            return result
        self.dialog_ai.side_effect = revoked
        await self.emit(self.event(2, text=SHARED)); await self.flush()
        self.assertEqual(self.replies(), [])

    async def test_applicability_without_verified_source_stays_a_draft(self):
        result = self.result(task='information', verification_required=True, verification='unavailable')
        result.suggested_reply = 'Это правило точно действует для тебя.'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Объясни, это правило действует для меня?')); await self.flush()
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.draft_count(), 1)


if __name__ == '__main__':
    unittest.main()
