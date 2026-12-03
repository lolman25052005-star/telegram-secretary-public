"""Synthetic owner-only contact selection and one-shot atomic intake."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from contact_directory import ContactDirectory
from owner_contacts import (ContactSelectionError, OwnerContactRequests, PickerRequest,
    ordinary_owner_identity, picker_keyboard, receive_shared_users, start_contact_picker)


class OwnerContactRequestTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'synthetic.db'
        self.connect = lambda: sqlite3.connect(self.path, timeout=.1)
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.now = 1700000000.
        self.store = OwnerContactRequests(self.connect, clock=lambda: self.now)
        self.store.initialize()
        self.directory = ContactDirectory(self.connect)

    def users(self, number=1):
        return [{'user_id': 202 + n, 'first_name': f'Человек {n}', 'username': None}
                for n in range(number)]

    def rows(self):
        with closing(self.connect()) as db:
            return db.execute('SELECT * FROM owner_contact_requests ORDER BY token').fetchall()

    def test_add_ten_once_without_grants_or_messages(self):
        request = self.store.activate(101, 99, 1)
        result = self.store.consume(101, 99, 2, request.request_id, self.users(10))
        self.assertEqual(len(result['contact_ids']), 10)
        self.assertFalse(result['merged'])
        self.assertEqual(self.directory.list_contacts(101)['total'], 10)
        snapshot = self.rows()
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101, 99, 2, request.request_id, self.users(10))
        self.assertEqual(self.rows(), snapshot)
        with closing(self.connect()) as db:
            for forbidden in ('messages', 'dialog_memory', 'privacy_grants'):
                self.assertIsNone(db.execute('SELECT name FROM sqlite_master WHERE name=?', (forbidden,)).fetchone())

    def test_conflicting_confirmed_names_preserve_cards_and_consume_selection_once(self):
        card = self.directory.import_contacts(101, [{'source_key':'phone:1','name':'Private label'}])['contact_ids'][0]
        first = self.store.activate(101,99,1)
        account = self.store.consume(101,99,2,first.request_id,self.users())['contact_ids'][0]
        self.directory.set_name(101,card,'Имя А',expected_revision=self.directory.list_contacts(101)['revision'])
        self.directory.set_name(101,account,'Имя Б',expected_revision=self.directory.list_contacts(101)['revision'])
        before = self.directory.list_contacts(101)
        token = self.store.issue_link_token(101,card)
        request = self.store.activate(101,99,3,token=token)
        result = self.store.consume(101,99,4,request.request_id,self.users())
        self.assertEqual(result,{'contact_ids':(), 'merged':False, 'conflict':'confirmed_name'})
        self.assertEqual(self.directory.list_contacts(101),before)
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101,99,4,request.request_id,self.users())

    def test_conflict_savepoint_reverts_any_partial_selection_before_notice(self):
        from contact_directory import ContactDirectoryError
        class PartialDirectory:
            @staticmethod
            def accept_telegram_selection(db, *_args, **_kwargs):
                db.execute("INSERT INTO settings VALUES('synthetic_partial','must_rollback')")
                raise ContactDirectoryError('contact_merge_conflict')
        self.store.directory_factory=PartialDirectory
        request=self.store.activate(101,99,1)
        result=self.store.consume(101,99,2,request.request_id,self.users())
        self.assertEqual(result['conflict'],'confirmed_name')
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute("SELECT value FROM settings WHERE key='synthetic_partial'").fetchone())
            self.assertIsNotNone(db.execute('SELECT consumed_at FROM owner_contact_requests').fetchone()[0])

    def test_unknown_wrong_owner_wrong_bot_and_old_service_leave_no_changes(self):
        request = self.store.activate(101, 99, 20)
        snapshot = self.rows()
        for owner, bot, message, request_id in ((999,99,21,request.request_id),
                (101,98,21,request.request_id),(101,99,21,request.request_id+1),
                (101,99,19,request.request_id)):
            with self.subTest(owner=owner,bot=bot,message=message,request_id=request_id):
                with self.assertRaises(ContactSelectionError):
                    self.store.consume(owner, bot, message, request_id, self.users())
                self.assertEqual(self.rows(), snapshot)

    def test_expired_request_and_deep_link_cannot_restart_timer(self):
        card = self.directory.import_contacts(101, [{'source_key':'row:1','name':'Пример'}])['contact_ids'][0]
        token = self.store.issue_link_token(101, card)
        self.now += 600
        snapshot = self.rows()
        with self.assertRaises(ContactSelectionError):
            self.store.activate(101,99,1,token=token)
        self.assertEqual(self.rows(), snapshot)
        active = self.store.activate(101,99,2)
        self.now += 600
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101,99,3,active.request_id,self.users())

    def test_explicit_link_requires_one_user_and_merges_only_selected_card(self):
        cards = self.directory.import_contacts(101, [{'source_key':f'row:{n}','name':'Одно имя'}
                                                    for n in range(2)])['contact_ids']
        initial = self.store.activate(101,99,1)
        survivor = self.store.consume(101,99,2,initial.request_id,self.users())['contact_ids'][0]
        token = self.store.issue_link_token(101,cards[0])
        linked = self.store.activate(101,99,3,token=token)
        before = self.rows()
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101,99,4,linked.request_id,self.users(2))
        self.assertEqual(self.rows(),before)
        result = self.store.consume(101,99,5,linked.request_id,self.users())
        self.assertEqual(result,{'contact_ids':(survivor,),'merged':True})
        self.assertEqual(self.directory.get(101,cards[1])['link_state'],'unlinked')
        self.assertEqual(self.directory.list_contacts(101)['total'],2)

    def test_target_bound_to_other_id_rejects_atomically(self):
        first = self.store.activate(101,99,1)
        target = self.store.consume(101,99,2,first.request_id,self.users())['contact_ids'][0]
        token = self.store.issue_link_token(101,target)
        request = self.store.activate(101,99,3,token=token)
        before = self.rows()
        with self.assertRaises(ValueError):
            self.store.consume(101,99,4,request.request_id,[{'user_id':303,'first_name':'Другой'}])
        self.assertEqual(self.rows(),before)
        self.assertEqual(self.directory.get(101,target)['telegram_user_id'],202)

    def test_adapter_failure_rolls_back_directory_and_consumption(self):
        request = self.store.activate(101,99,1)
        before = self.rows()
        with closing(self.connect()) as db,db:
            db.execute('''CREATE TRIGGER fail_picker BEFORE UPDATE OF consumed_at ON owner_contact_requests
                BEGIN SELECT RAISE(ABORT,'synthetic failure'); END''')
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.consume(101,99,2,request.request_id,self.users())
        self.assertEqual(self.rows(),before)
        self.assertEqual(self.directory.list_contacts(101)['total'],0)

    def test_replayed_start_no_write_and_invalid_selection_does_not_consume(self):
        request = self.store.activate(101,99,1)
        before = self.rows()
        with self.assertRaises(ContactSelectionError):
            self.store.activate(101,99,1)
        for users in ([],self.users(11),[{'user_id':101,'first_name':'Владелец'}],
                      self.users()+self.users(),[{'user_id':True,'first_name':'Некорректно'}]):
            with self.assertRaises(ContactSelectionError):
                self.store.consume(101,99,2,request.request_id,users)
            self.assertEqual(self.rows(),before)

    def test_initialize_idempotent_and_request_contains_only_metadata(self):
        request = self.store.activate(101,99,1)
        self.store.initialize()
        self.assertEqual(len(self.rows()),1)
        self.assertNotIn('Человек',repr(self.rows()))
        self.assertEqual(self.rows()[0][6],request.request_id)

    def test_back_cancels_pending_selection_but_stale_back_cannot_cancel_newer(self):
        first=self.store.activate(101,99,1)
        self.store.cancel(101,99,2)
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101,99,3,first.request_id,self.users())
        second=self.store.activate(101,99,4)
        self.store.cancel(101,99,2)
        self.assertEqual(len(self.store.consume(101,99,5,second.request_id,self.users())['contact_ids']),1)

    def test_new_picker_supersedes_old_and_out_of_order_start_is_rejected(self):
        first=self.store.activate(101,99,1)
        self.store.activate(101,99,3)
        with self.assertRaises(ContactSelectionError):
            self.store.consume(101,99,4,first.request_id,self.users())
        with self.assertRaises(ContactSelectionError):
            self.store.activate(101,99,2)


class OwnerContactUiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1700000000.
        self.message = SimpleNamespace(message_id=3,date=datetime.fromtimestamp(self.now,timezone.utc),
            text='/start contacts',users_shared=None)
        self.update = SimpleNamespace(message=self.message,effective_message=self.message,
            effective_user=SimpleNamespace(id=101,is_bot=False),
            effective_chat=SimpleNamespace(id=101,type='private'))
        self.patch = patch('owner_contacts.storage.get_setting',return_value='101')
        self.patch.start();self.addCleanup(self.patch.stop)

    def test_forwarded_business_edited_nonowner_group_and_stale_are_denied(self):
        self.assertEqual(ordinary_owner_identity(self.update,99,now=self.now),(101,99,3))
        for field in ('forward_origin','forward_date','forward_from','sender_business_bot',
                      'business_connection_id','via_bot','sender_chat'):
            setattr(self.message,field,object())
            self.assertIsNone(ordinary_owner_identity(self.update,99,now=self.now))
            delattr(self.message,field)
        self.update.effective_user.id=999
        self.assertIsNone(ordinary_owner_identity(self.update,99,now=self.now))
        self.update.effective_user.id=101;self.update.effective_chat.type='group'
        self.assertIsNone(ordinary_owner_identity(self.update,99,now=self.now))
        self.update.effective_chat.type='private';self.update.message=None
        self.assertIsNone(ordinary_owner_identity(self.update,99,now=self.now))
        self.update.message=self.message
        self.assertIsNone(ordinary_owner_identity(self.update,99,now=self.now+601))

    def test_keyboard_only_people_single_target_and_persistent_back(self):
        with patch.dict('sys.modules',{'ui':SimpleNamespace(BUTTON_BACK='Назад',BUTTON_HOME='Главное меню')}):
            for target,maximum in ((None,10),('a'*32,1)):
                keyboard=picker_keyboard(PickerRequest('nonce',5,target,self.now+600))
                request=keyboard.keyboard[0][0].request_users
                self.assertFalse(request.user_is_bot)
                self.assertTrue(request.request_name)
                self.assertTrue(request.request_username)
                self.assertEqual(request.max_quantity,maximum)
                self.assertTrue(keyboard.is_persistent)
                self.assertEqual(keyboard.keyboard[1][0].text,'Назад')

    async def test_shared_event_replay_unauthorized_has_no_writes_or_sends(self):
        requests=SimpleNamespace(consume=lambda *a: self.fail('unauthorized write'),owner_setting=lambda:'101')
        context=SimpleNamespace(bot=SimpleNamespace(id=99,send_message=AsyncMock()),
            application=SimpleNamespace(bot_data={'owner_contact_requests':requests}))
        self.message.users_shared=SimpleNamespace(request_id=5,users=[SimpleNamespace(user_id=202)])
        self.update.effective_user.id=999
        with patch.dict('sys.modules',{'ui':SimpleNamespace(main_keyboard=lambda:None)}):
            await receive_shared_users(self.update,context)
        context.bot.send_message.assert_not_awaited()

    async def test_contact_deep_link_routes_exact_target_without_model(self):
        context=SimpleNamespace(bot=SimpleNamespace(id=99,username='ExampleBot'))
        with patch('owner_contacts.open_contact_picker',new_callable=AsyncMock) as opened:
            self.assertTrue(await start_contact_picker(self.update,context))
            opened.assert_awaited_once_with(self.update,context,token=None)
            opened.reset_mock()
            self.message.text='/start contact_link_'+'A'*24
            self.assertTrue(await start_contact_picker(self.update,context))
            opened.assert_awaited_once_with(self.update,context,token='A'*24)
            self.message.text='/start contacts_extra'
            self.assertFalse(await start_contact_picker(self.update,context))

    async def test_valid_shared_service_sends_only_owner_ack_and_restores_menu(self):
        requests=SimpleNamespace(consume=Mock(return_value={'contact_ids':('a'*32,), 'merged':True}),
            owner_setting=lambda:'101')
        bot=SimpleNamespace(id=99,send_message=AsyncMock())
        context=SimpleNamespace(bot=bot,application=SimpleNamespace(bot_data={
            'owner_contact_requests':requests,'owner_menu_state':'old'}))
        self.message.users_shared=SimpleNamespace(request_id=5,users=[SimpleNamespace(
            user_id=202,first_name='Имя',last_name=None,username=None)])
        with patch.dict('sys.modules',{'ui':SimpleNamespace(main_keyboard=lambda:'keyboard')}), \
                patch('owner_contacts.time.time',return_value=self.now):
            await receive_shared_users(self.update,context)
        requests.consume.assert_called_once_with(101,99,3,5,[{
            'user_id':202,'first_name':'Имя','last_name':None,'username':None}])
        bot.send_message.assert_awaited_once()
        self.assertEqual(bot.send_message.call_args.kwargs['chat_id'],101)
        self.assertEqual(bot.send_message.call_args.kwargs['reply_markup'],'keyboard')
        self.assertIn('Карточки объединены',bot.send_message.call_args.kwargs['text'])
        self.assertNotIn('owner_menu_state',context.application.bot_data)

    async def test_merge_conflict_sends_fixed_owner_notice_without_private_names_or_success(self):
        requests=SimpleNamespace(consume=Mock(return_value={'contact_ids':(), 'merged':False,'conflict':'confirmed_name'}),owner_setting=lambda:'101')
        bot=SimpleNamespace(id=99,send_message=AsyncMock())
        context=SimpleNamespace(bot=bot,application=SimpleNamespace(bot_data={'owner_contact_requests':requests}))
        self.message.users_shared=SimpleNamespace(request_id=5,users=[SimpleNamespace(user_id=202,first_name='PRIVATE_NAME')])
        with patch.dict('sys.modules',{'ui':SimpleNamespace(main_keyboard=lambda:'keyboard')}),patch('owner_contacts.time.time',return_value=self.now):
            await receive_shared_users(self.update,context)
        bot.send_message.assert_awaited_once()
        sent=bot.send_message.call_args.kwargs
        self.assertEqual(sent['chat_id'],101)
        self.assertIn('пока не объединены',sent['text'])
        self.assertNotIn('PRIVATE_NAME',sent['text'])
        self.assertNotIn('Сохранено контактов',sent['text'])


if __name__ == '__main__':
    unittest.main()
