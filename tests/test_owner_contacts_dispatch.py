"""Real PTB/main routing: contact service events never become AI tasks."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
import unittest

from telegram import Chat, Message, SharedUser, Update, User, UsersShared

from contact_directory import ContactDirectory
import test_owner_menu as fixture


class OwnerContactsDispatchTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.OwnerMenuTests.asyncSetUp
    make_application = fixture.OwnerMenuTests.make_application
    event = fixture.OwnerMenuTests.event
    emit = fixture.OwnerMenuTests.emit
    until = fixture.OwnerMenuTests.until
    rows = fixture.OwnerMenuTests.rows
    settle = fixture.OwnerMenuTests.settle

    def shared(self, number, request_id, *, user=101, peer=202):
        message = Message(number,datetime.now(timezone.utc),Chat(user,'private'),
            from_user=User(user,'Owner',is_bot=False),users_shared=UsersShared(request_id,
            [SharedUser(peer,first_name='Пример',username='synthetic_user')]))
        message.set_bot(self.app.bot)
        update=Update(number,message=message)
        update.set_bot(self.app.bot)
        return update

    def count_requests(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT count(*) FROM owner_contact_requests').fetchone()[0]

    async def test_start_picker_native_service_selection_and_menu_restoration(self):
        await self.emit(self.event(10,'/start contacts'))
        self.assertEqual(self.count_requests(),1)
        keyboard=self.app.bot.send_message.call_args.kwargs['reply_markup']
        request=keyboard.keyboard[0][0].request_users
        self.assertEqual(request.max_quantity,10)
        self.assertFalse(request.user_is_bot)
        sent_before=self.app.bot.send_message.await_count
        await self.emit(self.event(10,'/start contacts'))
        self.assertEqual(self.app.bot.send_message.await_count,sent_before)
        self.assertEqual(self.count_requests(),1)
        await self.emit(self.shared(11,request.request_id))
        await self.settle()
        store=ContactDirectory(lambda:sqlite3.connect(self.database))
        page=store.list_contacts(101)
        self.assertEqual(page['total'],1)
        self.assertEqual(page['items'][0]['telegram_user_id'],202)
        self.assertTrue(self.app.bot.send_message.call_args.kwargs['reply_markup'].is_persistent)
        sent_before=self.app.bot.send_message.await_count
        await self.emit(self.shared(11,request.request_id))
        self.assertEqual(self.app.bot.send_message.await_count,sent_before)
        self.assertFalse(self.rows())
        self.endpoint.assert_not_awaited()
        self.assertFalse(self.errors)
        self.assertTrue(all(call.kwargs['chat_id']==101 for call in self.app.bot.send_message.call_args_list))

    async def test_button_cancels_pending_ai_input_and_back_cancels_picker(self):
        await self.emit(self.event(10,fixture.menu_globals['AI']))
        await self.emit(self.event(11,'👥 Контакты'))
        request=self.app.bot.send_message.call_args.kwargs['reply_markup'].keyboard[0][0].request_users
        self.assertEqual(self.count_requests(),1)
        await self.emit(self.event(12,fixture.menu_globals['BACK']))
        await self.emit(self.shared(13,request.request_id))
        self.assertEqual(ContactDirectory(lambda:sqlite3.connect(self.database)).list_contacts(101)['total'],0)
        await self.settle()
        self.assertFalse(self.rows())
        self.endpoint.assert_not_awaited()
        self.assertFalse(self.errors)

    async def test_outsider_cannot_open_or_consume_native_picker(self):
        await self.emit(self.event(10,'/contacts',user=202,chat=202))
        await self.emit(self.event(11,'/start contacts',user=202,chat=202))
        await self.emit(self.event(12,'👥 Контакты',user=202,chat=202))
        await self.emit(self.shared(13,1,user=202,peer=303))
        self.assertEqual(self.count_requests(),0)
        self.endpoint.assert_not_awaited()
        self.app.bot.send_message.assert_not_awaited()
        self.assertFalse(self.errors)
