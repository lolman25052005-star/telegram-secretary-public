"""Actual PTB dispatch and shared Mini App stores; synthetic transport, no network."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
from html import unescape
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import CallbackQuery, Chat, Message, MessageEntity, ReplyKeyboardMarkup, Update, User
from telegram.ext import Application
from telegram.error import BadRequest, Forbidden

import owner_drafts
from owner_drafts import ChatDraftIdentity, OwnerDraftService, register_draft_handlers, notify_new_draft
from owner_message_templates import owner_notice, split_utf16
from personalization import PersonalizationStore, SemanticDecision
from miniapp_auth import MiniAppError
import test_miniapp_service as fixture


class OwnerDraftTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        fixture.MiniAppServiceTests.setUp(self)
        self.number=1000
        self.sent=[]
        self.errors=[]
        self.bot=self.application.bot
        self.bot.id=303
        self.bot.initialize=AsyncMock()
        self.bot.shutdown=AsyncMock()
        self.bot.answer_callback_query=AsyncMock()
        self.bot.get_business_connection=AsyncMock(return_value=SimpleNamespace(
            id=self.key.connection_id,user=SimpleNamespace(id=101),is_enabled=True,
            rights=SimpleNamespace(can_reply=True)))
        self.bot.send_message=AsyncMock(side_effect=self.transport)
        app=Application.builder().bot(self.bot).updater(None).job_queue(None).build()
        await app.initialize()
        self.application=app
        self.service.application=app
        app.bot_data['dialog_store']=self.service.dialogs
        self.facade=SimpleNamespace(BUTTON_BACK='Назад',BUTTON_HOME='Главное меню',BUTTON_CANCEL='Отмена',
            BUTTON_OPEN_MENU='☰ Открыть меню',BUTTON_RESUME='▶️ Включить секретаря',
            BUTTON_MINIAPP='Открыть приложение',BUTTON_CONTACTS='👥 Контакты',
            MAIN_KEYBOARD=ReplyKeyboardMarkup([['📝 Черновики','AI-задача'],['⏸ Приостановить','Свернуть меню']]),
            menu_keyboard=lambda rows:ReplyKeyboardMarkup([*rows,['Назад','Главное меню']],is_persistent=True))
        self.chat=register_draft_handlers(app,connect=self.connect,ui_facade=self.facade)
        self.store=self.chat.store
        self.store.configure_global(101,expected_revision=0,enabled=True)
        self.service._personal_store=lambda:self.store
        self.who=ChatDraftIdentity(101,303)
        self.lease=self.draft('initial')
        async def error(update,context): self.errors.append(type(context.error).__name__)
        app.add_error_handler(error)
        async def cleanup():
            await owner_drafts.stop_draft_tasks(app)
            await app.shutdown()
            self.assertFalse(self.errors)
        self.addAsyncCleanup(cleanup)

    async def transport(self,**kwargs):
        self.number+=1
        message=Message(self.number,datetime.now(timezone.utc),Chat(kwargs['chat_id'],'private'),
            from_user=User(303,'Bot',True),text=kwargs['text'],reply_markup=kwargs.get('reply_markup'))
        message.set_bot(self.bot)
        self.sent.append((message,kwargs))
        return message

    def draft(self,event,body='Привет! Уточню детали и отвечу.',**kwargs):
        policy=self.store.snapshot(self.key)
        return self.store.begin_draft(self.key,event,expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision,
            body=body,**kwargs)

    def text_update(self,text,*,user=101,chat=101,kind='message',number=None):
        self.number+=1
        number=number or self.number
        entities=[MessageEntity('bot_command',0,len(text.split()[0]))] if text.startswith('/') else None
        msg=Message(number,datetime.now(timezone.utc),Chat(chat,'private'),
            from_user=User(user,'Owner',False),text=text,entities=entities)
        msg.set_bot(self.bot)
        return Update(number,**{kind:msg})

    def callback_update(self,action,*,message=None,user=101,number=None):
        self.number+=1
        message=message or self.sent[-1][0]
        callback=CallbackQuery(str(self.number),User(user,'Owner',False),'synthetic',message=message,data=action)
        callback.set_bot(self.bot)
        return Update(number or self.number,callback_query=callback)

    async def emit(self,update,*,settle=True):
        await self.application.process_update(update)
        if settle: await self.settle()

    async def settle(self):
        tasks=tuple(self.application.bot_data.get('owner_draft_tasks',()))
        if tasks: await asyncio.wait_for(asyncio.gather(*tasks),3)

    def button(self,label):
        for message,kwargs in reversed(self.sent):
            markup=kwargs.get('reply_markup')
            for row in getattr(markup,'inline_keyboard',()):
                for button in row:
                    if button.text==label:return button.callback_data,message
        self.fail('Button missing: '+label)

    async def click(self,label,**kwargs):
        data,message=self.button(label)
        await self.emit(self.callback_update(data,message=message,**kwargs))

    def peer_calls(self):
        return [kwargs for _,kwargs in self.sent if kwargs['chat_id']==202]

    def row(self,lease=None):
        lease=lease or self.lease
        return self.store.get_draft(lease.key,lease.draft_id)

    async def preview(self,lease=None):
        await self.chat.preview(self.who,lease or self.lease)

    async def test_actual_chat_full_path_edits_preview_sends_once_and_syncs_app(self):
        await self.emit(self.text_update('📝 Черновики'))
        await self.click('Друг')
        old_data,old_card=self.button('Отправить')
        await self.click('Изменить')
        await self.emit(self.text_update('Привет!! Да, конечно, могу помочь.'))
        self.assertIn('Привет!! Да, конечно, могу помочь.',self.sent[-1][1]['text'])
        self.assertEqual(self.row()['body_origin'],'owner_edit')
        self.assertFalse(self.peer_calls())
        await self.emit(self.callback_update(old_data,message=old_card))
        self.assertFalse(self.peer_calls())
        await self.click('Отправить')
        self.assertEqual(self.peer_calls()[0]['text'],'Привет!! Да, конечно, могу помочь.')
        self.assertEqual(self.peer_calls()[0]['business_connection_id'],self.key.connection_id)
        self.assertEqual(self.row()['state'],'sent')
        data,_=await self.service.screen(self.identity,'drafts')
        self.assertEqual(data['pending_count'],0)
        await self.click('Отправить')
        self.assertEqual(len(self.peer_calls()),1)

    async def test_native_command_and_bounded_pagination(self):
        for n in range(8): self.draft('page'+str(n))
        await self.emit(self.text_update('/drafts'))
        keyboard=self.sent[-1][1]['reply_markup'].inline_keyboard
        self.assertEqual(sum(bool(row[0].callback_data.startswith('od:open:')) for row in keyboard),6)
        await self.click('Следующие →')
        self.assertIn('Предыдущие',self.sent[-1][1]['reply_markup'].inline_keyboard[-1][0].text)

    async def test_back_cancels_edit_and_replayed_input_cannot_edit_twice(self):
        await self.preview(); await self.click('Изменить')
        await self.emit(self.text_update('Назад'))
        await self.emit(self.text_update('Не должно стать ответом'))
        self.assertEqual(self.row()['version'],0)
        await self.click('Изменить')
        update=self.text_update('Новый текст')
        await self.emit(update); await self.emit(update)
        self.assertEqual(self.row()['version'],1)

    async def test_reject_synchronizes_app_and_blocks_old_send(self):
        await self.preview(); data,card=self.button('Отправить')
        await self.click('Отклонить')
        self.assertEqual(self.row()['state'],'rejected')
        result,_=await self.service.screen(self.identity,'drafts')
        self.assertEqual(result['pending_count'],0)
        await self.emit(self.callback_update(data,message=card))
        self.assertFalse(self.peer_calls())

    async def test_outsider_message_callback_wrong_host_message_and_edit_event_cannot_send(self):
        await self.preview(); data,card=self.button('Отправить')
        await self.emit(self.callback_update(data,message=card,user=999))
        await self.emit(self.text_update('/drafts',user=999,chat=999))
        await self.emit(self.text_update('📝 Черновики',kind='edited_message'))
        wrong=Message(card.message_id+100,card.date,Chat(101,'private'),from_user=User(303,'Bot',True),text='copied')
        await self.emit(self.callback_update(data,message=wrong))
        self.assertFalse(self.peer_calls())
        self.assertEqual(self.row()['state'],'ready')

    async def test_old_card_after_app_edit_or_body_tamper_never_sends(self):
        await self.preview()
        self.store.update_draft(self.lease,'Текст из приложения',owner_edited=True)
        await self.click('Отправить'); self.assertFalse(self.peer_calls())
        fresh=self.chat.find(self.who,self.lease.draft_id)
        await self.preview(fresh)
        with closing(self.connect()) as db,db:
            db.execute('UPDATE personalization_drafts SET body=? WHERE draft_id=?',('Подменённый текст',fresh.draft_id))
        await self.click('Отправить'); self.assertFalse(self.peer_calls())

    async def test_duplicate_chat_and_concurrent_app_send_share_one_durable_claim(self):
        await self.preview(); data,card=self.button('Отправить')
        entered,release=asyncio.Event(),asyncio.Event()
        async def slow(**kwargs):
            if kwargs['chat_id']==202:
                entered.set(); await release.wait()
            return await self.transport(**kwargs)
        self.bot.send_message.side_effect=slow
        await self.emit(self.callback_update(data,message=card),settle=False)
        await asyncio.wait_for(entered.wait(),2)
        view=self.service._draft_data(self.identity,self.key,self.row(),'Друг')
        with self.assertRaises(MiniAppError):
            await self.service.personal_action(self.identity,'draft.send',{'id':view['id']},view['revision'],'request')
        await self.emit(self.callback_update(data,message=card),settle=False)
        release.set(); await self.settle()
        self.assertEqual(len(self.peer_calls()),1)

    async def test_unknown_network_result_persists_across_restart_without_retry(self):
        await self.preview(); data,card=self.button('Отправить')
        attempts=[]
        async def broken(**kwargs):
            if kwargs['chat_id']==202:
                attempts.append(kwargs); raise OSError('PRIVATE_TRANSPORT_DETAIL')
            return await self.transport(**kwargs)
        self.bot.send_message.side_effect=broken
        await self.emit(self.callback_update(data,message=card))
        self.assertEqual(self.row()['state'],'uncertain')
        restarted=OwnerDraftService(self.application,connect=self.connect,ui_facade=self.facade)
        with self.assertRaisesRegex(MiniAppError,'draft_uncertain'):
            await restarted.act(self.who,'send',data.split(':')[-1],message_id=card.message_id)
        self.assertEqual(len(attempts),1)
        self.assertNotIn('PRIVATE_TRANSPORT_DETAIL',' '.join(item[1]['text'] for item in self.sent))

    async def test_restart_keeps_current_preview_and_edit_state(self):
        await self.preview(); data,card=self.button('Отправить')
        restarted=OwnerDraftService(self.application,connect=self.connect,ui_facade=self.facade)
        await restarted.act(self.who,'send',data.split(':')[-1],message_id=card.message_id)
        self.assertEqual(self.row()['state'],'sent')

    async def test_revoked_rights_or_owner_during_lookup_never_send(self):
        await self.preview()
        connection=self.bot.get_business_connection.return_value
        connection.rights.can_reply=False
        await self.click('Отправить')
        self.assertEqual(self.row()['state'],'ready')
        self.assertFalse(self.peer_calls())
        connection.rights.can_reply=True
        async def changed(_):
            self.store.invalidate_scope(101,chat_id=202,event_key='manual-reply')
            return connection
        self.bot.get_business_connection.side_effect=changed
        await self.click('Отправить'); self.assertFalse(self.peer_calls())

    async def test_long_card_full_text_escape_and_action_only_on_last_part(self):
        body=('🙂 <b>текст</b> &\n'*220)[:3900]
        lease=self.draft('long',body)
        await self.preview(lease)
        pieces=[]
        for _,kwargs in self.sent:
            match=re.search('<pre>(.*?)</pre>',kwargs['text'],re.S)
            if match:pieces.append(unescape(match[1]))
        self.assertEqual(''.join(pieces),self.row(lease)['body'])
        self.assertTrue(all(len(piece.encode('utf-16-le'))<=4400 for piece in pieces))
        self.assertTrue(all(kwargs.get('reply_markup') is None for _,kwargs in self.sent[:-1]))
        self.assertIn('&lt;b&gt;',''.join(kwargs['text'] for _,kwargs in self.sent))

    async def test_failed_partial_preview_has_no_active_capability(self):
        original=self.transport
        count=0
        async def fail_second(**kwargs):
            nonlocal count
            count+=1
            if count==2: raise OSError('lost owner ack')
            return await original(**kwargs)
        self.bot.send_message.side_effect=fail_second
        with self.assertRaises(OSError): await self.preview(self.draft('long-incomplete',body='Текст '*650))
        with closing(self.connect()) as db:
            token=db.execute('SELECT token FROM owner_draft_cards').fetchone()[0]
        with self.assertRaises(MiniAppError): self.chat.current(self.who,token)

    async def test_notification_once_source_quote_and_stale_guard(self):
        self.service.dialogs.remember(self.key,70,'human','Помоги <b>пожалуйста</b>')
        await notify_new_draft(self.application,self.lease,source_message_ids=(70,),guard=lambda:True)
        before=len(self.sent)
        await notify_new_draft(self.application,self.lease,source_message_ids=(70,),guard=lambda:True)
        self.assertEqual(len(self.sent),before)
        self.assertIn('Помоги &lt;b&gt;пожалуйста&lt;/b&gt;',self.sent[0][1]['text'])
        other=self.draft('silent')
        self.assertFalse(await notify_new_draft(self.application,other,guard=lambda:False))
        self.assertEqual(len(self.sent),before)

    async def test_unverified_requires_explicit_labelled_review_not_generic_send(self):
        lease=self.draft('unverified',metadata=SemanticDecision(verification_required=True,verification='unavailable'))
        await self.preview(lease)
        data,card=self.button('Проверил текст · отправить')
        await self.emit(self.callback_update(data.replace(':ack:',':send:'),message=card))
        self.assertFalse(self.peer_calls())
        await self.emit(self.callback_update(data,message=card))
        self.assertEqual(self.row(lease)['state'],'sent')
        self.assertTrue(self.row(lease)['owner_review']['unverified_source_acknowledged'])

    async def test_pause_during_lookup_cancels_without_send(self):
        await self.preview()
        async def paused(_):
            fixture.storage.set_setting('auto_reply_enabled','0')
            return self.bot.get_business_connection.return_value
        self.bot.get_business_connection.side_effect=paused
        await self.click('Отправить')
        self.assertFalse(self.peer_calls())

    async def test_telegram_review_ack_with_configured_academic_store_sends_once(self):
        from academic_collection import AcademicCollectionStore
        path=self.path.with_name('synthetic-academic.sqlite')
        AcademicCollectionStore(path,owner_id=101,owner_guard=lambda:True,private_guard=lambda _:True)
        lease=self.draft('academic-review',metadata=SemanticDecision(
            verification_required=True,verification='unavailable'))
        await self.preview(lease)
        data,card=self.button('Проверил текст · отправить')
        with patch.dict('os.environ',{'ACADEMIC_COLLECTION_PATH':str(path)}), \
                patch('academic_integration.private_directory',return_value=True):
            await self.emit(self.callback_update(data,message=card))
            self.assertEqual(self.row(lease)['state'],'sent')
            self.assertEqual(len(self.peer_calls()),1)
            self.assertTrue(self.row(lease)['owner_review']['unverified_source_acknowledged'])
            await self.emit(self.callback_update(data,message=card))
        self.assertEqual(len(self.peer_calls()),1)
        self.assertFalse(any('Не удалось подтвердить действие.' in item[1]['text'] for item in self.sent))

    async def test_stale_review_ack_never_reaches_academic_or_send_and_has_one_notice(self):
        lease=self.draft('stale-review',metadata=SemanticDecision(
            verification_required=True,verification='unavailable'))
        await self.preview(lease)
        data,card=self.button('Проверил текст · отправить')
        self.store.update_draft(lease,'Новый синтетический текст',owner_edited=True)
        before=len(self.sent)
        with patch('academic_integration.configured_store') as academic:
            await self.emit(self.callback_update(data,message=card))
            academic.assert_not_called()
        notices=self.sent[before:]
        self.assertEqual(len(notices),1)
        self.assertIn('Статус:</b> Устарел',notices[0][1]['text'])
        self.assertNotIn('⚠️ Ошибка',notices[0][1]['text'])
        self.assertFalse(self.peer_calls())
        self.bot.get_business_connection.assert_not_awaited()

    async def test_academic_owner_predicate_does_not_survive_owner_change_or_shutdown(self):
        self.assertIs(self.chat.guard(self.who),True)
        with self.assertRaises(MiniAppError):self.chat.guard(ChatDraftIdentity(101,999))
        self.application.bot_data['owner_stopping']=True
        with self.assertRaises(MiniAppError):self.chat.guard(self.who)
        self.application.bot_data['owner_stopping']=False
        fixture.storage.set_setting('owner_user_id','404')
        with self.assertRaises(MiniAppError):self.chat.guard(self.who)

    async def test_configured_academic_revocation_still_rejects_current_review(self):
        from academic_collection import AcademicCollectionStore
        path=self.path.with_name('synthetic-academic-revoked.sqlite')
        academic=AcademicCollectionStore(path,owner_id=101,owner_guard=lambda:True,private_guard=lambda _:True)
        await self.preview()
        academic.grant(self.key,source_ids=[],groups=[],courses=[],
            expected_revision=academic.status()['revision'])
        self.assertIsNotNone(academic.pending_memory(self.key))
        with patch.dict('os.environ',{'ACADEMIC_COLLECTION_PATH':str(path)}), \
                patch('academic_integration.private_directory',return_value=True):
            await self.click('Отправить')
        self.assertFalse(self.peer_calls())
        self.bot.get_business_connection.assert_not_awaited()
        self.assertIn('отозван',self.sent[-1][1]['text'])

    async def test_explicit_rejection_is_error_not_uncertain_and_cannot_repeat(self):
        await self.preview()
        attempts=[]
        async def rejected(**kwargs):
            if kwargs['chat_id']==202:
                attempts.append(kwargs); raise Forbidden('PRIVATE_REASON')
            return await self.transport(**kwargs)
        self.bot.send_message.side_effect=rejected
        await self.click('Отправить')
        self.assertEqual(self.row()['state'],'failed')
        self.assertIn('Telegram отклонил',self.sent[-1][1]['text'])
        await self.click('Отправить')
        self.assertEqual(len(attempts),1)

    async def test_back_during_slow_edit_prompt_cannot_capture_later_text(self):
        await self.preview()
        data,card=self.button('Изменить')
        entered,release=asyncio.Event(),asyncio.Event()
        async def slow(**kwargs):
            if 'Отправьте новый полный текст' in kwargs['text']:
                entered.set(); await release.wait()
            return await self.transport(**kwargs)
        self.bot.send_message.side_effect=slow
        await self.emit(self.callback_update(data,message=card),settle=False)
        await asyncio.wait_for(entered.wait(),2)
        await self.emit(self.text_update('Назад'),settle=False)
        release.set(); await self.settle()
        await self.emit(self.text_update('Это другая задача'))
        self.assertEqual(self.row()['version'],0)
        self.assertIsNone(self.chat.cards.input(101,303))

    async def test_deleted_draft_removes_source_preview_and_edit_derivatives(self):
        await notify_new_draft(self.application,self.lease,source_message_ids=(70,))
        await self.click('Изменить')
        with closing(self.connect()) as db,db:
            db.execute('DELETE FROM personalization_drafts WHERE draft_id=?',(self.lease.draft_id,))
            for table in ('owner_draft_cards','owner_draft_inputs','owner_draft_sources'):
                self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],0)

    async def test_preview_expiry_and_shutdown_guard_block(self):
        await self.preview()
        with closing(self.connect()) as db,db:
            db.execute('UPDATE owner_draft_cards SET expires_at=0')
        await self.click('Отправить')
        self.assertFalse(self.peer_calls())
        await self.preview()
        self.application.bot_data['owner_stopping']=True
        await self.click('Отправить')
        self.assertFalse(self.peer_calls())


class OwnerTemplateTests(unittest.TestCase):
    def test_every_owner_template_escapes_untrusted_content(self):
        for kind in ('draft','help','decision','important','summary','error','sent','pause','setting'):
            text=owner_notice(kind,'Нужно действие',recipient='</b><a href="evil">Подмена</a>',
                detail='<script>секрет</script>',deadline='"<b>сегодня</b>"')
            self.assertNotIn('<script>',text)
            self.assertIn('&lt;/b&gt;',text)
            self.assertIn('<blockquote>',text)

    def test_utf16_splitting_is_lossless(self):
        text='🙂\nкириллица'*400
        parts=split_utf16(text)
        self.assertEqual(''.join(parts),text)
        self.assertTrue(all(len(part.encode('utf-16-le'))<=4400 for part in parts))


if __name__=='__main__':unittest.main()
