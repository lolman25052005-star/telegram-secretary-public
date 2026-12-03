"""Claude B-1/B-2/B-3/C-1/C-5/C-6: synthetic dispatch, no network or keys."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from contextlib import closing
import sqlite3

from telegram.error import TimedOut
from dialog_request import DialogRequest
from reply_style import format_owner_reply
from test_business_runtime import analysis, runtime_module
import test_personalized_runtime as runtime_fixture
import test_owner_drafts as draft_fixture


class ReplyBoundaryTests(unittest.TestCase):
    def test_B1_false_model_flag_does_not_authorize_commitments(self):
        for text in ('Да, Виктор переведёт 5000 до пятницы', 'Виктор придёт в субботу в 9:00',
                     'Договорились, буду завтра', 'Оплачу 500 рублей', 'Обещаю выполнить'):
            for stealth in (False, True):
                with self.subTest(text=text, stealth=stealth):
                    reply=runtime_module.safe_reply(analysis(suggested_reply=text), stealth=stealth)
                    self.assertIn(runtime_module.OWNER_DECISION_REPLY, reply)
                    self.assertNotIn(text, reply)

    def test_B1_academic_schedule_is_not_a_personal_promise(self):
        for text in ('Пара в 9:00 в ауд. 202', 'Пара в 9:00, аудитория 202',
                     'Пара завтра в 9:00\nЭкзамен сегодня в 14:30'):
            with self.subTest(text=text):
                self.assertEqual(runtime_module.safe_reply(analysis(suggested_reply=text), stealth=True),text)
                self.assertEqual(runtime_module.safe_reply(analysis(suggested_reply=text+'\n\n'+runtime_module.SIGNATURE), stealth=True),text)

    def test_B3_custom_style_is_independent_of_signature(self):
        for stealth in (False,True):
            with self.subTest(stealth=stealth):
                request=DialogRequest('Вопрос?',custom_style='Коротко и спокойно',stealth=stealth)
                self.assertEqual(json.loads(request.payload())['owner_reply_style'],'Коротко и спокойно')
                self.assertTrue(request.has_private_policy)

    def test_C5_identity_denial_never_reaches_peer(self):
        for text in ('Нет, я не бот, это я, Виктор', 'Я человек', 'Это я, Виктор',
                     'Я живой человек, не бот'):
            with self.subTest(text=text):
                reply=runtime_module.safe_reply(analysis(suggested_reply=text),stealth=True)
                self.assertIn('автоматический',reply)
                self.assertNotIn(text,reply)

    def test_C5_nbsp_signature_is_stripped_before_single_footer(self):
        body='Привет\n\n—\u00a0AI\u00a0помощник\u00a0Виктора'
        self.assertEqual(runtime_module.safe_reply(analysis(suggested_reply=body)),
                         'Привет\n\n'+runtime_module.SIGNATURE)

    def test_C2_formatting_does_not_depend_on_personalization(self):
        self.assertEqual(runtime_module.safe_reply(analysis(suggested_reply='Ок 🙂.'),
                         stealth=True,owner_style=False),'Ок')

    def test_C15_abbreviations_survive_even_in_short_multiline_replies(self):
        for text in ('т. к.','и т. д.','и т. п.','см.','млн.','тыс.','мин.','проф.','e.g.','i.e.','etc.'):
            with self.subTest(text=text):self.assertEqual(format_owner_reply(text),text)
        self.assertEqual(format_owner_reply('Понял.\nЕсть справка и т. п.'),'Понял\nЕсть справка и т. п.')
        self.assertEqual(format_owner_reply('Ок ⭐ ⌛ ⏰ ‼ ↗'),'Ок')


class ReplyRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=runtime_fixture.PersonalizedRuntimeTests.asyncSetUp
    cleanup_runtime=runtime_fixture.PersonalizedRuntimeTests.cleanup_runtime
    emit=runtime_fixture.PersonalizedRuntimeTests.emit
    settle=runtime_fixture.PersonalizedRuntimeTests.settle
    replies=runtime_fixture.PersonalizedRuntimeTests.replies
    notices=runtime_fixture.PersonalizedRuntimeTests.notices
    wait_until=runtime_fixture.PersonalizedRuntimeTests.wait_until
    intake=runtime_fixture.PersonalizedRuntimeTests.intake
    key=runtime_fixture.PersonalizedRuntimeTests.key
    change=runtime_fixture.PersonalizedRuntimeTests.change
    new_runtime=runtime_fixture.PersonalizedRuntimeTests.new_runtime
    result=runtime_fixture.PersonalizedRuntimeTests.result
    event=runtime_fixture.PersonalizedRuntimeTests.event
    advance=runtime_fixture.PersonalizedRuntimeTests.advance
    flush=runtime_fixture.PersonalizedRuntimeTests.flush
    global_change=runtime_fixture.PersonalizedRuntimeTests.global_change

    async def test_public_search_uses_literal_peer_words_and_existing_delivery_gates(self):
        self.global_change(enabled=False,signature_enabled=False)
        self.dialog_ai.return_value=self.result(task='information')
        answer='Открыто с 10 утра\nhttps://museum.example.org/hours'
        with patch('public_web_search.answer_public_query',new_callable=AsyncMock,return_value=answer) as search:
            await self.emit(self.event(text='Найди в интернете часы работы музея'));await self.flush()
        self.assertEqual(search.await_args.args[0], 'часы работы музея')
        self.assertIn('https://museum.example.org/hours',self.replies()[0]['text'])
        self.dialog_ai.return_value=self.result(task='proposal',action='financial',requires_owner_decision=True)
        with patch('public_web_search.answer_public_query',new_callable=AsyncMock) as denied:
            await self.emit(self.event(2,text='Найди в интернете билеты и оплати их'));await self.flush()
        denied.assert_not_awaited()

    async def test_B1_commitment_creates_owner_draft_even_when_personalization_off(self):
        self.global_change(enabled=False,signature_enabled=False)
        result=self.result();result.suggested_reply='Да, Виктор переведёт 5000 до пятницы'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Как ответишь?'));await self.flush()
        self.assertEqual(self.replies()[0]['text'],runtime_module.OWNER_DECISION_REPLY)
        drafts=self.personal.list_drafts(self.key())
        self.assertEqual(len(drafts),1)
        self.assertEqual(drafts[0]['body'],result.suggested_reply)
        self.assertEqual(self.personal.pending_drafts(101)['pending_count'],1)

    async def test_B3_custom_style_signature_personalization_full_dispatch_matrix(self):
        import privacy_vault
        from privacy_vault import PrivacyVault
        binding=patch.object(privacy_vault,'storage',runtime_fixture.storage)
        binding.start();self.addCleanup(binding.stop)
        self.runtime.privacy=PrivacyVault()
        self.memory.ensure_dialog(self.key(),'Synthetic')
        number=0
        for enabled in (False,True):
            for signature in (False,True):
                for custom in ('','Коротко и спокойно'):
                    with self.subTest(enabled=enabled,signature=signature,custom=bool(custom)):
                        number+=1
                        self.global_change(enabled=enabled,signature_enabled=signature)
                        revision=self.runtime.privacy.overview(101,'connection-a')['revision']
                        self.runtime.privacy.set_recipient(self.key(),expected_revision=revision,
                            stealth=True,custom_style=custom)
                        before=len(self.replies())
                        await self.emit(self.event(number,text='Новый вопрос?'));await self.flush()
                        self.assertEqual(len(self.replies()),before+1)
                        self.assertEqual(self.replies()[-1]['text'].count(runtime_module.SIGNATURE),int(signature))
                        self.assertEqual(self.dialog_ai.await_args.args[0].custom_style,custom)

    async def test_B2_academic_flag_true_and_false_accept_receipt_without_solution(self):
        self.global_change(signature_enabled=False)
        for number,flag in enumerate((True,False),1):
            result=self.result(action='academic_task',requires_owner_decision=flag)
            result.requires_owner_decision=flag;result.suggested_reply='Ответ: 42'
            self.dialog_ai.return_value=result
            await self.emit(self.event(number,text='Помоги разобраться с задачей по химии'))
            await self.flush()
        self.assertEqual(len(self.replies()),2)
        self.assertTrue(all('да, помогу' in r['text'] and '?' in r['text'] for r in self.replies()))
        self.assertTrue(all('42' not in r['text'] for r in self.replies()))
        self.assertEqual(len(self.notices()),2)

    async def test_C1_failed_notice_does_not_accept_help(self):
        self.global_change(signature_enabled=False)
        self.runtime.notify=AsyncMock(side_effect=TimedOut())
        self.dialog_ai.return_value=self.result(action='help_request')
        await self.emit(self.event(text='Поможешь разобраться с настройками?'));await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertNotIn('да, помогу',self.replies()[0]['text'])
        with closing(sqlite3.connect(runtime_fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT status FROM owner_journal').fetchall(),[('error',)])

    async def test_C1_unconfirmed_guard_notice_does_not_accept_help(self):
        self.global_change(signature_enabled=False)
        self.runtime.notify=AsyncMock(return_value=None)
        self.dialog_ai.return_value=self.result(action='help_request')
        await self.emit(self.event(text='Поможешь разобраться с настройками?'));await self.flush()
        self.assertNotIn('да, помогу',self.replies()[0]['text'])

    async def test_C2_help_notice_without_personalization_and_duplicate_update(self):
        self.global_change(enabled=False,signature_enabled=False)
        self.dialog_ai.return_value=analysis(dialog_summary='Помощь',importance=0,suggested_reply='Не могу')
        event=self.event(text='Помоги разобраться с задачей')
        await self.emit(event);await self.flush();await self.emit(event);await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('да, помогу',self.replies()[0]['text'])
        self.assertIn('?',self.replies()[0]['text'])
        self.assertEqual(len(self.notices()),1)

    async def test_B2_conditions_require_decision_and_exactly_one_owner_notice(self):
        self.global_change(signature_enabled=False)
        self.dialog_ai.return_value=self.result(action='academic_task',requires_owner_decision=True)
        await self.emit(self.event(text='Помоги с курсачом до пятницы, заплачу'));await self.flush()
        self.assertIn('подтвердить срок не могу',self.replies()[0]['text'])
        self.assertEqual(len(self.notices()),1)
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)

    async def test_C5_direct_identity_question_is_deterministic_even_if_model_unavailable(self):
        self.global_change(signature_enabled=False,global_stealth=True)
        self.dialog_ai.side_effect=RuntimeError('model unavailable')
        for number,text in enumerate(('ты бот?','это автоответчик?','Виктор, это ты?'),1):
            await self.emit(self.event(number,text));await self.flush(120)
        self.assertEqual(len(self.replies()),3)
        self.assertTrue(all('автоматический' in r['text'] for r in self.replies()))
        self.dialog_ai.assert_not_awaited()

    async def test_N9_calendar_obeys_ordinary_reply_authority(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,authority={'ordinary_reply':False})
        from calendar_business import CalendarReply
        calendar=AsyncMock(return_value=CalendarReply('Тестовая доступность',(1,)))
        calendar.wants=lambda *a,**kw:True
        self.runtime.calendar_reply=calendar
        await self.emit(self.event(text='Завтра свободен в 12:00?'));await self.flush()
        self.assertFalse(self.replies());calendar.assert_not_awaited()

    async def test_review_B2_spelled_deadlines_do_not_accept_help(self):
        self.global_change(signature_enabled=False)
        for number,text in enumerate(('Помоги с курсовой к следующей пятнице',
                                     'Помоги с курсовой, сдача завтра'),1):
            with self.subTest(text=text):
                self.dialog_ai.return_value=self.result(action='academic_task',requires_owner_decision=True)
                before=len(self.personal.list_drafts(self.key())) if number>1 else 0
                await self.emit(self.event(number,text=text));await self.flush()
                self.assertIn('подтвердить срок не могу',self.replies()[-1]['text'])
                self.assertEqual(len(self.personal.list_drafts(self.key())),before+1)

    async def test_review_B1_named_month_and_academic_money_require_draft(self):
        self.global_change(signature_enabled=False)
        for number,text in enumerate(('Встреча назначена на 12 октября',
                                     'Пара завтра. Стоимость участия 5000 рублей',
                                     'Пара завтра. Встреча назначена на 12 октября',
                                     'После пары верну деньги завтра',
                                     'Экзамен завтра; заберу документы в 10:00'),1):
            with self.subTest(text=text):
                result=self.result();result.suggested_reply=text
                self.dialog_ai.return_value=result
                await self.emit(self.event(number,text='Как ответишь?'));await self.flush()
                self.assertEqual(self.replies()[-1]['text'],runtime_module.OWNER_DECISION_REPLY)
                self.assertEqual(len(self.personal.list_drafts(self.key())),number)

    async def test_review_C5_comma_identity_question_is_not_impersonated(self):
        self.global_change(signature_enabled=False)
        result=self.result();result.suggested_reply='Да, это я'
        self.dialog_ai.return_value=result
        for number,text in enumerate(('Это ты, Виктор?','Ты настоящий человек?'),1):
            await self.emit(self.event(number,text=text));await self.flush()
            self.assertIn('автоматический',self.replies()[-1]['text'])
        self.dialog_ai.assert_not_awaited()

    async def test_review_owner_decision_fixed_reply_does_not_override_no_reply_authority(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,authority={'ordinary_reply':False})
        result=self.result();result.suggested_reply='Обещаю оплатить'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Как ответишь?'));await self.flush()
        self.assertFalse(self.replies())
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)

    async def test_C3_offline_owner_message_neither_pauses_nor_learns(self):
        from telegram import Message, Update
        self.memory.ensure_dialog(self.key(),'Synthetic')
        original=self.event(owner=True,text='Автоматическое приветствие').business_message
        value=Message.de_json(dict(original.to_dict(),is_from_offline=True),self.bot)
        await self.emit(Update(1,business_message=value));await self.settle()
        self.assertEqual(self.personal.owner_boundary(self.key()),(0.0,0))
        self.assertFalse(self.personal.snapshot(self.key()).speech_measurements)
        await self.emit(self.event(2,text='Новый вопрос'));await self.flush()
        self.assertEqual(len(self.replies()),1)

    async def test_N2_foreign_connection_has_no_durable_side_effects(self):
        self.connection.user.id=404
        with closing(sqlite3.connect(runtime_fixture.storage.DB_PATH)) as db:
            before={row[0]:db.execute('SELECT count(*) FROM "'+row[0]+'"').fetchone()[0]
                    for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        epoch=self.runtime._catalog_connection_epoch
        self.runtime.connection_changed(self.connection)
        await self.emit(self.event());await self.settle()
        await self.emit(self.event(2,owner=True));await self.settle()
        self.assertEqual(self.runtime._catalog_connection_epoch,epoch)
        with closing(sqlite3.connect(runtime_fixture.storage.DB_PATH)) as db:
            after={row[0]:db.execute('SELECT count(*) FROM "'+row[0]+'"').fetchone()[0]
                   for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        self.assertEqual(after,before)

    async def test_H6_duplicate_provider_rejection_gives_fixed_reply_without_second_model(self):
        from abuse_limits import AbuseRejected
        self.dialog_ai.side_effect=AbuseRejected('abuse_duplicate')
        await self.emit(self.event(text='Как дела?'));await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('уже обработан',self.replies()[0]['text'])
        self.assertEqual(self.dialog_ai.await_count,1)

    async def test_duplicate_hint_not_replayed_when_telegram_receipt_is_lost(self):
        from abuse_limits import AbuseRejected
        self.dialog_ai.side_effect=AbuseRejected('abuse_duplicate')
        self.bot.send_message.side_effect=TimedOut()
        event=self.event(text='Как дела?')
        await self.emit(event);await self.flush()
        await self.emit(event);await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('уже обработан',self.replies()[0]['text'])
        self.dialog_ai.assert_awaited_once()

    async def test_duplicate_hint_checks_current_telegram_rights_before_send(self):
        from abuse_limits import AbuseRejected
        self.dialog_ai.side_effect=AbuseRejected('abuse_duplicate')
        send=self.runtime._fixed_peer_reply
        async def withdrawn(*args,**kwargs):
            with patch.object(self.runtime,'_trusted_connection',new_callable=AsyncMock,return_value=False):
                return await send(*args,**kwargs)
        with patch.object(self.runtime,'_fixed_peer_reply',side_effect=withdrawn) as attempted:
            await self.emit(self.event(text='Как дела?'));await self.flush()
        attempted.assert_awaited_once()
        self.assertEqual(self.replies(),[])

    async def test_owner_reply_cancels_duplicate_hint_before_delivery(self):
        from abuse_limits import AbuseRejected
        self.dialog_ai.side_effect=AbuseRejected('abuse_duplicate')
        send=self.runtime._fixed_peer_reply
        async def intervene(*args,**kwargs):
            await self.emit(self.event(2,text='Я уже ответил',owner=True))
            return await send(*args,**kwargs)
        with patch.object(self.runtime,'_fixed_peer_reply',side_effect=intervene) as attempted:
            await self.emit(self.event(text='Как дела?'));await self.flush()
        attempted.assert_awaited_once()
        self.assertEqual(self.replies(),[])


class DraftResultTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=draft_fixture.OwnerDraftTests.asyncSetUp
    transport=draft_fixture.OwnerDraftTests.transport
    draft=draft_fixture.OwnerDraftTests.draft
    text_update=draft_fixture.OwnerDraftTests.text_update
    callback_update=draft_fixture.OwnerDraftTests.callback_update
    emit=draft_fixture.OwnerDraftTests.emit
    settle=draft_fixture.OwnerDraftTests.settle
    button=draft_fixture.OwnerDraftTests.button
    click=draft_fixture.OwnerDraftTests.click
    peer_calls=draft_fixture.OwnerDraftTests.peer_calls
    row=draft_fixture.OwnerDraftTests.row
    preview=draft_fixture.OwnerDraftTests.preview

    async def test_C6_confirmation_timeout_does_not_change_sent_into_error(self):
        await self.preview()
        transport=self.transport
        failed=False
        async def send(**kwargs):
            nonlocal failed
            if kwargs['chat_id']==101 and '✅ Отправлен' in kwargs['text'] and not failed:
                failed=True;raise TimedOut()
            return await transport(**kwargs)
        self.bot.send_message.side_effect=send
        await self.click('Отправить')
        self.assertEqual(self.row()['state'],'sent')
        self.assertEqual(len(self.peer_calls()),1)
        self.assertFalse(any('⚠️ Ошибка' in item[1]['text'] for item in self.sent))
        await self.click('Отправить')
        self.assertEqual(len(self.peer_calls()),1)
        self.assertIn('✅ Отправлен',self.sent[-1][1]['text'])


if __name__=='__main__':unittest.main()
