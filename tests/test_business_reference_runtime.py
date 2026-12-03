"""Real PTB dispatch and temporary SQLite: reference scope, races and owner notices."""
import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from telegram import Chat, Message, Update, User
import test_dialog_business as fixture
from test_business_runtime import analysis, storage
from dialog_memory import OwnerCommand
from dialog_request import ContextBudgetUnavailable


class BusinessReferenceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    new_runtime = fixture.DialogBusinessTests.new_runtime
    deleted_event = fixture.DialogBusinessTests.deleted_event
    emit = fixture.DialogBusinessTests.emit
    settle = fixture.DialogBusinessTests.settle
    replies = fixture.DialogBusinessTests.replies
    notices = fixture.DialogBusinessTests.notices
    cleanup_runtime = fixture.DialogBusinessTests.cleanup_runtime
    wait_until = fixture.DialogBusinessTests.wait_until
    key = fixture.DialogBusinessTests.key
    intake = fixture.DialogBusinessTests.intake
    advance = fixture.DialogBusinessTests.advance
    flush = fixture.DialogBusinessTests.flush
    change = fixture.DialogBusinessTests.change

    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        # The legacy fixture temporarily removes its imported modules from
        # sys.modules. Match the fresh request module, as one production import
        # would, without allowing that fixture artifact to hide notice coverage.
        exception = patch.object(fixture.runtime_module,'ContextBudgetUnavailable',ContextBudgetUnavailable)
        exception.start();self.addCleanup(exception.stop)

    def event(self, message_id=1, text='Новый синтетический вопрос?', *, chat_id=202,
              username='SyntheticPerson', owner=False, edit=False, sender_bot=False,
              business_bot=False, chat_type='private'):
        message=Message(message_id,datetime.fromtimestamp(self.now,timezone.utc),Chat(chat_id,chat_type),
            from_user=User(101 if owner else chat_id,'Synthetic',is_bot=sender_bot,username=username),
            text=text,business_connection_id='connection-a',
            sender_business_bot=User(999,'Synthetic bot',is_bot=True) if business_bot else None,
            edit_date=datetime.fromtimestamp(self.now,timezone.utc) if edit else None)
        return Update(message_id,**{'edited_business_message' if edit else 'business_message':message})

    def general(self, text, *, notify=True):
        current=self.memory.get_options(101)
        self.command_id+=1
        self.assertTrue(self.memory.mutate_options(OwnerCommand(999,101,101,self.command_id),
            expected_revision=current.revision,context_text=text))
        if notify:
            self.runtime.dialog_changed(101)

    def person(self, text, *, chat=202, notify=True):
        current=self.memory.snapshot(self.key(chat))
        self.command_id+=1
        self.assertTrue(self.memory.mutate_dialog(self.key(chat),OwnerCommand(999,101,101,self.command_id),
            expected_control_revision=current.control_revision,
            expected_global_revision=current.global_revision,context_text=text))
        if notify:
            self.runtime.dialog_changed(101,'connection-a',chat)

    async def test_snapshot_references_reach_luna_sol_and_each_grok_style_without_cross_chat_copy(self):
        self.general('GENERAL: просьбы о сроках передавать владельцу.')
        choices=(('luna','normal'),('sol','normal'),('luna','mock'),
                 ('sol','aggressive'),('auto','aggressive_mock'))
        for index,(mode,style) in enumerate(choices):
            chat=202+index
            with self.subTest(mode=mode,style=style):
                self.memory.ensure_dialog(self.key(chat),'Synthetic')
                self.person('PERSON-'+str(chat),chat=chat)
                self.change(chat=chat,mode=mode,style=style)
                await self.emit(self.event(10+index,chat_id=chat));await self.flush()
                request=self.dialog_ai.await_args.args[0]
                self.assertEqual(request.general_context,'GENERAL: просьбы о сроках передавать владельцу.')
                self.assertEqual(request.person_context,'PERSON-'+str(chat))
                self.assertEqual(request.mode,mode)
                self.assertEqual(request.grok_style,style)
                self.assertNotIn('PERSON-'+str(chat-1),request.person_context)
        self.assertEqual(len(self.replies()),5)
        self.analyze.assert_not_called()

    async def test_general_and_person_change_or_clear_during_ai_reject_old_reply_without_runtime_hint(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        for index,(which,new_text) in enumerate((('person','new person'),('person',''),
                                                ('general','new general'),('general',''))):
            with self.subTest(which=which,clear=not new_text):
                self.general('old general')
                self.person('old person')
                entered,release=asyncio.Event(),asyncio.Event()
                async def pending(request):
                    entered.set();await release.wait()
                    return analysis(dialog_summary='Old reference-derived summary',suggested_reply='STALE-REPLY')
                self.dialog_ai.side_effect=pending
                try:
                    await self.emit(self.event(30+index));await self.intake();self.advance()
                    await asyncio.wait_for(entered.wait(),5)
                    # Even absent the in-process invalidation hint, the persistent
                    # control snapshot must invalidate provider results before send.
                    if which=='general':
                        self.general(new_text,notify=False)
                    else:
                        self.person(new_text,notify=False)
                finally:
                    release.set()
                await self.settle()
                self.assertEqual(self.replies(),[])
                self.assertNotEqual(self.memory.snapshot(self.key()).summary,'Old reference-derived summary')

    async def test_ordinary_summary_commit_can_refresh_revision_and_still_deliver(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.general('General reference');self.person('Specific reference')
        before=self.memory.snapshot(self.key())
        with patch.object(self.memory,'commit_summary',wraps=self.memory.commit_summary) as commit:
            await self.emit(self.event());await self.flush()
        after=self.memory.snapshot(self.key())
        self.assertEqual(commit.call_count,1)
        self.assertEqual(after.control_revision,before.control_revision)
        self.assertGreater(after.revision,before.revision)
        self.assertEqual(len(self.replies()),1)

    async def test_budget_failure_sends_only_one_owner_notice_until_context_changes(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.person('Required reference')
        self.dialog_ai.side_effect=ContextBudgetUnavailable()
        for message in (1,2):
            await self.emit(self.event(message));await self.flush()
        self.assertEqual(self.dialog_ai.await_count,2)
        self.assertEqual(self.replies(),[])
        self.assertEqual(len(self.notices()),1)
        notice=self.notices()[0]
        self.assertEqual(notice['chat_id'],101)
        self.assertIs(notice['disable_notification'],True)
        self.assertNotIn('business_connection_id',notice)
        self.assertIn('Ответ без справки не отправлен',notice['text'])
        self.person('A revised required reference')
        await self.emit(self.event(3));await self.flush()
        self.assertEqual(len(self.notices()),2)
        self.assertEqual(self.replies(),[])

    async def test_uncertain_owner_budget_notice_is_not_retried_on_next_message(self):
        self.memory.ensure_dialog(self.key(),'Synthetic');self.person('Required reference')
        self.dialog_ai.side_effect=ContextBudgetUnavailable()
        self.bot.send_message.side_effect=RuntimeError('PRIVATE transport detail')
        for message in (1,2):
            await self.emit(self.event(message));await self.flush()
        self.assertEqual(self.bot.send_message.await_count,1)
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],101)
        self.assertEqual(self.replies(),[])

    async def test_budget_notice_distinguishes_limits_from_unavailable_count_without_private_details(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        cases=(('budget_exceeded','лимит входного контекста 5×'),
               ('content_limit','технический предел'),
               ('count_unavailable','сокращать её из-за этой ошибки не нужно'))
        for number,(reason,expected) in enumerate(cases,100):
            self.person('PRIVATE-REFERENCE-'+str(number))
            self.dialog_ai.side_effect=ContextBudgetUnavailable(reason)
            await self.emit(self.event(number));await self.flush()
            notice=self.notices()[-1]
            self.assertIn(expected,notice['text'])
            self.assertNotIn('PRIVATE-REFERENCE',notice['text'])
            self.assertEqual(notice['chat_id'],101)
            self.assertEqual(self.replies(),[])

    async def test_budget_failure_after_owner_change_never_notifies_new_or_old_owner(self):
        self.memory.ensure_dialog(self.key(),'Synthetic');self.person('Required reference')
        entered,release=asyncio.Event(),asyncio.Event()
        async def pending(request):
            entered.set();await release.wait();raise ContextBudgetUnavailable()
        self.dialog_ai.side_effect=pending
        try:
            await self.emit(self.event());await self.intake();self.advance()
            await asyncio.wait_for(entered.wait(),5)
            storage.set_setting('owner_user_id','404')
        finally:
            release.set()
        await self.settle()
        self.bot.send_message.assert_not_awaited()

    async def test_short_username_reaches_real_archive_reply_and_exact_known_lookup(self):
        update = self.event(801, username='abcd')
        self.assertIsInstance(update.business_message.from_user, User)
        await self.emit(update); await self.flush()
        archived = storage.get_message(202, 801)
        self.assertIsNotNone(archived)
        self.assertEqual(archived['original_text'], update.business_message.text)
        self.assertEqual(archived['username'], 'abcd')
        self.assertEqual([item.key for item in self.memory.find_dialogs_by_username(101, '@ABCD')], [self.key()])
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual([(reply['chat_id'], reply['business_connection_id']) for reply in self.replies()],
                         [(202, 'connection-a')])
        self.assertEqual(self.notices(), [])
        await self.emit(update); await self.settle()
        self.assertEqual(self.dialog_ai.await_count, 1)
        self.assertEqual(len(self.replies()), 1)

    async def test_malformed_sender_username_never_suppresses_archive_or_reply(self):
        malformed = (None, '', 'имя', 'x' * 33, 'bad name', 'https://t.me/name', '\ud800', ['bad'])
        for number, username in enumerate(malformed, 810):
            with self.subTest(kind=type(username).__name__, length=len(username) if isinstance(username, str) else None):
                self.memory.ensure_dialog(self.key(), 'Synthetic', username='PreviousName')
                update = self.event(number, username=username)
                await self.emit(update); await self.flush()
                archived = storage.get_message(202, number)
                self.assertIsNotNone(archived)
                self.assertEqual(archived['original_text'], update.business_message.text)
                self.assertIsNone(archived['username'])
                self.assertIsNone(self.memory.snapshot(self.key()).username)
                self.assertEqual(self.memory.find_dialogs_by_username(101, 'PreviousName'), ())
                self.assertEqual(self.dialog_ai.await_count, number - 809)
                self.assertEqual(len(self.replies()), number - 809)
        self.assertEqual(self.notices(), [])

    async def test_username_updates_only_after_fresh_verified_human_intake(self):
        self.memory.ensure_dialog(self.key(),'Synthetic',username='OldUsername')
        for update in (self.event(1,username='WrongUsername',sender_bot=True),
                       self.event(2,username='WrongUsername',business_bot=True),
                       self.event(3,username='WrongUsername',chat_type='group'),
                       self.event(4,username='WrongUsername',edit=True)):
            await self.emit(update);await self.settle()
        self.assertEqual(self.memory.snapshot(self.key()).username,'oldusername')
        entered,release=asyncio.Event(),asyncio.Event()
        async def connection(_):
            entered.set();await release.wait()
            return SimpleNamespace(id='connection-a',is_enabled=True,user=SimpleNamespace(id=404),
                                   rights=SimpleNamespace(can_reply=True))
        self.bot.get_business_connection.side_effect=connection
        try:
            await self.emit(self.event(5,username='NewUsername'))
            await asyncio.wait_for(entered.wait(),5)
            self.assertEqual(self.memory.snapshot(self.key()).username,'oldusername')
        finally:
            release.set()
        await self.settle()
        self.assertEqual(self.memory.snapshot(self.key()).username,'oldusername')
        self.bot.get_business_connection.side_effect=None
        await self.emit(self.event(6,username='NewUsername'));await self.flush()
        self.assertEqual(self.memory.snapshot(self.key()).username,'newusername')
        await self.emit(self.event(7,username=None));await self.flush()
        self.assertIsNone(self.memory.snapshot(self.key()).username)

    async def test_concurrent_grok_dialogs_keep_independent_styles_leases_and_references(self):
        for chat in (202,303):
            self.memory.ensure_dialog(self.key(chat),'Synthetic')
        self.general('Common reference')
        self.person('PERSON-202',chat=202);self.person('PERSON-303',chat=303)
        self.change(chat=202,style='aggressive')
        first_expiry=self.memory.snapshot(self.key(202)).grok_expires_at
        self.now+=100
        self.change(chat=303,style='mock')
        second_expiry=self.memory.snapshot(self.key(303)).grok_expires_at
        self.assertEqual(second_expiry-first_expiry,100)
        entered,release=asyncio.Event(),asyncio.Event()
        received={}
        async def provider(request):
            received[request.text]=request
            if request.text=='QUESTION-202':
                entered.set();await release.wait()
            return analysis(dialog_summary='Summary '+request.person_context,
                            suggested_reply='REPLY '+request.grok_style)
        self.dialog_ai.side_effect=provider
        try:
            await self.emit(self.event(1,'QUESTION-202',chat_id=202))
            await asyncio.wait_for(entered.wait(),5)
            await self.emit(self.event(2,'QUESTION-303',chat_id=303))
            await self.wait_until(lambda: any(r['chat_id']==303 for r in self.replies()))
            self.change(chat=202,style='normal')
        finally:
            release.set()
        await self.settle()
        self.assertEqual([(r['chat_id'],r['text'].splitlines()[0]) for r in self.replies()],[(303,'REPLY mock')])
        self.assertEqual(received['QUESTION-202'].grok_style,'aggressive')
        self.assertEqual(received['QUESTION-202'].person_context,'PERSON-202')
        self.assertEqual(received['QUESTION-303'].grok_style,'mock')
        self.assertEqual(received['QUESTION-303'].person_context,'PERSON-303')
        other=self.memory.snapshot(self.key(303))
        self.assertEqual((other.style,other.grok_expires_at),('mock',second_expiry))


if __name__=='__main__':
    unittest.main()
