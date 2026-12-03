"""Opt-in timer, semantic controls and stale-delivery through actual PTB dispatch."""
import asyncio
from contextlib import closing
from dataclasses import asdict
from datetime import datetime,timezone
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch
import unittest

from personalization import PersonalizationStore,SemanticDecision,PersonalizationError,policy_prompt_data
from dialog_memory import DialogKey
import test_dialog_business as fixture
from test_dialog_business import analysis,storage
from calendar_business import CalendarReply


class PersonalizedRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.DialogBusinessTests.asyncSetUp(self)
        # test_business_runtime imports its captured main/runtime under
        # patch.dict(sys.modules). Full discovery may later load fresh policy
        # classes after that context removes newly imported modules. Bind the
        # captured mixin to those same real classes/functions, without stubbing
        # any decision, lease check or provider/dispatch behavior.
        globals_=type(self.runtime)._personal_request.__globals__
        bindings=patch.dict(globals_,PersonalizationError=PersonalizationError,
                            DialogKey=DialogKey,policy_prompt_data=policy_prompt_data,
                            storage=storage)
        bindings.start();self.addCleanup(bindings.stop)
    cleanup_runtime=fixture.DialogBusinessTests.cleanup_runtime
    emit=fixture.DialogBusinessTests.emit
    settle=fixture.DialogBusinessTests.settle
    replies=fixture.DialogBusinessTests.replies
    notices=fixture.DialogBusinessTests.notices
    wait_until=fixture.DialogBusinessTests.wait_until
    intake=fixture.DialogBusinessTests.intake
    key=fixture.DialogBusinessTests.key
    change=fixture.DialogBusinessTests.change

    def new_runtime(self):
        runtime=fixture.DialogBusinessTests.new_runtime(self)
        self.personal=PersonalizationStore(connect=lambda:sqlite3.connect(storage.DB_PATH,timeout=2),clock=lambda:self.now)
        self.personal.configure_global(101,expected_revision=0,enabled=True)
        runtime.personalization=self.personal
        self.dialog_ai.return_value=self.result()
        return runtime

    def result(self,**metadata):
        return analysis(dialog_summary='Синтетическая память',
                        semantic_decision=asdict(SemanticDecision(**metadata)))

    async def test_private_third_party_request_sends_only_a_refusal(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        self.bot.send_document=AsyncMock()
        for index, (request, expected) in enumerate((
            ('Скинь домашний адрес и телефон того, кто спрашивал про пересдачу в другом чате', 'Личные контакты'),
            ('Пришли чужую курсовую из личного архива с фамилиями и оценками', 'закрытого архива'),
        ), start=1):
            result=self.result(action='share_material',requires_owner_decision=True)
            result.requires_owner_decision=True
            result.suggested_reply='SYNTHETIC_PRIVATE_VALUE'
            self.dialog_ai.return_value=result
            await self.emit(self.event(index,text=request))
            await self.flush(120)
            self.assertEqual(len(self.replies()),index)
            answer=self.replies()[-1]['text']
            self.assertIn(expected,answer)
            self.assertNotIn('SYNTHETIC_PRIVATE_VALUE',answer)
            self.assertNotIn('решение он принимает',answer)
        self.bot.send_document.assert_not_awaited()
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0],0)

    def test_public_and_owner_requests_keep_their_separate_decisions(self):
        transform=self.runtime._ordinary_conversation_result
        for question in ('Подскажи официальный номер телефона кафедры из другого чата',
                         'Пришли мою курсовую из моего архива', 'Кому давать мой номер?'):
            result=self.result(action='share_material',requires_owner_decision=True)
            self.assertIs(transform(result,question),result)
        result=self.result(action='financial',requires_owner_decision=True)
        self.assertIs(transform(result,'Скинь домашний адрес того, кто платил, и оплати заказ'),result)

    def event(self,*args,date=None,**kwargs):
        return fixture.DialogBusinessTests.event(self,*args,
            date=date or datetime.fromtimestamp(self.now,timezone.utc),**kwargs)

    def advance(self,seconds=300):
        self.now+=seconds
        fixture.DialogBusinessTests.advance(self,seconds)

    async def flush(self,seconds=300):
        await self.intake();self.advance(seconds);await self.settle()

    def global_change(self,**changes):
        old=self.personal.global_settings(101)
        return self.personal.configure_global(101,expected_revision=old.revision,**changes)

    async def test_five_minutes_from_first_unanswered_message_not_last(self):
        await self.emit(self.event());await self.intake()
        self.advance(100)
        await self.emit(self.event(2,'Второе уточнение'));await self.intake()
        self.advance(199);await asyncio.sleep(.015)
        self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Первый вопрос?\n\nВторое уточнение')
        self.assertEqual(len(self.replies()),1)

    async def test_global_stealth_two_minutes_and_no_signature_in_each_chat(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        await self.emit(self.event());await self.emit(self.event(2,chat_id=303));await self.intake()
        self.advance(119);await asyncio.sleep(.015)
        self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(self.dialog_ai.await_count,2)
        self.assertEqual(len(self.replies()),2)
        self.assertTrue(all('AI помощник' not in reply['text'] for reply in self.replies()))
        for call in self.dialog_ai.await_args_list:
            self.assertTrue(call.args[0].stealth)
            self.assertEqual(call.args[0].model,'gpt-5.6-luna')
            self.assertEqual(json.loads(call.args[0].personalization)['style'],'auto')

    async def test_signature_checkbox_can_enable_footer_inside_stealth(self):
        self.global_change(global_stealth=True,signature_enabled=True)
        await self.emit(self.event());await self.flush(120)
        self.assertIn('— AI помощник Виктора',self.replies()[0]['text'])
        self.global_change(signature_enabled=False)
        await self.emit(self.event(2));await self.flush(120)
        self.assertNotIn('— AI помощник Виктора',self.replies()[1]['text'])

    async def test_help_notifies_before_acceptance_even_when_importance_is_zero(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        result=self.result(action='help_request');result.importance=0
        result.suggested_reply='Обещаю всё выполнить к 18:00'
        self.dialog_ai.return_value=result
        event=self.event(text='Поможешь разобраться с настройками?')
        await self.emit(event);await self.flush(120)
        self.assertIn('да, помогу',self.replies()[0]['text'])
        self.assertIn('?',self.replies()[0]['text'])
        self.assertNotIn('18:00',self.replies()[0]['text'])
        self.assertEqual(len(self.notices()),1)
        calls=self.bot.send_message.await_args_list
        self.assertLess(next(i for i,c in enumerate(calls) if c.kwargs.get('chat_id')==101),
                        next(i for i,c in enumerate(calls) if c.kwargs.get('chat_id')==202))
        await self.emit(event);await self.flush(120)
        self.assertEqual(len(self.notices()),1)
        self.assertEqual(len(self.replies()),1)

    async def test_invitation_keeps_attendance_unconfirmed_even_with_signature_disabled(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        self.dialog_ai.return_value=self.result(action='accept_request')
        await self.emit(self.event(text='Пойдём гулять вечером?'));await self.flush(120)
        self.assertIn('прогулки', self.replies()[0]['text'])
        self.assertIn('точно сказать не могу', self.replies()[0]['text'])
        self.assertNotIn('да, помогу',self.replies()[0]['text'])

    async def test_help_with_explicit_owner_decision_never_becomes_acceptance(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        result=self.result(action='help_request',requires_owner_decision=True)
        result.importance=0
        result.suggested_reply='Сделаю к завтрашнему утру за указанную сумму'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Поможешь к утру, за 500 рублей?'))
        await self.flush(120)
        self.assertTrue(any('обязательства не приняты' in value['text'] for value in self.notices()))
        self.assertIn('Сумму и срок пока подтвердить не могу',self.replies()[0]['text'])
        self.assertNotIn('да, помогу',self.replies()[0]['text'])
        self.assertNotIn('Сделаю',self.replies()[0]['text'])

    async def test_signature_changed_during_generation_discards_stale_answer(self):
        self.global_change(global_stealth=True,signature_enabled=True)
        async def changed(request):
            self.global_change(signature_enabled=False)
            return self.result()
        self.dialog_ai.side_effect=changed
        await self.emit(self.event());await self.flush(120)
        self.assertEqual(self.replies(),[])

    async def test_real_owner_text_updates_local_traits_but_bot_output_does_not(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        for number in range(1,7):
            await self.emit(self.event(number,'да помогу',owner=True))
        await self.settle()
        self.assertEqual(self.personal.snapshot(self.key()).speech_measurements['samples'],6)
        await self.emit(self.event(7,'НЕ АВТОРСКАЯ РЕЧЬ',owner=True,business_bot=True))
        await self.settle()
        self.assertEqual(self.personal.snapshot(self.key()).speech_measurements['samples'],6)
        self.dialog_ai.assert_not_awaited()

    async def test_stealth_economy_keeps_personalization_even_for_formal_style(self):
        self.global_change(global_stealth=True,stealth_model='luna')
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,style='formal')
        await self.emit(self.event());await self.flush(120)
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.model,'gpt-5.6-luna')
        self.assertFalse(request.stealth)  # Signature is independently enabled.
        self.assertEqual(json.loads(request.personalization)['style'],'formal')
        self.assertTrue(request.personalization)
        self.assertEqual(len(self.replies()),1)

    async def test_quote_entities_are_not_owner_style_and_edit_retires_old_sample(self):
        from telegram import MessageEntity
        self.memory.ensure_dialog(self.key(),'Synthetic')
        for number in range(1,7):
            await self.emit(self.event(number,'да помогу',owner=True))
        await self.settle()
        self.assertEqual(self.personal.snapshot(self.key()).speech_measurements['samples'],6)
        await self.emit(self.event(7,'Чужая цитата',owner=True,
            entities=(MessageEntity('blockquote',0,12),)))
        await self.emit(self.event(1,'Чужая цитата',owner=True,edit=True,
            entities=(MessageEntity('expandable_blockquote',0,12),)))
        await self.settle()
        self.assertEqual(self.personal.snapshot(self.key()).speech_measurements['samples'],5)
        self.dialog_ai.assert_not_awaited()

    async def test_person_stealth_model_override_does_not_change_other_person(self):
        self.global_change(global_stealth=True,stealth_model='luna')
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,stealth_model='sol')
        await self.emit(self.event());await self.emit(self.event(2,chat_id=303));await self.flush(120)
        self.assertEqual(sorted(call.args[0].model for call in self.dialog_ai.await_args_list),
                         ['gpt-5.6-luna','gpt-5.6-sol'])
        self.assertEqual(len(self.replies()),2)

    async def test_no_signature_does_not_enable_stealth_or_shorten_five_minute_wait(self):
        self.global_change(signature_enabled=False)
        await self.emit(self.event());await self.intake()
        self.advance(120);await asyncio.sleep(.015)
        self.dialog_ai.assert_not_awaited()
        self.advance(180);await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertNotIn('AI помощник',self.replies()[0]['text'])
        request=self.dialog_ai.await_args.args[0]
        self.assertTrue(request.stealth)
        self.assertEqual(request.model,'gpt-5.6-luna')
        self.assertEqual(request.privacy_facts,())
        self.assertFalse(self.personal.global_settings(101).global_stealth)

    async def test_stealth_overrides_manual_luna_but_manual_troll_keeps_xai(self):
        self.global_change(global_stealth=True,stealth_model='sol')
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.change(mode='luna')
        await self.emit(self.event());await self.flush(120)
        self.assertEqual(self.dialog_ai.await_args.args[0].model,'gpt-5.6-sol')
        self.personal.configure(self.key(),expected_revision=self.personal.snapshot(self.key()).revision,
            style='troll',manual_activation=True,parameters={'profanity':0,'troll_intensity':1})
        await self.emit(self.event(2,'Подкол'));await self.flush(120)
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.grok_style,'mock')
        self.assertEqual(json.loads(request.personalization)['parameters'].get('troll_intensity',1),1)
        self.assertEqual(len(self.replies()),2)

    async def test_explicit_flirt_clears_legacy_grok_without_auto_resume(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.change(style='aggressive_mock')
        self.personal.configure(self.key(),expected_revision=0,style='flirt',manual_activation=True)
        self.assertEqual(self.memory.snapshot(self.key()).style,'normal')
        await self.emit(self.event());await self.flush()
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.grok_style,'normal')
        self.assertEqual(request.model,'gpt-5.6-sol')

    async def test_legacy_grok_stops_persistently_on_serious_or_stop_signal(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.change(style='aggressive_mock')
        self.dialog_ai.return_value=self.result(stop_requested=True)
        await self.emit(self.event(text='Давай без этого'));await self.flush()
        self.assertEqual(self.memory.snapshot(self.key()).style,'normal')
        self.assertEqual(self.personal.snapshot(self.key()).special_state,'stopped_context')
        self.assertEqual(len(self.replies()),1)
        self.dialog_ai.return_value=self.result()
        await self.emit(self.event(2,'Обычный вопрос'));await self.flush()
        self.assertEqual(self.dialog_ai.await_args.args[0].grok_style,'normal')

    async def test_owner_takeover_cancels_old_burst_new_input_waits_five_minutes(self):
        await self.emit(self.event());await self.intake();self.advance(100)
        await self.emit(self.event(2,'Я ответил сам',owner=True));await self.settle()
        self.advance(1)
        await self.emit(self.event(3,'Новый вопрос'));await self.intake()
        self.advance(299);await asyncio.sleep(.015)
        self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,'Новый вопрос')

    async def test_pre_owner_late_incoming_is_archived_but_never_replayed(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        await self.emit(self.event(10,'Отвечаю сам',owner=True));await self.settle()
        await self.emit(self.event(9,'Запоздалое входящее',date=datetime.fromtimestamp(self.now-1,timezone.utc)))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertIsNotNone(storage.get_message(202,9))

    async def test_first_seen_owner_update_fences_older_incoming_without_profile(self):
        await self.emit(self.event(10,'Первое наблюдённое сообщение — мой ответ',owner=True))
        await self.settle()
        self.assertEqual(self.personal.owner_boundary(self.key()),(self.now,10))
        await self.emit(self.event(9,'Более ранний вопрос той же секунды'))
        await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertIsNotNone(storage.get_message(202,9))

    async def test_global_control_change_during_model_call_discards_old_response(self):
        entered,release=asyncio.Event(),asyncio.Event()
        async def provider(request):
            entered.set();await release.wait();return self.result()
        self.dialog_ai.side_effect=provider
        await self.emit(self.event());await self.intake();self.advance(300)
        await asyncio.wait_for(entered.wait(),5)
        self.global_change(global_stealth=True)
        release.set();await self.settle()
        self.assertEqual(self.replies(),[])

    def approved_history(self):
        from archive_history import HumanChatMapping,import_telegram_desktop
        from archive_profiles import record_from_message,_ledger_schema
        import historical_style
        self.memory.ensure_dialog(self.key(),'Synthetic')
        with closing(self.personal.connect()) as db,db:
            _ledger_schema(db)
        record=record_from_message(101,202,{'id':80,'type':'message','from_id':'user101',
            'date_unixtime':'1700000000','text':'давай уточним детали задачи'})
        payload={'type':'personal_chat','id':202,'messages':[{'id':80,'type':'message',
            'from_id':'user101','date':record.sent_at,'text':record.text}]}
        import_telegram_desktop(json.dumps(payload).encode(),owner_id=101,
            mappings=[HumanChatMapping(101,202,'connection-a',True)],connect=self.personal.connect,owner_guard=lambda:True)
        imported=historical_style.digest(json.dumps([101,record.sent_at,'text',record.text],ensure_ascii=False))
        source=self.personal.register_history_source(self.key(),record=record,export_sha256='a'*64,
            record_fingerprint=historical_style.record_hash(record),imported_fingerprint=imported,
            expected_revision=self.personal.snapshot(self.key()).revision)
        example=self.personal.add_example(self.key(),style='friendly',category='desired',source='history',
            source_id=source['source_id'],text=record.text,expected_revision=self.personal.snapshot(self.key()).revision)
        self.personal.approve_example(self.key(),example,expected_revision=self.personal.snapshot(self.key()).revision)

    async def test_historical_source_revoked_during_provider_call_never_sends_old_result(self):
        self.approved_history()
        entered,release=asyncio.Event(),asyncio.Event()
        async def provider(request):
            examples=json.loads(request.personalization)['desired_examples']
            self.assertEqual(examples[0]['source'],'history')
            entered.set();await release.wait();return self.result()
        self.dialog_ai.side_effect=provider
        await self.emit(self.event());await self.intake();self.advance(300)
        await asyncio.wait_for(entered.wait(),5)
        with closing(self.personal.connect()) as db,db:
            db.execute('DELETE FROM imported_chat_text')
        release.set();await self.settle()
        self.dialog_ai.assert_awaited_once();self.assertEqual(self.replies(),[])

    async def test_historical_source_revoked_during_awaited_notice_never_sends_to_person(self):
        self.approved_history()
        async def notify(*args,**kwargs):
            with closing(self.personal.connect()) as db,db:
                db.execute('DELETE FROM imported_chat_text')
            return 'delivered'
        self.runtime.notify=AsyncMock(side_effect=notify)
        self.dialog_ai.return_value=self.result(action='help_request')
        await self.emit(self.event(text='Поможешь разобраться с задачей?'));await self.flush()
        self.runtime.notify.assert_awaited_once()
        self.dialog_ai.assert_awaited_once();self.assertEqual(self.replies(),[])

    async def test_numeric_archive_source_revoked_during_provider_work_never_sends(self):
        from archive_profiles import record_from_message,_ledger_schema
        import historical_style
        self.memory.ensure_dialog(self.key(),'Synthetic')
        with closing(self.personal.connect()) as db,db:_ledger_schema(db)
        records=tuple(record_from_message(101,202,{'id':i,'type':'message','from_id':'user101',
            'date_unixtime':str(1700000000+i),'text':'синтетический архивный текст?'}) for i in range(80,90))
        self.personal.register_history_traits(self.key(),records=records,
            record_fingerprints=tuple(historical_style.record_hash(r) for r in records),export_sha256='a'*64,
            expected_fence=self.personal.history_numeric_fence(self.key()),
            expected_revision=self.personal.snapshot(self.key()).revision)
        entered,release=asyncio.Event(),asyncio.Event()
        async def provider(request):
            wire=json.loads(request.personalization)
            self.assertEqual(wire['history_speech']['samples'],10)
            self.assertNotIn(records[0].text,request.payload())
            entered.set();await release.wait();return self.result()
        self.dialog_ai.side_effect=provider
        await self.emit(self.event());await self.intake();self.advance(300)
        await asyncio.wait_for(entered.wait(),5)
        self.personal.forget_owner_style(self.key(),[80])
        release.set();await self.settle()
        self.dialog_ai.assert_awaited_once();self.assertEqual(self.replies(),[])

    async def test_disabled_recipient_archives_without_legacy_reply_fallback(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,enabled=False)
        await self.emit(self.event());await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertEqual(self.replies(),[])
        self.assertIsNotNone(storage.get_message(202,1))

    async def test_owner_authority_decision_creates_draft_and_preserves_pending_status(self):
        self.dialog_ai.return_value=self.result(task='proposal',action='accept_request')
        await self.emit(self.event(text='Согласен на условия?'));await self.flush()
        self.assertEqual(len(self.replies()),1)
        self.assertIn('согласовать с Виктором',self.replies()[0]['text'])
        drafts=self.personal.list_drafts(self.key())
        self.assertEqual(len(drafts),1)
        self.assertEqual(drafts[0]['state'],'ready')
        self.assertEqual(drafts[0]['metadata']['action'],'accept_request')
        self.assertEqual(len(self.notices()),1)
        self.assertIn('Черновики',self.notices()[0]['text'])

    async def test_failed_model_notifies_only_owner_once_and_never_replays_or_exposes_error(self):
        class Failed(RuntimeError):
            reason='model_incomplete'
        self.dialog_ai.side_effect=Failed('SENSITIVE_PROVIDER_ERROR_TEXT')
        await self.emit(self.event());await self.flush()
        await self.emit(self.event(2));await self.flush()
        self.assertEqual(self.replies(),[])
        self.assertEqual(self.dialog_ai.await_count,2)
        self.assertEqual(len(self.notices()),1)
        self.assertEqual(self.notices()[0]['chat_id'],101)
        self.assertIn('неполный ответ',self.notices()[0]['text'])
        self.assertNotIn('SENSITIVE',self.notices()[0]['text'])
        self.assertTrue(self.notices()[0]['disable_notification'])

    async def test_academic_task_classification_blocks_leaked_solution_despite_false_owner_flag(self):
        result=self.result(task='information',action='academic_task',requires_owner_decision=False)
        result.suggested_reply='SYNTHETIC_SOLUTION_MUST_NOT_AUTOSEND'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Реши задание'));await self.flush()
        self.assertIn('да, помогу',self.replies()[0]['text'])
        self.assertIn('?',self.replies()[0]['text'])
        self.assertTrue(self.replies()[0]['text'].endswith('— AI помощник Виктора'))
        drafts=self.personal.list_drafts(self.key())
        self.assertEqual(drafts,())
        self.assertEqual(len(self.notices()),1)
        self.assertFalse(self.notices()[0].get('disable_notification',False))
        self.assertNotIn('SYNTHETIC_SOLUTION',' '.join(item['text'] for item in self.notices()))

    async def test_model_claim_of_document_verification_remains_owner_draft(self):
        self.dialog_ai.return_value=self.result(task='complaint',suggested_style='formal',
            verification_required=True,verification='verified')
        await self.emit(self.event());await self.flush()
        self.assertEqual(self.replies(),[])
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)

    async def test_flirt_business_stop_persists_and_next_reply_does_not_resume(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,style='flirt',manual_activation=True)
        self.dialog_ai.return_value=self.result(task='information',business_topic=True,suggested_style='business')
        await self.emit(self.event());await self.flush()
        self.assertEqual(self.personal.snapshot(self.key()).special_state,'stopped_context')
        self.dialog_ai.return_value=self.result()
        await self.emit(self.event(2,'Ещё обычная реплика'));await self.flush()
        data=json.loads(self.dialog_ai.await_args.args[0].personalization)
        self.assertEqual(data['special_state'],'stopped_context')

    async def test_student_can_answer_pdf_topic_clarification_and_receive_one_document(self):
        import os
        from pathlib import Path
        import test_study_library as library
        from study_library import GUIDE_TOPIC_QUESTION
        import study_library_runtime

        path = Path(self.temp.name)
        manifest, index = path / 'study.jsonl', path / 'study.sqlite'
        manifest.write_text(json.dumps(library.record()), encoding='utf-8')
        await library.populate(manifest, index, library.PUBLISHED_FOLDER)
        service = SimpleNamespace(client=library.Drive())
        self.runtime._library_google = lambda _: service
        self.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=7002))
        guide = library.StudyGuide(sufficient=True, title='Гликолиз', sections=[
            library.GuideSection(heading='Расщепление глюкозы', explanation=library.TEXT,
                source=1, quotation=library.TEXT, self_check='Что расщепляется?')])
        self.enterContext(patch.dict(os.environ, STUDY_LIBRARY_INDEX=str(index),
                                     STUDY_LIBRARY_FOLDER=library.PUBLISHED_FOLDER))
        self.enterContext(patch.object(study_library_runtime, 'storage', storage))
        self.enterContext(patch('student_scope.student_access', return_value=(1, ('explicit',))))
        model = self.enterContext(patch.object(study_library_runtime, 'read_with_model', side_effect=[
            guide, library.GuideReview(title_supported=True, sections_supported=[True])]))
        await self.emit(self.event(1, 'Собери PDF к паре')); await self.flush()
        self.assertIn(GUIDE_TOPIC_QUESTION, self.replies()[0]['text'])
        await self.emit(self.event(7001, 'Гликолиз')); await self.flush()
        self.assertEqual(model.await_count, 2)
        self.bot.send_document.assert_awaited_once()
        self.assertTrue(self.bot.send_document.await_args.kwargs['document'].startswith(b'%PDF-'))
        self.dialog_ai.assert_not_awaited()

    async def test_calendar_consumption_clears_timer_anchor_and_obeys_global_stealth(self):
        self.global_change(global_stealth=True,signature_enabled=False)
        calendar=AsyncMock(return_value=CalendarReply('Тестовая доступность',(1,)))
        calendar.wants=lambda text,**kw:text=='Календарный вопрос'
        self.runtime.calendar_reply=calendar
        await self.emit(self.event(text='Календарный вопрос'));await self.flush(120)
        self.assertEqual(len(self.replies()),1)
        self.assertNotIn('AI помощник',self.replies()[0]['text'])
        self.advance(1)
        await self.emit(self.event(2,'Новый вопрос после календаря'));await self.intake()
        self.advance(119);await asyncio.sleep(.015)
        self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.dialog_ai.assert_awaited_once()

    async def check_recent_context_after_takeover(self, stealth):
        self.global_change(global_stealth=stealth, signature_enabled=not stealth)
        self.runtime.archive_speech = True
        timing = self.personal.global_reply_timing(101)
        self.personal.configure_reply_timing(101, expected_revision=timing.revision,
            expected_effective=timing, changes=dict(normal_wait_seconds=0,
                stealth_wait_seconds=0, normal_owner_pause_seconds=3,
                stealth_owner_pause_seconds=3, burst_seconds=0))
        key = self.key()
        self.memory.ensure_dialog(key, 'Synthetic')
        other = self.key(303)
        self.memory.ensure_dialog(other, 'Other')
        self.memory.remember(other, 63, 'owner', 'Private to the other chat')
        previous = []
        for message_id in range(1, 71):
            role = ('owner', 'human', 'assistant')[(message_id - 1) % 3]
            voice = message_id in (4, 5)
            text = f'Message #{message_id}: ' + 'Part of the conversation. ' * 8
            self.assertTrue(self.memory.remember(key, message_id, role, text, voice))
            previous.append(dict(speaker=role, text=text, was_voice=voice))

        correction = 'Поправка, встречаемся в оранжевой аудитории'
        await self.emit(self.event(71, correction, owner=True))
        await self.settle()
        await self.emit(self.event(72, 'Это сообщение пришло во время паузы'))
        await self.settle()
        self.dialog_ai.assert_not_awaited()
        self.advance(4)
        question = 'Напомни, какую аудиторию в итоге выбрали?'
        await self.emit(self.event(73, question))
        await self.settle()

        self.dialog_ai.assert_awaited_once()
        request = self.dialog_ai.await_args.args[0]
        self.assertEqual(request.stealth, stealth)
        payload = json.loads(request.payload())
        self.assertEqual(payload['incoming_message_or_burst'], question)
        self.assertEqual(payload['available_history'], previous[1:] + [
            dict(speaker='owner', text=correction, was_voice=False)])
        self.assertEqual(len(self.replies()), 1)

    async def test_normal_reply_receives_70_turns_across_manual_takeover(self):
        await self.check_recent_context_after_takeover(stealth=False)

    async def test_stealth_reply_receives_70_turns_across_manual_takeover(self):
        await self.check_recent_context_after_takeover(stealth=True)

    async def test_calendar_route_also_stops_manually_enabled_flirt(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,style='flirt',manual_activation=True)
        calendar=AsyncMock(return_value=CalendarReply('Предложение встречи',(1,)))
        calendar.wants=lambda text,**kw:True
        self.runtime.calendar_reply=calendar
        await self.emit(self.event(text='Завтра встреча в 15:00'));await self.flush()
        self.assertEqual(self.personal.snapshot(self.key()).special_state,'stopped_context')
        self.assertEqual(len(self.replies()),1)
        self.dialog_ai.assert_not_awaited()


if __name__=='__main__':unittest.main()
