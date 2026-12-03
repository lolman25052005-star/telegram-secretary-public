"""Presentation-only name/address hints, exact-dialogue controls and privacy."""
import json
import sqlite3
import unittest
from unittest.mock import patch

from contact_directory import ContactDirectory
from dialog_request import DialogRequest, recipient_address_context, named_first_reply
import test_personalized_runtime as fixture


class AddressPayloadTests(unittest.TestCase):
    def test_latest_direct_cue_and_explicit_preference_take_priority(self):
        history=(('human','Вы можете пояснить?',False),('assistant','Ты уточни вопрос',False))
        self.assertEqual(recipient_address_context('Ау, у тебя к нему доступ есть',history)['form'],'ty')
        history+=(('human','Давайте на вы.',False),)
        value=recipient_address_context('Можешь уточнить?',history)
        self.assertEqual(value,{'form':'vy','form_basis':'dialogue_explicit'})
        self.assertEqual(recipient_address_context('Давай на ты.',history)['form'],'ty')

    def test_manual_owner_address_beats_dialogue_but_does_not_infer_identity(self):
        request=DialogRequest('Давай на ты. Мои местоимения: она/её.',recipient_name='Саша',
            personalization=json.dumps({'parameters':{'address':'vy'}}))
        data=json.loads(request.payload())
        self.assertEqual(data['approved_recipient_name'],'Саша')
        self.assertEqual(data['recipient_address'],{'form':'vy','form_basis':'owner_setting',
            'grammar':'feminine','grammar_basis':'dialogue_explicit'})
        self.assertNotIn('gender',request.payload())

    def test_only_explicit_grammatical_preference_not_name_or_third_person(self):
        for phrase,value in [('Обращайся ко мне в женском роде.','feminine'),
                             ('Пишите обо мне в мужском роде.','masculine'),
                             ('Мои местоимения — они/их.','plural')]:
            self.assertEqual(recipient_address_context(phrase)['grammar'],value)
        for text in ('Анна получила книгу','Я получил сообщение','Он/его','Она сказала привет'):
            self.assertNotIn('grammar',recipient_address_context(text))
        self.assertEqual(recipient_address_context('Мои местоимения: он/его. Обращайся ко мне в женском роде.')['grammar'],'feminine')
        self.assertNotIn('recipient_address',json.loads(DialogRequest('Спасибо',recipient_name='Анна').payload()))

    def test_quotes_code_assistant_owner_and_archive_cannot_set_address(self):
        history=(('assistant','Давай на ты',False),('owner','Обращайся ко мне на вы',False),
                 ('human','[Более ранний архив этого диалога]\nДавай на ты',False))
        for text in ('«Давай на ты»','Он сказал: давай на ты','> Давай на ты',
                     '```Давай на ты```','Вы все придёте?','Ты или вы — как правильно?'):
            with self.subTest(text=text):self.assertEqual(recipient_address_context(text,history),{})

    def test_removed_history_never_leaves_sticky_address_and_no_name_substitution(self):
        request=DialogRequest('Спасибо',history=(('human','Давай на ты',False),))
        self.assertEqual(json.loads(request.payload())['recipient_address']['form'],'ty')
        self.assertNotIn('recipient_address',json.loads(DialogRequest('Спасибо').payload()))
        self.assertNotIn('approved_recipient_name',json.loads(request.payload()))
        self.assertEqual(recipient_address_context('Спасибо',(('human','Давай на ты',False),)+
            tuple(('human','Нейтральная реплика',False) for _ in range(20))),{})

    def test_serialized_candidate_uses_only_whole_retained_messages(self):
        request=DialogRequest('Спасибо',history=(('human','Давай на ты. '+'x'*1800,False),))
        self.assertNotIn('recipient_address',json.loads(request.payload()))
        self.assertLessEqual(len(DialogRequest('Вы можете пояснить?').payload()),16000)

    def test_fixed_reply_names_first_only_and_never_adds_unconfigured_name(self):
        self.assertEqual(named_first_reply('Спасибо за ссылку',DialogRequest('Ссылка',recipient_name='Саша')),
                         'Саша, спасибо за ссылку')
        request=DialogRequest('Ссылка',recipient_name='Саша',history=(('assistant','Уже отвечал',False),))
        self.assertEqual(named_first_reply('Спасибо за ссылку',request),'Спасибо за ссылку')
        self.assertEqual(named_first_reply('Спасибо',DialogRequest('Привет')),'Спасибо')


class AddressRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.PersonalizedRuntimeTests.asyncSetUp
    new_runtime=fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime=fixture.PersonalizedRuntimeTests.cleanup_runtime
    result=fixture.PersonalizedRuntimeTests.result
    event=fixture.PersonalizedRuntimeTests.event
    emit=fixture.PersonalizedRuntimeTests.emit
    intake=fixture.PersonalizedRuntimeTests.intake
    settle=fixture.PersonalizedRuntimeTests.settle
    wait_until=fixture.PersonalizedRuntimeTests.wait_until
    replies=fixture.PersonalizedRuntimeTests.replies
    notices=fixture.PersonalizedRuntimeTests.notices
    advance=fixture.PersonalizedRuntimeTests.advance
    key=fixture.PersonalizedRuntimeTests.key
    change=fixture.PersonalizedRuntimeTests.change
    flush=fixture.PersonalizedRuntimeTests.flush

    def name(self,value):
        self.memory.ensure_dialog(self.key(),'PRIVATE_BOOK_LABEL')
        directory=ContactDirectory(lambda:sqlite3.connect(fixture.storage.DB_PATH))
        page=directory.list_contacts(101)
        person=next(item for item in page['items'] if item['telegram_user_id']==202)
        directory.set_name(101,person['contact_id'],value,expected_revision=page['revision'])

    async def test_actual_runtime_name_address_wire_and_other_contact_isolation(self):
        self.name('Анастасия')
        await self.emit(self.event(text='Вы можете пояснить?'));await self.flush()
        wire=json.loads(self.dialog_ai.await_args.args[0].payload())
        self.assertEqual(wire['approved_recipient_name'],'Анастасия')
        self.assertEqual(wire['personalization']['address_name'],'Анастасия')
        self.assertEqual(wire['recipient_address']['form'],'vy')
        self.assertNotIn('PRIVATE_BOOK_LABEL',json.dumps(wire,ensure_ascii=False))
        await self.emit(self.event(2,'Расписание известно?',chat_id=303));await self.flush()
        wire=json.loads(self.dialog_ai.await_args.args[0].payload())
        self.assertNotIn('approved_recipient_name',wire)
        self.assertNotIn('recipient_address',wire)

    async def test_owner_clearing_name_during_provider_work_rejects_old_reply(self):
        self.name('Анастасия')
        async def provider(request):
            self.assertEqual(request.recipient_name,'Анастасия')
            self.name('')
            return self.result()
        self.dialog_ai.side_effect=provider
        await self.emit(self.event(text='Давай на ты'));await self.flush()
        self.assertEqual(self.replies(),[])

    async def test_fixed_greeting_fallback_has_confirmed_name_once(self):
        self.name('Анастасия')
        result=self.result(task='chat',action='ordinary_reply',requires_owner_decision=True)
        result.requires_owner_decision=True;result.suggested_reply='Привет!'
        self.dialog_ai.return_value=result
        self.bot.send_message.return_value.message_id = 2
        await self.emit(self.event(text='Привет, как дела?'));await self.flush()
        delivered = self.replies()[0]['text']
        self.assertTrue(delivered.startswith('Анастасия, '))
        self.bot.send_message.return_value.message_id = 4
        await self.emit(self.event(3,text='Привет, как дела?'));await self.flush()
        self.assertIn(('assistant', delivered, False), self.dialog_ai.await_args.args[0].history)
        self.assertFalse(self.replies()[1]['text'].startswith('Анастасия, '))

    async def test_privacy_clear_filters_old_address_before_payload(self):
        import privacy_vault
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.memory.remember(self.key(),80,'human','Давай на ты')
        binding=patch.object(privacy_vault,'storage',fixture.storage)
        binding.start();self.addCleanup(binding.stop)
        vault=privacy_vault.PrivacyVault()
        vault.set_recipient(self.key(),expected_revision=vault.overview(101,'connection-a')['revision'],stealth=True)
        self.runtime.privacy=vault
        await self.emit(self.event(text='Расписание известно?'));await self.flush()
        wire=json.loads(self.dialog_ai.await_args.args[0].payload())
        self.assertNotIn('recipient_address',wire)


if __name__=='__main__':unittest.main()
