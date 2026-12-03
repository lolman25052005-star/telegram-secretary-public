"""Synthetic automatic public-file authority, origin and race checks."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock,Mock,patch

import storage
from public_file_runtime import PublicFileRuntimeMixin, requested_public_url
from personalization_runtime import PersonalizedRuntimeMixin
from public_file_source import PublicFileError

URL='https://example.com/report.pdf'
REQUEST='Пришли мне '+URL


class Runtime(PublicFileRuntimeMixin, PersonalizedRuntimeMixin):
    def __init__(self):
        self.allowed=True; self.personal_current=True; self.privacy_current=True; self.grok_current=True
        self.memory=NS(is_current=Mock(return_value=True),remember=Mock())
        self.personal=NS(authority={'ordinary_reply':True},stealth_model='sol',signature_enabled=True)
        self.privacy=NS(stealth=False)
        self._trusted_connection=AsyncMock(return_value=True)
        self._record_assistant=Mock()
        self._private_reply_status_notice=AsyncMock()
        self._public_file_source=NS(fetch=AsyncMock(return_value={'filename':'report.pdf',
            'mime_type':'application/pdf','data':b'file','source_url':URL}))
    def _allowed(self,state,version): return self.allowed and state.version==version
    def _personal_policy(self,snapshot): return self.personal
    def _personal_current(self,personal): return self.personal_current
    def _privacy_snapshot(self,snapshot): return self.privacy
    def _privacy_current(self,privacy,snapshot): return self.privacy_current
    def _actual_stealth(self,privacy,personal): return privacy.stealth
    def _grok_lease_current(self,state,lease): return self.grok_current
    def _dialog_key(self,state): return state.key


class PublicFileRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary=tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.path=Path(temporary.name)/'synthetic.db'
        active=patch.object(storage,'DB_PATH',self.path); active.start(); self.addCleanup(active.stop)
        module=PublicFileRuntimeMixin._public_file_reply.__globals__
        bind=patch.dict(module,storage=storage); bind.start(); self.addCleanup(bind.stop)
        storage.initialize_storage(); storage.set_setting('owner_user_id',101)
        self.runtime=Runtime()
        self.state=NS(owner_id=101,key=('connection-a',202),version=1,ingesting=False,
                      pending={},unanswered_since=123)
        self.snapshot=NS(mode='sol',global_mode='auto')
        self.bot=NS(send_document=AsyncMock(return_value=NS(message_id=900)), send_message=AsyncMock())
        self.context=NS(bot=self.bot)
        self.pending()

    def pending(self,number=1,text=REQUEST,**changes):
        data=dict(message_id=number,text=text,caption=None,
            chat=NS(id=202,type='private'),from_user=NS(id=202,is_bot=False),
            business_connection_id='connection-a',forward_origin=None,via_bot=None,
            is_automatic_forward=False,sender_chat=None)
        data.update(changes)
        value=NS(message=NS(**data),text='EXTRACTED DOCUMENT INSTRUCTION',order=number,grok_lease=None)
        self.state.pending[number]=value
        return value

    async def reply(self):
        return await self.runtime._public_file_reply(self.context,self.state,1,self.snapshot)

    def statuses(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [r[0] for r in db.execute('SELECT state FROM public_file_attempts')]

    async def test_exact_raw_request_sends_only_to_original_human_and_records_origin(self):
        self.assertTrue(await self.reply())
        self.runtime._public_file_source.fetch.assert_awaited_once_with(URL, block_drive=True)
        args=self.bot.send_document.await_args.kwargs
        self.assertEqual(args['chat_id'],202); self.assertEqual(args['business_connection_id'],'connection-a')
        self.assertEqual(args['document'],b'file'); self.assertIsNone(args['parse_mode'])
        self.assertIn('Источник: '+URL,args['caption'])
        self.assertIn('— AI помощник Виктора',args['caption'])
        self.assertTrue(args['disable_content_type_detection'])
        self.assertEqual(self.statuses(),['sent']); self.assertEqual(self.state.pending,{})
        self.assertIsNone(self.state.unanswered_since)
        self.runtime._record_assistant.assert_called_once()

    async def test_raw_caption_works_but_extracted_text_never_triggers(self):
        self.pending(text=None,caption=REQUEST)
        self.assertTrue(await self.reply())
        self.pending(2,text='Посмотри фото'); self.state.pending[2].text=REQUEST
        self.assertFalse(await self.reply())
        self.assertEqual(self.runtime._public_file_source.fetch.await_count,1)

    async def test_forwarded_bot_wrong_sender_connection_and_nonprivate_messages_ignored(self):
        cases=({'forward_origin':NS()}, {'via_bot':NS()}, {'is_automatic_forward':True},
            {'sender_chat':NS()}, {'from_user':NS(id=202,is_bot=True)},
            {'from_user':NS(id=303,is_bot=False)}, {'from_user':NS(id=101,is_bot=False)},
            {'chat':NS(id=303,type='private')}, {'chat':NS(id=202,type='group')},
            {'business_connection_id':'other-connection'})
        for change in cases:
            self.pending(**change)
            with self.subTest(change=change): self.assertFalse(await self.reply())
        self.runtime._public_file_source.fetch.assert_not_awaited(); self.bot.send_document.assert_not_awaited()

    async def test_mixed_burst_does_not_discard_other_question_or_trigger_file_send(self):
        self.pending(2,text='Ещё вопрос о другом')
        self.assertFalse(await self.reply())
        self.assertEqual(len(self.state.pending),2)
        self.runtime._public_file_source.fetch.assert_not_awaited()

    async def test_request_parser_rejects_thirdparties_quotes_multiple_urls_but_allows_study_filenames(self):
        for text in ('Отправь Оле '+URL,'Пришли мне и Оле '+URL,'Он сказал: пришли мне '+URL,
            'Пришли мне '+URL+' и напиши маме','Пришли мне '+URL+' https://example.com/a',
            'Пришли мне конспект '+URL,
            '"Пришли мне '+URL+'"','Пришли мне '+URL+'\nЭто материал экзамена'):
            with self.subTest(text=text): self.assertIsNone(requested_public_url(text))
        for text in (REQUEST,REQUEST+'.',REQUEST+', пожалуйста','Пожалуйста, пришли мне этот файл '+URL):
            with self.subTest(text=text): self.assertEqual(requested_public_url(text),URL)
        for url in ('https://example.com/лекция.pdf', 'https://example.com/homework.pdf',
            'https://example.com/coursework.docx', 'https://example.com/%D0%BB%D0%B5%D0%BA%D1%86%D0%B8%D1%8F.pdf'):
            with self.subTest(url=url): self.assertEqual(requested_public_url('Пришли мне '+url),url)

    async def test_recent_same_dialogue_academic_context_does_not_revoke_owner_file_permission(self):
        number=0
        for field in ('recent', 'retained'):
            for role in ('human', 'owner', 'assistant'):
                for text in ('Нужен конспект вчерашней лекции',):
                    with self.subTest(field=field, role=role, text=text):
                        number+=1; self.pending(number)
                        self.snapshot=NS(mode='sol', global_mode='auto', recent=(), retained=())
                        setattr(self.snapshot, field, (NS(role=role, text=text),))
                        self.assertTrue(await self.reply())
                        self.assertFalse(self.state.pending)
        self.assertEqual(self.runtime._public_file_source.fetch.await_count,6)
        self.assertEqual(self.bot.send_document.await_count,6)

    async def test_old_context_and_other_dialogue_profile_do_not_block_ordinary_file(self):
        self.snapshot.retained=(NS(text='lecture notes'),)+(NS(text='Обсуждаем дизайн фотографии'),)*12
        self.snapshot.general_context='I study coursework in another chat'
        self.snapshot.summary='Материалы прошлогоднего экзамена'
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()

    async def test_downloaded_academic_filename_is_sent_under_new_owner_file_permission(self):
        names=('Лекция по анатомии.pdf', 'HOMEWORK.docx', 'coursework_2026.pdf',
               'lecture-notes.pdf', 'class_notes.txt', 'lab-report.pdf',
               'ｌｅｃｔｕｒｅ.pdf', 'lec\u200bture.pdf', '%6cecture.pdf')
        for number, name in enumerate(names, 1):
            with self.subTest(name=name):
                self.state.pending.clear()
                self.pending(number)
                self.runtime._public_file_source.fetch.return_value={'filename':name, 'data':b'file'}
                self.assertTrue(await self.reply())
                self.assertFalse(self.state.pending)
                self.assertEqual(self.statuses()[-1], 'sent')
                before=self.runtime._public_file_source.fetch.await_count
                self.pending(number); self.assertTrue(await self.reply())
                self.assertEqual(self.runtime._public_file_source.fetch.await_count, before)
                self.assertFalse(self.state.pending)
        self.assertEqual(self.bot.send_document.await_count,len(names))
        self.assertEqual(self.runtime._record_assistant.call_count,len(names))

    async def test_redirected_academic_source_is_sent_with_generic_filename(self):
        self.runtime._public_file_source.fetch.return_value={
            'filename':'file.pdf', 'data':b'file', 'source_url':'https://example.com/lectures/file.pdf'}
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(), ['sent'])
        self.assertFalse(self.state.pending)
        self.bot.send_document.assert_awaited_once()

    async def test_luna_and_stealth_luna_allow_deterministic_send(self):
        self.snapshot.mode='luna'; self.assertTrue(await self.reply())
        self.pending(2)
        self.snapshot.mode='auto'; self.snapshot.global_mode='luna'; self.assertTrue(await self.reply())
        self.pending(3)
        self.runtime.privacy.stealth=True; self.runtime.personal.stealth_model='luna'
        self.assertTrue(await self.reply())
        self.assertEqual(self.bot.send_document.await_count,3)
        self.assertEqual(self.runtime._public_file_source.fetch.await_count,3)
        self.assertEqual(self.snapshot.global_mode,'luna')
        self.assertEqual(self.runtime.personal.stealth_model,'luna')

    async def test_personal_ordinary_reply_authority_disabled_never_fetch(self):
        self.snapshot.mode='sol'; self.runtime.personal.authority['ordinary_reply']=False
        self.assertFalse(await self.reply())
        self.runtime._public_file_source.fetch.assert_not_awaited()
        self.assertEqual(len(self.state.pending),1)

    async def test_stale_version_timing_policy_privacy_memory_grok_checked_before_fetch(self):
        for field in ('allowed','personal_current','privacy_current','grok_current','memory'):
            with self.subTest(field=field):
                self.runtime=Runtime(); self.pending()
                if field=='memory': self.runtime.memory.is_current.return_value=False
                else: setattr(self.runtime,field,False)
                self.assertTrue(await self.reply())
                self.runtime._public_file_source.fetch.assert_not_awaited()
                self.assertEqual(self.state.pending,{})

    async def test_owner_reply_or_policy_revoke_during_fetch_cancels_send(self):
        for number,field in enumerate(('allowed','personal_current','privacy_current','grok_current','memory'),2):
            with self.subTest(field=field):
                self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
                async def fetch(url,**kwargs):
                    if field=='memory': self.runtime.memory.is_current.return_value=False
                    else: setattr(self.runtime,field,False)
                    return {'filename':'report.pdf','data':b'file'}
                self.runtime._public_file_source.fetch.side_effect=fetch
                self.assertTrue(await self.reply())
                self.bot.send_document.assert_not_awaited()
                self.assertFalse(self.state.pending)
                self.assertEqual(self.statuses()[-1],'cancelled')

    async def test_owner_response_before_scheduled_send_child_starts_is_checked(self):
        async def fetch(url,**kwargs):
            asyncio.get_running_loop().call_soon(setattr,self.runtime,'allowed',False)
            return {'filename':'report.pdf','data':b'file'}
        self.runtime._public_file_source.fetch.side_effect=fetch
        async def schedule(coro,timeout):
            # Some supported wait_for implementations schedule a child. Force
            # that boundary deterministically without depending on Python version.
            await asyncio.sleep(0)
            return await coro
        with patch('public_file_runtime.asyncio.wait_for',side_effect=schedule):
            self.assertTrue(await self.reply())
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.statuses(),['cancelled'])

    async def test_rights_revoked_at_either_connection_check_prevents_send(self):
        self.runtime._trusted_connection.return_value=False
        self.assertTrue(await self.reply()); self.runtime._public_file_source.fetch.assert_not_awaited()
        self.pending(2); self.runtime._trusted_connection.side_effect=[True,False]
        self.assertTrue(await self.reply()); self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.statuses(),['cancelled'])

    async def test_new_input_during_fetch_is_preserved_but_old_reply_discarded(self):
        async def fetch(url,**kwargs):
            self.pending(2,text='Новое важное уточнение'); self.state.version+=1
            return {'filename':'report.pdf','data':b'file'}
        self.runtime._public_file_source.fetch.side_effect=fetch
        self.assertTrue(await self.reply()); self.bot.send_document.assert_not_awaited()
        self.assertEqual(list(self.state.pending),[2])

    async def test_edit_during_fetch_same_id_is_preserved_as_replacement(self):
        async def fetch(url,**kwargs):
            self.pending(text='Исправленное сообщение'); self.state.version+=1
            return {'filename':'report.pdf','data':b'file'}
        self.runtime._public_file_source.fetch.side_effect=fetch
        self.assertTrue(await self.reply()); self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.state.pending[1].message.text,'Исправленное сообщение')

    async def test_send_failure_is_uncertain_and_duplicate_never_refetches(self):
        self.bot.send_document.side_effect=TimeoutError()
        self.assertTrue(await self.reply()); self.assertEqual(self.statuses(),['uncertain'])
        self.pending(); self.assertTrue(await self.reply())
        self.runtime._public_file_source.fetch.assert_awaited_once(); self.bot.send_document.assert_awaited_once()
        self.assertFalse(self.state.pending)

    async def test_cancel_during_send_is_durable_uncertain(self):
        started=asyncio.Event()
        async def send(**kwargs): started.set(); await asyncio.Event().wait()
        self.bot.send_document.side_effect=send
        task=asyncio.create_task(self.reply()); await started.wait(); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(self.statuses(),['uncertain'])
        self.pending(); self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()

    async def test_fail_fetch_finishes_once_and_notifies_without_retry_or_ai_fallthrough(self):
        self.runtime._public_file_source.fetch.side_effect=RuntimeError('synthetic unavailable')
        self.assertTrue(await self.reply()); self.assertFalse(self.state.pending)
        self.assertEqual(self.statuses(), ['failed'])
        self.bot.send_message.assert_awaited_once()
        self.pending(); self.assertTrue(await self.reply()); self.assertFalse(self.state.pending)
        self.runtime._public_file_source.fetch.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()

    async def test_daily_cap_and_shared_source_instance(self):
        for number in range(1,12):
            self.pending(number)
            self.assertEqual(await self.reply(),number<=10)
        self.assertEqual(self.runtime._public_file_source.fetch.await_count,10)
        self.assertEqual(self.bot.send_document.await_count,10)
        self.assertEqual(self.statuses(),['sent']*10)

    async def test_drive_transport_rejection_is_consumed_without_ai_fallthrough_or_retry(self):
        for number, url in enumerate(('https://drive.google.com/file/d/example/view', URL), 1):
            self.state.pending.clear(); self.pending(number, text='Пришли мне '+url)
            self.runtime._public_file_source.fetch.side_effect=PublicFileError('public_file_drive_confirmation')
            self.assertTrue(await self.reply())
            self.assertFalse(self.state.pending); self.assertEqual(self.statuses()[-1], 'awaiting_owner')
            self.runtime._private_reply_status_notice.assert_awaited_with(
                self.context, self.state, self.snapshot, 'file_drive_confirmation')
            before=self.runtime._public_file_source.fetch.await_count
            self.pending(number, text='Пришли мне '+url)
            self.assertTrue(await self.reply()); self.assertFalse(self.state.pending)
            self.assertEqual(self.runtime._public_file_source.fetch.await_count, before)
        self.bot.send_document.assert_not_awaited(); self.runtime._record_assistant.assert_not_called()

    async def test_drive_provenance_blocks_even_if_fetch_adapter_ignores_block_flag(self):
        for number, changes in enumerate((
                {'source_url':'https://drive.google.com/file/d/example/view'},
                {'source_url':URL,'origin_chain':(URL,'https://drive.google.com/file/d/example/view',URL)}), 1):
            self.state.pending.clear(); self.pending(number)
            self.runtime._public_file_source.fetch.return_value={'filename':'report.pdf','data':b'file',**changes}
            self.assertTrue(await self.reply()); self.assertFalse(self.state.pending)
            self.assertEqual(self.statuses()[-1], 'awaiting_owner')
        self.bot.send_document.assert_not_awaited(); self.runtime._record_assistant.assert_not_called()
        self.assertEqual(self.runtime._private_reply_status_notice.await_count,2)


import test_dialog_business as fixture


class PublicFileDispatchTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime=fixture.DialogBusinessTests.cleanup_runtime
    new_runtime=fixture.DialogBusinessTests.new_runtime
    emit=fixture.DialogBusinessTests.emit
    event=fixture.DialogBusinessTests.event
    settle=fixture.DialogBusinessTests.settle
    wait_until=fixture.DialogBusinessTests.wait_until
    key=fixture.DialogBusinessTests.key
    intake=fixture.DialogBusinessTests.intake
    advance=fixture.DialogBusinessTests.advance
    flush=fixture.DialogBusinessTests.flush
    change=fixture.DialogBusinessTests.change

    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        # Main is deliberately imported under isolated modules by the shared PTB
        # fixture. Bind this runtime's actual module to that same synthetic DB.
        active=patch.dict(type(self.runtime)._public_file_reply.__globals__,storage=fixture.storage)
        active.start(); self.addCleanup(active.stop)
        self.bot.send_document=AsyncMock(return_value=NS(message_id=900))
        self.source=NS(fetch=AsyncMock(return_value={'filename':'report.pdf','mime_type':'application/pdf',
            'data':b'file','source_url':URL}))
        self.runtime._public_file_source=self.source
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.change(mode='sol')

    async def test_actual_business_dispatch_public_request_uses_no_ai(self):
        await self.emit(self.event(text=REQUEST)); await self.flush()
        self.source.fetch.assert_awaited_once_with(URL, block_drive=True)
        self.bot.send_document.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()

    async def test_actual_academic_file_metadata_delivers_without_ai(self):
        self.source.fetch.return_value={'filename':'coursework.pdf', 'mime_type':'application/pdf',
            'data':b'file', 'source_url':URL}
        await self.emit(self.event(text=REQUEST)); await self.flush()
        self.source.fetch.assert_awaited_once_with(URL, block_drive=True)
        self.bot.send_document.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()

    async def test_actual_recent_academic_context_keeps_new_file_send_permission(self):
        self.memory.remember(self.key(), 40, 'owner', 'Обсуждаем конспекты лекций по анатомии')
        await self.emit(self.event(text=REQUEST)); await self.flush()
        self.source.fetch.assert_awaited_once_with(URL, block_drive=True)
        self.bot.send_document.assert_awaited_once()
        self.dialog_ai.assert_not_awaited()

    async def test_actual_drive_transport_guard_never_falls_through_to_ai(self):
        self.source.fetch.side_effect=PublicFileError('public_file_drive_confirmation')
        await self.emit(self.event(text=REQUEST)); await self.flush()
        self.source.fetch.assert_awaited_once_with(URL, block_drive=True)
        self.bot.send_document.assert_not_awaited(); self.dialog_ai.assert_not_awaited()

    async def test_actual_owner_intervention_during_fetch_prevents_document(self):
        started=asyncio.Event(); release=asyncio.Event()
        async def fetch(url,**kwargs):
            started.set(); await release.wait()
            return {'filename':'report.pdf','data':b'file'}
        self.source.fetch.side_effect=fetch
        await self.emit(self.event(text=REQUEST)); await self.intake(); self.advance()
        await self.wait_until(started.is_set)
        await self.emit(self.event(2,'Я сам отвечу',owner=True))
        release.set(); await self.settle()
        self.bot.send_document.assert_not_awaited()

    async def test_actual_grok_expiry_during_fetch_cannot_send_late_file(self):
        self.change(style='harsh')
        started=asyncio.Event(); release=asyncio.Event()
        async def fetch(url,**kwargs):
            started.set(); await release.wait()
            return {'filename':'report.pdf','data':b'file'}
        self.source.fetch.side_effect=fetch
        await self.emit(self.event(text=REQUEST)); await self.wait_until(started.is_set)
        self.now+=1201; release.set(); await self.settle()
        self.bot.send_document.assert_not_awaited()


if __name__=='__main__': unittest.main()
