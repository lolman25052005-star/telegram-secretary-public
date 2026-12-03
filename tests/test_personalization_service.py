"""Real owner adapters/stores; synthetic Telegram acknowledgments and no network."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from personalization import PersonalizationStore, PersonalizationError, SemanticDecision, DRAFT_TTL_SECONDS
import personalization_service
import test_miniapp_service as fixture
from dialog_memory import DialogKey
from miniapp_auth import MiniAppError


class PersonalizationServiceTests(unittest.IsolatedAsyncioTestCase):
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action
    change_owner = fixture.MiniAppServiceTests.change_owner

    def setUp(self):
        fixture.MiniAppServiceTests.setUp(self)
        self.store = PersonalizationStore(connect=self.connect)
        self.store.configure_global(101, expected_revision=0, enabled=True)
        self.service._personal_store = lambda: self.store
        self.connection = SimpleNamespace(id=self.key.connection_id, is_enabled=True,
            user=SimpleNamespace(id=101), rights=SimpleNamespace(can_reply=True))
        self.application.bot.get_business_connection = AsyncMock(return_value=self.connection)
        self.application.bot.send_message.return_value = SimpleNamespace(
            message_id=800, date=datetime.now(timezone.utc))
        self.lease = self.draft(self.key, 'initial')

    def draft(self, key, event):
        policy = self.store.snapshot(key)
        return self.store.begin_draft(key, event, expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch, expected_global_revision=policy.global_revision,
            body='Синтетический ответ после проверки владельцем.')

    def view(self, lease=None):
        lease = lease or self.lease
        return self.service._draft_data(self.identity, lease.key,
            self.store.get_draft(lease.key, lease.draft_id), 'Синтетический собеседник')

    async def send(self):
        view = self.view()
        return await self.action('draft.send', {'id': view['id']}, view['revision'], confirm=True)

    async def assert_no_replay(self):
        view = self.view()
        expected = 'draft_already_sent' if self.state()=='sent' else 'draft_uncertain'
        with self.assertRaisesRegex(MiniAppError, expected):
            await self.action('draft.send', {'id': view['id']}, view['revision'])
        self.application.bot.send_message.assert_awaited_once()

    async def test_model_choice_round_trips_global_and_person_without_enabling_stealth(self):
        data,revision=await self.service.screen(self.identity,'personalization')
        self.assertEqual(data['stealth_model'],'auto')
        await self.action('personalization.global',{'stealth_model':'luna'},revision)
        data,_=await self.service.screen(self.identity,'personalization')
        self.assertEqual(data['stealth_model'],'luna')
        self.assertFalse(data['global']['global_stealth'])
        selected=self.service.opaque(self.identity,'dialog',self.key)
        data,revision=await self.service.screen(self.identity,'personalization',{'id':selected})
        await self.action('personalization.configure',{'id':selected,'stealth_model':'sol'},revision)
        data,revision=await self.service.screen(self.identity,'personalization',{'id':selected})
        self.assertEqual(data['policy']['stealth_model'],'sol')
        self.assertEqual(data['policy']['stealth_model_override'],'sol')
        await self.action('personalization.configure',{'id':selected,'stealth_model':'inherit'},revision)
        data,_=await self.service.screen(self.identity,'personalization',{'id':selected})
        self.assertEqual(data['policy']['stealth_model'],'luna')
        self.assertIsNone(data['policy']['stealth_model_override'])

    def state(self, lease=None):
        lease = lease or self.lease
        with closing(self.connect()) as db:
            return db.execute('''SELECT state FROM personalization_drafts
                WHERE owner_id=? AND connection_id=? AND chat_id=? AND draft_id=?''',
                (lease.key.owner_id,lease.key.connection_id,lease.key.chat_id,lease.draft_id)).fetchone()[0]

    async def test_confirmed_send_records_ledger_and_exact_owner_reviewed_body(self):
        result = await self.send()
        self.assertEqual(result, {'message':'Ответ отправлен','delivery_state':'sent'})
        self.assertEqual(self.state(), 'sent')
        with closing(self.connect()) as db:
            row = db.execute('SELECT owner_id,connection_id,chat_id,origin,text FROM conversation_ledger').fetchone()
        self.assertEqual(row[:4], (101,self.key.connection_id,202,'assistant_owner_approved'))
        self.assertEqual(row[4], self.application.bot.send_message.await_args.kwargs['text'])
        self.assertNotIn('AI', row[4])
        await self.assert_no_replay()

    async def test_connection_timeout_is_before_send_claim(self):
        async def stalled(*args, **kwargs):
            await asyncio.Future()
        self.application.bot.get_business_connection.side_effect = stalled
        with patch.object(personalization_service, 'DRAFT_CONNECTION_SECONDS', .01):
            with self.assertRaisesRegex(MiniAppError, 'draft_connection_unavailable'):
                await asyncio.wait_for(self.send(), 1)
        self.assertEqual(self.state(), 'ready')
        self.application.bot.send_message.assert_not_awaited()

    async def test_owner_revoked_during_connection_lookup_never_sends(self):
        async def changed(*args, **kwargs):
            self.change_owner()
            return self.connection
        self.application.bot.get_business_connection.side_effect = changed
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.send()
        self.assertEqual(self.state(), 'ready')
        self.application.bot.send_message.assert_not_awaited()

    async def test_send_timeout_is_uncertain_and_never_replayed(self):
        async def stalled(*args, **kwargs):
            await asyncio.Future()
        self.application.bot.send_message.side_effect = stalled
        with patch.object(personalization_service, 'DRAFT_SEND_SECONDS', .01):
            with self.assertRaisesRegex(MiniAppError, 'draft_uncertain'):
                await asyncio.wait_for(self.send(), 1)
        self.assertEqual(self.state(), 'uncertain')
        await self.assert_no_replay()

    async def test_cancellation_after_claim_records_uncertain(self):
        started = asyncio.Event()
        async def stalled(*args, **kwargs):
            started.set()
            await asyncio.Future()
        self.application.bot.send_message.side_effect = stalled
        task = asyncio.create_task(self.send())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.state(), 'uncertain')
        await self.assert_no_replay()

    async def test_failed_finish_after_ack_returns_sent_warning_and_keeps_claim(self):
        with patch.object(self.store, 'finish_delivery', side_effect=OSError('PRIVATE_DATABASE_DETAIL')):
            result = await self.send()
        self.assertEqual(result['delivery_state'], 'sent')
        self.assertEqual(result['warning'], 'sent_bookkeeping_incomplete')
        self.assertNotIn('PRIVATE_DATABASE_DETAIL', repr(result))
        self.assertEqual(self.state(), 'sending')
        await self.assert_no_replay()

    async def test_failed_archive_after_ack_returns_sent_warning(self):
        with patch('archive_profiles.record_assistant_reply', side_effect=OSError('PRIVATE_LEDGER_DETAIL')):
            result = await self.send()
        self.assertEqual(result['delivery_state'], 'sent')
        self.assertEqual(result['warning'], 'sent_bookkeeping_incomplete')
        self.assertNotIn('PRIVATE_LEDGER_DETAIL', repr(result))
        self.assertEqual(self.state(), 'sent')
        await self.assert_no_replay()

    async def test_failed_memory_after_ack_returns_sent_warning(self):
        with patch.object(self.service.dialogs, 'remember', side_effect=OSError('PRIVATE_MEMORY_DETAIL')):
            result = await self.send()
        self.assertEqual(result['delivery_state'], 'sent')
        self.assertEqual(result['warning'], 'sent_bookkeeping_incomplete')
        self.assertEqual(self.state(), 'sent')
        await self.assert_no_replay()

    async def test_failed_web_finish_after_ack_does_not_report_send_failure(self):
        view = self.view()
        payload = {'id':view['id']}
        first = await self.action('draft.send', payload, view['revision'])
        with patch.object(self.service.state, 'finish', side_effect=OSError('PRIVATE_WEB_DETAIL')):
            result = await self.action('draft.send', {**payload,
                'confirmation_token':first['confirmation']['token']}, view['revision'])
        self.assertEqual(result['delivery_state'], 'sent')
        self.assertEqual(result['warning'], 'sent_bookkeeping_incomplete')
        self.assertNotIn('PRIVATE_WEB_DETAIL', repr(result))
        self.assertEqual(self.state(), 'sent')
        await self.assert_no_replay()

    def unverified_draft(self, event='unverified', key=None):
        key = key or self.key
        policy = self.store.snapshot(key)
        return self.store.begin_draft(key,event,expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision,
            body='Синтетический вывод о непроверенном документе.',
            metadata=SemanticDecision(verification_required=True,verification='unavailable',
                                      requires_owner_decision=True))

    async def test_explicit_use_keeps_draft_sendable_and_learns_with_ai_provenance(self):
        before = self.view()
        policy = self.store.snapshot(self.key)
        for tag in ('use','old','too_soft','too_harsh','not_mine','good_meaning_wrong_form','use'):
            result = await self.action('draft.feedback',{'id':before['id'],'tag':tag},before['revision'])
            self.assertIn('сохранена',result['message'])
        after = self.view()
        self.assertEqual((after['id'],after['revision'],after['body'],after['can_send']),
                         (before['id'],before['revision'],before['body'],True))
        self.assertEqual(self.store.snapshot(self.key),policy)
        self.assertEqual(len(self.store.memories(self.key,kind='style')),6)
        self.assertTrue(all(row['source_id'].endswith(':0:ai') for row in self.store.memories(self.key,kind='style')))
        example, = self.store.examples(self.key,style='friendly')
        self.assertEqual(example['source'],'ai')
        self.assertTrue(example['source_id'].endswith(':0:ai'))
        self.assertEqual(example['text'],before['body'])
        await self.send()
        self.application.bot.send_message.assert_awaited_once()
        self.assertEqual(self.application.bot.send_message.await_args.kwargs['text'],before['body'])

    async def test_edited_draft_uses_fresh_lease_and_sends_only_saved_body(self):
        old = self.view()
        preview = await self.action('draft.send',{'id':old['id']},old['revision'])
        await self.action('draft.edit',{'id':old['id'],'text':'Новый сохранённый текст.'},old['revision'])
        with self.assertRaisesRegex(MiniAppError,'draft_context_changed'):
            await self.action('draft.send',{'id':old['id'],
                'confirmation_token':preview['confirmation']['token']},old['revision'])
        self.application.bot.send_message.assert_not_awaited()
        detail,_ = await self.service.screen(self.identity,'drafts',{'id':old['id']})
        fresh = detail['draft']
        self.assertNotEqual(fresh['id'],old['id'])
        self.assertNotEqual(fresh['revision'],old['revision'])
        result = await self.action('draft.send',{'id':fresh['id']},fresh['revision'],confirm=True)
        self.assertEqual(result['delivery_state'],'sent')
        self.application.bot.send_message.assert_awaited_once()
        self.assertEqual(self.application.bot.send_message.await_args.kwargs['text'],'Новый сохранённый текст.')

    async def test_owner_edit_is_learned_only_after_explicit_use_with_provenance(self):
        old = self.view()
        await self.action('draft.edit',{'id':old['id'],'text':'Моя собственная правка.'},old['revision'])
        detail,_ = await self.service.screen(self.identity,'drafts',{'id':old['id']})
        fresh = detail['draft']
        self.assertEqual(fresh['body_origin'],'owner_edit')
        self.assertEqual(self.store.examples(self.key,style='friendly'),())
        await self.action('draft.feedback',{'id':fresh['id'],'tag':'use'},fresh['revision'])
        ratings = self.store.memories(self.key,kind='style')
        self.assertEqual(len(ratings),1)
        self.assertTrue(ratings[0]['source_id'].endswith(':1:owner_edit'))
        self.assertNotIn('Моя собственная правка.',ratings[0]['text'])
        example, = self.store.examples(self.key,style='friendly')
        self.assertEqual(example['source'],'ai')
        self.assertTrue(example['source_id'].endswith(':1:owner_edit'))
        self.assertEqual(example['text'],'Моя собственная правка.')
        after,_ = await self.service.screen(self.identity,'drafts',{'id':fresh['id']})
        self.assertEqual(after['draft']['revision'],fresh['revision'])
        self.assertTrue(after['draft']['can_send'])

    async def test_document_draft_requires_explicit_ack_and_never_marks_source_verified(self):
        self.lease = self.unverified_draft()
        view = self.view()
        self.assertTrue(view['can_send'])
        self.assertTrue(view['requires_verification_ack'])
        self.assertEqual(view['doc_verification'],'unavailable')
        with self.assertRaisesRegex(MiniAppError,'draft_document_unverified'):
            await self.action('draft.send',{'id':view['id']},view['revision'],confirm=True)
        self.assertEqual(self.state(),'ready')
        self.application.bot.send_message.assert_not_awaited()
        payload = {'id':view['id'],'acknowledge_unverified_source':True}
        preview = await self.action('draft.send',payload,view['revision'])
        self.application.bot.send_message.assert_not_awaited()
        result = await self.action('draft.send',{**payload,
            'confirmation_token':preview['confirmation']['token']},view['revision'])
        self.assertEqual(result['delivery_state'],'sent')
        row = self.store.get_draft(self.key,self.lease.draft_id)
        self.assertEqual(row['metadata']['verification'],'unavailable')
        self.assertTrue(row['metadata']['verification_required'])
        self.assertTrue(row['owner_review']['unverified_source_acknowledged'])
        self.assertEqual(row['owner_review']['version'],self.lease.version)
        import hashlib
        self.assertEqual(row['owner_review']['body_sha256'],hashlib.sha256(view['body'].encode()).hexdigest())
        self.assertTrue(self.view()['owner_reviewed_unverified'])
        # A manual dispatch never teaches the automatic path to trust the source.
        self.assertTrue(self.store.evaluate(self.key,row['metadata']).draft_only)
        await self.assert_no_replay()

    async def test_unverified_ack_cannot_be_added_to_existing_confirmation_or_moved_to_another_draft(self):
        ordinary = self.view()
        prepared = await self.action('draft.send',{'id':ordinary['id']},ordinary['revision'])
        with self.assertRaisesRegex(MiniAppError,'draft_confirmation_expired'):
            await self.action('draft.send',{'id':ordinary['id'],'acknowledge_unverified_source':True,
                'confirmation_token':prepared['confirmation']['token']},ordinary['revision'])
        first = self.unverified_draft('document-one')
        second = self.unverified_draft('document-two')
        view,other = self.view(first),self.view(second)
        payload = {'id':view['id'],'acknowledge_unverified_source':True}
        prepared = await self.action('draft.send',payload,view['revision'])
        with self.assertRaisesRegex(MiniAppError,'draft_confirmation_expired'):
            await self.action('draft.send',{'id':other['id'],'acknowledge_unverified_source':True,
                'confirmation_token':prepared['confirmation']['token']},other['revision'])
        self.application.bot.send_message.assert_not_awaited()
        self.assertEqual(self.state(first),'ready')
        self.assertEqual(self.state(second),'ready')

    async def test_editing_unverified_draft_keeps_warning_and_allows_explicit_owner_send(self):
        self.lease = self.unverified_draft()
        view = self.view()
        await self.action('draft.edit',{'id':view['id'],'text':'Пришлите документ, пожалуйста.'},view['revision'])
        detail,_ = await self.service.screen(self.identity,'drafts',{'id':view['id']})
        fresh = detail['draft']
        self.assertTrue(fresh['requires_verification_ack'])
        with self.assertRaisesRegex(MiniAppError,'draft_document_unverified'):
            await self.action('draft.send',{'id':fresh['id']},fresh['revision'])
        await self.action('draft.send',{'id':fresh['id'],'acknowledge_unverified_source':True},fresh['revision'],confirm=True)
        self.application.bot.send_message.assert_awaited_once()
        self.assertEqual(self.application.bot.send_message.await_args.kwargs['text'],'Пришлите документ, пожалуйста.')

    async def test_expired_draft_has_specific_status_and_is_absent_from_pending(self):
        original = self.store.clock()
        self.store.clock = lambda:original+DRAFT_TTL_SECONDS
        view = self.view()
        self.assertEqual(view['state'],'expired')
        self.assertEqual(view['blocked_code'],'draft_expired')
        self.assertFalse(view['can_send'])
        with self.assertRaisesRegex(MiniAppError,'draft_expired'):
            await self.action('draft.send',{'id':view['id']},view['revision'])
        pending,_ = await self.service.screen(self.identity,'drafts')
        self.assertEqual(pending['pending_count'],0)
        self.assertEqual(pending['items'],[])

    async def test_context_change_during_confirmation_never_sends_and_reports_reason(self):
        view = self.view()
        prepared = await self.action('draft.send',{'id':view['id']},view['revision'])
        self.store.invalidate_context(self.key,'new:12345')
        with self.assertRaisesRegex(MiniAppError,'draft_context_changed'):
            await self.action('draft.send',{'id':view['id'],
                'confirmation_token':prepared['confirmation']['token']},view['revision'])
        self.application.bot.send_message.assert_not_awaited()

    async def test_pause_and_rights_rechecked_after_connection_lookup(self):
        async def paused(*args,**kwargs):
            fixture.storage.set_setting('auto_reply_enabled','0')
            return self.connection
        self.application.bot.get_business_connection.side_effect = paused
        with self.assertRaisesRegex(MiniAppError,'draft_paused'):
            await self.send()
        self.application.bot.send_message.assert_not_awaited()
        self.assertEqual(self.state(),'ready')
        fixture.storage.set_setting('auto_reply_enabled','1')
        self.application.bot.get_business_connection.side_effect = None
        self.connection.rights.can_reply = False
        with self.assertRaisesRegex(MiniAppError,'draft_revoked'):
            await self.send()
        self.application.bot.send_message.assert_not_awaited()

    async def test_final_scheduled_send_rechecks_context_pause_privacy_and_connection_epoch(self):
        original_wait = asyncio.wait_for
        for kind,code in (('context','draft_context_changed'),('pause','draft_paused'),
                          ('privacy','draft_revoked'),('rights','draft_revoked')):
            with self.subTest(kind=kind):
                self.lease = self.draft(self.key,'scheduled-'+kind)
                runtime = SimpleNamespace(_catalog_connection_epoch=0)
                self.application.bot_data['business_runtime'] = runtime
                async def scheduled(awaitable,timeout):
                    if timeout == personalization_service.DRAFT_SEND_SECONDS:
                        self.assertEqual(self.state(),'sending')
                        if kind=='context':
                            self.store.invalidate_context(self.key,'incoming:'+kind)
                        elif kind=='pause':
                            fixture.storage.set_setting('auto_reply_enabled','0')
                        elif kind=='rights':
                            runtime._catalog_connection_epoch += 1
                        else:
                            with closing(self.connect()) as db,db:
                                db.execute('''INSERT INTO privacy_policy(owner_id,revision) VALUES(101,1)
                                    ON CONFLICT(owner_id) DO UPDATE SET revision=revision+1''')
                    return await original_wait(awaitable,timeout)
                with patch.object(personalization_service.asyncio,'wait_for',side_effect=scheduled):
                    with self.assertRaisesRegex(MiniAppError,code):
                        await self.send()
                self.application.bot.send_message.assert_not_awaited()
                self.assertEqual(self.state(),'cancelled')
                fixture.storage.set_setting('auto_reply_enabled','1')
                view=self.view()
                with self.assertRaisesRegex(MiniAppError,'draft_context_changed'):
                    await self.action('draft.send',{'id':view['id']},view['revision'])
                self.application.bot.send_message.assert_not_awaited()
    async def test_pending_list_counts_all_current_drafts_and_paginates_without_terminal_rows(self):
        self.store.reject_draft(self.lease)
        # More than five drafts from one chat must not be hidden behind terminal rows.
        leases = [self.draft(self.key,f'pending-{index}') for index in range(53)]
        for index in range(7):
            self.store.reject_draft(self.draft(self.key,f'rejected-{index}'))
        hidden = DialogKey(101,self.key.connection_id,303)
        self.service.dialogs.ensure_dialog(hidden,label='Скрытый синтетический диалог',username='synthetic_hidden')
        self.draft(hidden,'hidden-pending')
        with closing(self.connect()) as db,db:
            db.execute('''INSERT INTO dialog_list_view(owner_id,hidden_through) VALUES(?,?)
                ON CONFLICT(owner_id) DO UPDATE SET hidden_through=excluded.hidden_through''',(101,1000000))
        self.assertEqual(self.service.dialogs.list_dialogs(101),())
        first,_ = await self.service.screen(self.identity,'drafts')
        self.assertEqual(first['pending_count'],54)
        self.assertEqual(len(first['items']),50)
        self.assertTrue(first['has_more'])
        self.assertEqual(first['next_offset'],50)
        second,_ = await self.service.screen(self.identity,'drafts',{'offset':str(first['next_offset'])})
        self.assertEqual(second['pending_count'],54)
        self.assertEqual(len(second['items']),4)
        self.assertFalse(second['has_more'])
        all_items = first['items']+second['items']
        self.assertEqual(len({item['id'] for item in all_items}),54)
        self.assertTrue(all(item['state']=='ready' and item['can_send'] for item in all_items))
        self.assertTrue(all(item['recipient_id'] and item['expires_at']>item['created_at'] for item in all_items))
        self.assertTrue(any(item['recipient_username']=='synthetic_hidden' for item in all_items))
        selected = self.service.opaque(self.identity,'dialog',hidden)
        only,_ = await self.service.screen(self.identity,'drafts',{'recipient':selected})
        self.assertEqual(only['pending_count'],1)
        self.assertEqual(only['items'][0]['recipient_id'],selected)

    async def test_pending_count_omits_expired_excluded_and_unprepared_without_reviving_them(self):
        excluded = DialogKey(101,self.key.connection_id,404)
        self.service.dialogs.ensure_dialog(excluded,label='Excluded')
        excluded_lease = self.draft(excluded,'excluded-pending')
        expired = self.draft(self.key,'expired-pending')
        policy = self.store.snapshot(self.key)
        self.store.begin_draft(self.key,'unprepared',expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision)
        with closing(self.connect()) as db,db:
            db.execute('UPDATE dialog_memory SET excluded=1 WHERE owner_id=? AND chat_id=?',(101,404))
            db.execute('UPDATE personalization_drafts SET created_at=created_at-? WHERE draft_id=?',
                       (DRAFT_TTL_SECONDS,expired.draft_id))
        data,_ = await self.service.screen(self.identity,'drafts')
        self.assertEqual(data['pending_count'],1)
        self.assertEqual(data['items'][0]['id'],self.view()['id'])
        self.assertEqual(self.state(excluded_lease),'ready')
        self.assertFalse(self.view(excluded_lease)['can_send'])
        self.assertEqual(self.view(excluded_lease)['blocked_code'],'draft_revoked')

    async def test_pending_count_matches_global_and_explicit_personal_enabled_policy(self):
        settings = self.store.global_settings(101)
        self.store.configure_global(101,expected_revision=settings.revision,enabled=False)
        policy = self.store.snapshot(self.key)
        self.store.configure(self.key,expected_revision=policy.revision,enabled=True)
        own = self.draft(self.key,'explicit-enabled-with-global-off')
        inherited = DialogKey(101,self.key.connection_id,505)
        self.service.dialogs.ensure_dialog(inherited,label='Inherited')
        with self.assertRaises(PersonalizationError):
            self.draft(inherited,'disabled-inherited')
        data,_ = await self.service.screen(self.identity,'drafts')
        self.assertEqual(data['pending_count'],1)
        self.assertEqual(data['items'][0]['id'],self.view(own)['id'])
        settings = self.store.global_settings(101)
        self.store.configure_global(101,expected_revision=settings.revision,enabled=True)
        inherited_draft = self.draft(inherited,'inherited-enabled')
        policy = self.store.snapshot(self.key)
        self.store.configure(self.key,expected_revision=policy.revision,enabled=False)
        with self.assertRaises(PersonalizationError):
            self.draft(self.key,'explicit-disabled')
        data,_ = await self.service.screen(self.identity,'drafts')
        self.assertEqual(data['pending_count'],1)
        self.assertEqual(data['items'][0]['id'],self.view(inherited_draft)['id'])

    async def test_unverified_ack_token_is_bound_to_recipient_and_current_context(self):
        first = self.unverified_draft('one-person')
        second_key = DialogKey(101,'other-connection',303)
        self.service.dialogs.ensure_dialog(second_key,label='Another synthetic recipient')
        second = self.unverified_draft('other-person',second_key)
        view,other = self.view(first),self.view(second)
        payload = {'id':view['id'],'acknowledge_unverified_source':True}
        prepared = await self.action('draft.send',payload,view['revision'])
        with self.assertRaisesRegex(MiniAppError,'draft_confirmation_expired'):
            await self.action('draft.send',{'id':other['id'],'acknowledge_unverified_source':True,
                'confirmation_token':prepared['confirmation']['token']},other['revision'])
        prepared = await self.action('draft.send',payload,view['revision'])
        self.store.invalidate_context(self.key,'unverified:context-race')
        with self.assertRaisesRegex(MiniAppError,'draft_context_changed'):
            await self.action('draft.send',{**payload,'confirmation_token':prepared['confirmation']['token']},view['revision'])
        self.application.bot.send_message.assert_not_awaited()

    def archive(self):
        return json.dumps({'chats':{'list':[{'id':202,'type':'personal_chat','messages':[
            {'id':11,'type':'message','from_id':'user202','from':'Synthetic',
             'date':'2026-09-01T12:00:00','text':'Синтетическое импортированное сообщение'}]},
            {'id':303,'type':'personal_chat','messages':[]}]}}).encode()

    async def import_selected(self, keys=None):
        keys = keys or (self.key,)
        ids = [self.service.opaque(self.identity, 'dialog', key) for key in keys]
        return await self.service.import_archive(self.identity,self.archive(),ids,self.request_id())

    async def test_import_invalidates_only_actually_inserted_owner_connection_chat(self):
        empty = DialogKey(101,self.key.connection_id,303)
        other_connection = DialogKey(101,'other-connection',202)
        for key in (empty,other_connection):
            self.service.dialogs.ensure_dialog(key,label='Synthetic')
        empty_draft = self.draft(empty,'empty')
        other_draft = self.draft(other_connection,'other')
        result = await self.import_selected((self.key,empty))
        self.assertEqual(result['imported'], 1)
        self.assertEqual(self.state(), 'cancelled')
        self.assertTrue(self.store.is_current(empty_draft))
        self.assertTrue(self.store.is_current(other_draft))

    async def test_duplicate_only_import_keeps_new_draft_current(self):
        await self.import_selected()
        new = self.draft(self.key,'after-import')
        result = await self.import_selected()
        self.assertEqual(result['imported'], 0)
        self.assertEqual(result['duplicates'], 1)
        self.assertTrue(self.store.is_current(new))

    async def test_import_never_cancels_retained_draft_of_previous_owner(self):
        foreign = DialogKey(999,self.key.connection_id,self.key.chat_id)
        fixture.storage.set_setting('owner_user_id','999')
        try:
            self.service.dialogs.ensure_dialog(foreign,label='Previous owner chat')
            self.store.configure_global(999,expected_revision=0,enabled=True)
            foreign_draft = self.draft(foreign,'previous-owner')
        finally:
            fixture.storage.set_setting('owner_user_id','101')
        await self.import_selected()
        self.assertEqual(self.state(),'cancelled')
        self.assertEqual(self.state(foreign_draft),'ready')
        with self.assertRaisesRegex(PersonalizationError,'owner_denied'):
            self.store.get_draft(foreign,foreign_draft.draft_id)

    async def test_invalidation_failure_rolls_back_history_and_draft_together(self):
        real = PersonalizationStore.invalidate_imported_context
        def fail_after_write(store,*args,**kwargs):
            real(store,*args,**kwargs)
            raise PersonalizationError('personalization_unavailable')
        with patch.object(PersonalizationStore,'invalidate_imported_context',fail_after_write):
            with self.assertRaisesRegex(MiniAppError,'unavailable'):
                await self.import_selected()
        self.assertTrue(self.store.is_current(self.lease))
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_chat_text'").fetchone())

    async def test_owner_revoked_in_import_callback_rolls_back_both_writes(self):
        real = PersonalizationStore.invalidate_imported_context
        def revoke_after_write(store,*args,**kwargs):
            real(store,*args,**kwargs)
            self.owner = 999
        with patch.object(PersonalizationStore,'invalidate_imported_context',revoke_after_write):
            with self.assertRaisesRegex(MiniAppError,'unauthorized'):
                await self.import_selected()
        self.assertEqual(self.state(),'ready')
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_chat_text'").fetchone())


if __name__ == '__main__':
    unittest.main()
