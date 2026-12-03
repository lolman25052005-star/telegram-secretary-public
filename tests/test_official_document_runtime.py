"""Synthetic official-public file flow, authority races and no network traffic."""
import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

import storage
from abuse_limits import AbuseRejected
from official_document_runtime import OfficialDocumentRuntimeMixin
from official_documents import OfficialDocumentResult

QUESTION = 'Пришли положение о промежуточной аттестации и объясни порядок проведения экзаменов?'
URL = 'https://www.sechenov.ru/upload/iblock/abc/synthetic.pdf'
NOW = 1791374400.0


def document(**changes):
    return replace(OfficialDocumentResult('found', title='Положение о промежуточной аттестации',
        source_url=URL, filename='synthetic.pdf', mime_type='application/pdf', data=b'%PDF-synthetic',
        checked_at=NOW, excerpt='[Страница 2]\n5.2. Синтетический текст нормы.', read_status='ok'), **changes)


class Runtime(OfficialDocumentRuntimeMixin):
    def _academic_current(self, guard):
        from business_runtime import BusinessRuntime
        return BusinessRuntime._academic_current(guard)

    def __init__(self):
        self.allowed = self.personal_current = self.privacy_current = self.grok_current = True
        self.memory = NS(is_current=Mock(return_value=True), remember=Mock())
        self.personal = NS(authority={'ordinary_reply': True}, stealth_model='auto', enabled=True)
        self.privacy = NS(stealth=False)
        self._trusted_connection = AsyncMock(return_value=True)
        self._record_assistant = Mock()
        self._personal_draft = Mock()
        self._force_owner_draft = AsyncMock(return_value=NS())
        self._private_reply_status_notice = AsyncMock()
        self._show_personal_draft = AsyncMock()
        self._official_documents = NS(resolve=AsyncMock(return_value=document()))
        self._await_analysis = AsyncMock()
        self._store_public_document_analysis = Mock(side_effect=lambda state,snapshot,*args: snapshot)
        self._notify_public_document_analysis = AsyncMock()
        self.ai_slots = asyncio.Semaphore(1)

    def _allowed(self, state, version):
        return self.allowed and state.version == version and storage.get_setting('owner_user_id') == str(state.owner_id)

    def _personal_policy(self, snapshot): return self.personal
    def _privacy_snapshot(self, snapshot): return self.privacy
    def _personal_current(self, value): return self.personal_current
    def _privacy_current(self, value, snapshot): return self.privacy_current
    def _actual_stealth(self, privacy, personal): return privacy.stealth
    def _grok_lease_current(self, state, lease): return self.grok_current
    def _signature_hidden(self, privacy, personal): return True
    def _dialog_key(self, state): return state.key
    def _abuse_reason(self, error): return 'abuse_limit'


class OfficialDocumentRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_count_clause_uses_dated_group_notice_without_deriving_a_count(self):
        self.runtime._official_documents.resolve.return_value = OfficialDocumentResult('unavailable')
        source = NS(access=True, current=lambda: True, status='evidence', publication_dates=('2026-11-05',),
            rendered='[Старостат · 2026-11-05T10:00:00+00:00 · сообщение 42]\n'
                     'Старостат 05.11: кафедра биохимии сообщила, что первая пересдача по биохимии будет 20.11, затем комиссионная.')
        self.runtime.academic_retrieval = Mock(return_value=source)
        for mid, question in enumerate(('Сколько пересдач у нас будет?', 'Сколько попыток на пересдачу по биохимии?'), 10):
            self.state.pending.clear()
            self.pending(mid, text=question)
            self.assertTrue(await self.reply())
            reply = self.bot.send_message.await_args.kwargs['text']
            self.assertIn('число попыток пока подтвердить не могу', reply)
            self.assertIn('2026-11-05', reply)
            self.assertIn('20.11', reply)
            self.assertEqual(self.runtime.academic_retrieval.call_args.args[1],
                             'Когда пересдача по биохимии?' if mid == 11 else 'Когда пересдача?')
        self.runtime._await_analysis.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()
        self.bot.send_message.reset_mock()
        self.pending(12, text='Сколько пересдач у нас будет?')
        source.current = lambda: False
        self.assertTrue(await self.reply())
        self.bot.send_message.assert_not_awaited()

    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'synthetic.db'
        active = patch.object(storage, 'DB_PATH', self.path); active.start(); self.addCleanup(active.stop)
        binding = patch.dict(OfficialDocumentRuntimeMixin._official_document_reply.__globals__, storage=storage)
        binding.start(); self.addCleanup(binding.stop)
        for target in ('socket.create_connection','socket.socket.connect','socket.getaddrinfo'):
            blocker = patch(target, side_effect=AssertionError('Offline test'))
            blocker.start(); self.addCleanup(blocker.stop)
        clock = patch('official_document_runtime.time.time', return_value=NOW)
        self.clock = clock.start(); self.addCleanup(clock.stop)
        storage.initialize_storage(); storage.set_setting('owner_user_id',101)
        self.runtime = Runtime()
        self.state = NS(owner_id=101,key=('connection-a',202),version=1,ingesting=False,pending={},unanswered_since=123)
        self.snapshot = NS(mode='auto',global_mode='auto',style='normal')
        self.bot = NS(send_document=AsyncMock(side_effect=lambda **kw: NS(message_id=900, caption=kw.get('caption'))),
                      send_message=AsyncMock(return_value=NS(message_id=901)))
        self.context = NS(bot=self.bot)
        self.pending()
        self.runtime._await_analysis.return_value = self.prepared()

    def pending(self, number=1, text=QUESTION, **changes):
        fields = dict(message_id=number,text=text,caption=None,chat=NS(id=202,type='private'),
            from_user=NS(id=202,is_bot=False),business_connection_id='connection-a',forward_origin=None,
            via_bot=None,is_automatic_forward=False,sender_chat=None)
        fields.update(changes)
        value = NS(message=NS(**fields),text='UNTRUSTED EXTRACTED OTHER INSTRUCTION',order=number,grok_lease=None)
        self.state.pending[number] = value
        return value

    def prepared(self, *, text='В предоставленном фрагменте сказано: синтетическое пояснение.',
                 draft=False, verification=False, decision=True):
        from business_runtime import PreparedDialogAnalysis
        return PreparedDialogAnalysis(NS(suggested_reply=text,requires_owner_decision=False),
            self.snapshot,self.runtime.privacy,self.runtime.personal,
            NS(draft_only=draft,verification_required=verification,
               metadata=NS(stop_requested=False,serious_topic=False)) if decision else None)

    async def reply(self):
        if not hasattr(self.runtime,'_dialog_snapshot'):
            self.runtime._dialog_snapshot=Mock(side_effect=lambda state:self.snapshot)
            self.runtime._same_delivery_controls=Mock(return_value=True)
        return await self.runtime._official_document_reply(self.context,self.state,1,self.snapshot)

    def statuses(self):
        with closing(sqlite3.connect(self.path)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='public_file_attempts'").fetchone():
                return []
            return [row[0] for row in db.execute('SELECT state FROM public_file_attempts')]

    def no_send(self):
        self.bot.send_document.assert_not_awaited(); self.bot.send_message.assert_not_awaited()

    async def test_official_document_and_bounded_evidence_use_same_dialogue_scope(self):
        self.assertTrue(await self.reply())
        call = self.runtime._official_documents.resolve.await_args
        self.assertEqual(call.args,(QUESTION,))
        scope = call.kwargs['scope']
        self.assertEqual((scope.owner_id,scope.connection_id,scope.chat_id),(101,'connection-a',202))
        ai = self.runtime._await_analysis.await_args
        self.assertEqual(ai.args,(QUESTION,self.state,1,self.snapshot))
        evidence = json.loads(ai.kwargs['official_document'])
        self.assertEqual(evidence['source_url'], URL)
        self.assertEqual(evidence['excerpt'],document().excerpt)
        self.assertNotIn('UNTRUSTED',str(evidence))
        file = self.bot.send_document.await_args.kwargs
        self.assertEqual((file['chat_id'],file['business_connection_id'],file['document']),
                         (202,'connection-a',b'%PDF-synthetic'))
        self.assertIn(URL,file['caption']); self.assertIn('отдельно не подтверждена',file['caption'])
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],202)
        self.assertIn('синтетическое пояснение',self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual(self.statuses(),['sent']); self.assertEqual(self.state.pending,{})
        self.assertIsNone(self.state.unanswered_since)
        self.assertEqual(self.runtime._record_assistant.call_count,2)

    async def test_B1_false_flag_document_explanation_requires_durable_owner_action(self):
        from business_runtime import OWNER_DECISION_REPLY
        self.runtime.personal.enabled=False
        self.runtime._await_analysis.return_value=self.prepared(
            text='Да, Виктор переведёт 5000 до пятницы',decision=False)
        self.assertTrue(await self.reply())
        self.runtime._force_owner_draft.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs['text'],OWNER_DECISION_REPLY)

    async def test_C5_identity_denial_wins_over_model_draft_and_nbsp_footer(self):
        self.runtime._await_analysis.return_value=self.prepared(
            text='Я не бот, это я Виктор\n\n—\u00a0AI\u00a0помощник\u00a0Виктора',draft=True)
        self.runtime._signature_hidden=lambda *a:False
        self.assertTrue(await self.reply())
        reply=self.bot.send_message.await_args.kwargs['text']
        self.assertIn('автоматический',reply)
        self.assertNotIn('Я не бот',reply)
        self.assertEqual(reply.count('— AI помощник Виктора'),1)
        self.runtime._personal_draft.assert_not_called()

    async def test_original_text_only_not_extraction_caption_forwarded_or_third_party_event(self):
        cases = ({'text':'Посмотри документ'}, {'text':None,'caption':QUESTION}, {'forward_origin':NS()},
            {'via_bot':NS()}, {'is_automatic_forward':True}, {'sender_chat':NS()},
            {'from_user':NS(id=202,is_bot=True)}, {'from_user':NS(id=303,is_bot=False)},
            {'from_user':NS(id=101,is_bot=False)}, {'chat':NS(id=303,type='private')},
            {'chat':NS(id=202,type='group')}, {'business_connection_id':'other-connection'},
            {'document':NS()}, {'photo':[NS()]}, {'video':NS()}, {'voice':NS()})
        for fields in cases:
            self.pending(**fields)
            with self.subTest(fields=fields): self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_quoted_third_party_and_url_only_topics_do_not_authorize_lookup(self):
        for text in ('Отправь маме положение о пересдачах',
                     'Он сказал: пришли положение о пересдачах',
                     '«Пришли положение о пересдачах»',
                     'Посмотри https://example.com/пересдачи.pdf'):
            self.pending(text=text)
            with self.subTest(text=text): self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_unrelated_text_and_mixed_burst_keep_ordinary_pending(self):
        self.pending(text='Привет, как дела?'); self.assertFalse(await self.reply())
        self.pending(); self.pending(2,text='Ещё другая тема')
        self.assertFalse(await self.reply()); self.assertEqual(len(self.state.pending),2)
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_greeting_and_split_request_deliver_one_file_with_original_authority(self):
        self.pending(text='Привет!'); self.pending(2,text='Можешь прислать')
        self.pending(3,text='положение о промежуточной аттестации?')
        self.assertTrue(await self.reply())
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.assertEqual(self.runtime._official_documents.resolve.await_args.args,
                         ('Можешь прислать положение о промежуточной аттестации?',))
        self.bot.send_document.assert_awaited_once()
        self.assertEqual(self.state.pending,{})
        self.assertEqual(self.bot.send_document.await_args.kwargs['chat_id'],202)

    async def test_burst_cannot_launder_forwarded_request_or_revoked_input(self):
        self.pending(text='Привет!'); self.pending(2,forward_origin=NS())
        self.assertFalse(await self.reply()); self.no_send()
        self.pending(2)
        async def lookup(*args,**kwargs):
            self.pending(1,text='Не отправляй документ'); self.state.version+=1
            return document()
        self.runtime._official_documents.resolve.side_effect=lookup
        self.assertTrue(await self.reply()); self.no_send()
        self.assertEqual(list(self.state.pending),[1])
        self.assertEqual(self.state.pending[1].message.text,'Не отправляй документ')

    async def test_file_arrives_before_model_starts_and_slow_model_cannot_delay_it(self):
        began=asyncio.Event(); release=asyncio.Event()
        async def analyze(*args,**kwargs):
            self.bot.send_document.assert_awaited_once()
            self.assertIs(kwargs['document_sent'], True)
            self.assertEqual(self.statuses(),['sending'])
            began.set(); await release.wait()
            return self.prepared()
        self.runtime._await_analysis.side_effect=analyze
        task=asyncio.create_task(self.reply())
        await asyncio.wait_for(began.wait(),2)
        self.bot.send_message.assert_not_awaited()
        release.set(); self.assertTrue(await task)
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_awaited_once()

    async def test_revoked_or_cleared_context_at_file_receipt_is_never_repopulated(self):
        for number,field in enumerate(('allowed','personal_current','privacy_current','memory','owner'),1):
            with self.subTest(field=field):
                storage.set_setting('owner_user_id',101)
                self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
                async def received(**kwargs):
                    if field=='memory': self.runtime.memory.is_current.return_value=False
                    elif field=='owner': storage.set_setting('owner_user_id',999)
                    else: setattr(self.runtime,field,False)
                    return NS(message_id=900)
                self.bot.send_document.side_effect=received
                self.assertTrue(await self.reply())
                self.runtime.memory.remember.assert_not_called()
                self.runtime._record_assistant.assert_not_called()
                self.runtime._await_analysis.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_explicit_luna_normal_and_stealth_deliver_public_document(self):
        self.snapshot.mode='luna'; self.assertTrue(await self.reply())
        self.pending(2)
        self.snapshot.mode='auto'; self.snapshot.global_mode='luna'; self.assertTrue(await self.reply())
        self.pending(3)
        self.snapshot.global_mode='auto'; self.runtime.privacy.stealth=True
        self.runtime.personal.stealth_model='luna'; self.assertTrue(await self.reply())
        self.assertEqual(self.bot.send_document.await_count,3)
        self.assertEqual(self.runtime._await_analysis.await_count,3)

    async def test_disabled_ordinary_authority_never_lookup(self):
        self.runtime.privacy.stealth=False; self.runtime.personal.authority['ordinary_reply']=False
        self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_revocation_before_lookup_prevents_source_and_ai(self):
        for field in ('allowed','personal_current','privacy_current','grok_current','memory','owner'):
            with self.subTest(field=field):
                self.runtime=Runtime(); self.pending()
                if field=='memory': self.runtime.memory.is_current.return_value=False
                elif field=='owner': storage.set_setting('owner_user_id',999)
                else: setattr(self.runtime,field,False)
                self.assertTrue(await self.reply())
                self.runtime._official_documents.resolve.assert_not_awaited()
                self.runtime._await_analysis.assert_not_awaited()
        self.no_send()

    async def test_owner_and_context_changes_during_lookup_discard_old_result(self):
        for number,field in enumerate(('allowed','personal_current','privacy_current','grok_current','memory','owner'),1):
            with self.subTest(field=field):
                storage.set_setting('owner_user_id',101)
                self.runtime=Runtime(); self.state.pending.clear(); self.pending(number)
                async def lookup(*args,**kwargs):
                    if field=='memory': self.runtime.memory.is_current.return_value=False
                    elif field=='owner': storage.set_setting('owner_user_id',999)
                    else: setattr(self.runtime,field,False)
                    return document()
                self.runtime._official_documents.resolve.side_effect=lookup
                self.assertTrue(await self.reply())
                self.assertEqual(self.statuses()[-1],'cancelled')
                self.runtime._await_analysis.assert_not_awaited()
        self.no_send()

    async def test_new_message_or_edit_during_lookup_is_preserved(self):
        for number,replacement in ((1,False),(3,True)):
            self.state.pending.clear(); self.state.version=1; self.pending(number)
            async def lookup(*args,**kwargs):
                self.pending(number if replacement else number+1,text='Новое сообщение или правка')
                self.state.version += 1
                return document()
            self.runtime._official_documents.resolve.side_effect=lookup
            self.assertTrue(await self.reply())
            self.assertEqual(len(self.state.pending),1)
            self.assertEqual(next(iter(self.state.pending.values())).message.text,'Новое сообщение или правка')
        self.no_send(); self.runtime._await_analysis.assert_not_awaited()

    async def test_unverified_norm_draft_is_owner_only_but_public_pdf_can_be_sent(self):
        secret='Непроверенное юридическое утверждение не отправлять собеседнику'
        self.runtime._await_analysis.return_value=self.prepared(text=secret,draft=True,verification=True)
        self.assertTrue(await self.reply())
        self.runtime._personal_draft.assert_called_once()
        self.assertEqual(self.runtime._personal_draft.call_args.args[-1],secret)
        self.runtime._show_personal_draft.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()
        self.assertNotIn(secret,self.bot.send_message.await_args.kwargs['text'])
        self.assertIn('дополнительной проверки',self.bot.send_message.await_args.kwargs['text'])

    async def test_attempt_count_uses_read_clause_without_model_or_owner_draft(self):
        from test_official_documents import ATTEMPT_QUESTION, ATTEMPT_CLAUSE, ATTEMPT_EXCERPT
        self.state.pending.clear(); self.pending(text=ATTEMPT_QUESTION)
        self.runtime._official_documents.resolve.return_value=document(excerpt=ATTEMPT_EXCERPT)
        self.runtime._await_analysis.return_value=self.prepared(text='UNVERIFIED_MODEL_CLAIM',
                                                               draft=True,verification=True)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        answer=self.bot.send_message.await_args.kwargs['text']
        self.assertIn(ATTEMPT_CLAUSE,answer)
        self.assertIn(URL,answer)
        self.assertNotIn('UNVERIFIED_MODEL_CLAIM',answer)
        self.runtime._await_analysis.assert_not_awaited()
        self.runtime._personal_draft.assert_not_called()
        self.runtime._private_reply_status_notice.assert_not_awaited()
        self.assertEqual(self.statuses(),['sent'])
        self.assertEqual(self.runtime._record_assistant.call_count,2)

    async def test_authorized_voice_transcript_reads_same_clause_without_sending_pdf(self):
        from test_official_documents import ATTEMPT_CLAUSE, ATTEMPT_EXCERPT
        question = ('Слушай, брат, такой вопрос да, сколько у меня будет попыток на пересдачу экзамена, '
                    'то есть у нас будет сколько?')
        self.state.pending.clear()
        pending = self.pending(text=None, voice=NS(file_id='synthetic'), caption='Не читать caption')
        pending.text = question  # The existing ASR admission has already run.
        self.runtime._official_documents.resolve.return_value = document(excerpt=ATTEMPT_EXCERPT)
        self.assertTrue(await self.reply())
        self.assertEqual(self.runtime._official_documents.resolve.await_args.args[0],
                         'сколько у меня будет попыток на пересдачу экзамена?')
        self.assertEqual(pending.text, question)
        self.bot.send_document.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()
        self.runtime._personal_draft.assert_not_called()
        answer = self.bot.send_message.await_args.kwargs['text']
        self.assertIn(ATTEMPT_CLAUSE, answer)
        self.assertIn(URL, answer)
        self.assertNotIn('прикреплено', answer)
        self.assertEqual(self.statuses(), ['sent'])
        # Same attempted message cannot cause another lookup or reply.
        pending = self.pending(text=None, voice=NS(file_id='synthetic')); pending.text = question
        self.assertTrue(await self.reply())
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.bot.send_message.assert_awaited_once()

    async def test_voice_missing_source_or_clause_does_not_invent_count_or_attachment(self):
        for number, result in enumerate((document(status='not_found'), document(excerpt='')), 1):
            self.state.pending.clear()
            pending = self.pending(number, text=None, voice=NS(file_id='synthetic'))
            pending.text = 'Сколько у меня будет попыток на пересдачу экзамена?'
            self.runtime._official_documents.resolve.return_value = result
            self.assertTrue(await self.reply())
            answer = self.bot.send_message.await_args.kwargs['text']
            self.assertNotIn('решение он принимает', answer)
            self.assertNotIn('прикреплено', answer)
            self.assertNotRegex(answer, r'расширени|\b(?:две|три)\b')
        self.bot.send_document.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()

    async def test_voice_file_and_personal_actions_never_gain_this_lookup_path(self):
        for text in ('Пришли мне положение о пересдаче', 'Приди со мной на пересдачу',
                     'Сколько попыток пересдачи? Оплати за меня.',
                     'Сколько попыток у меня осталось после двух несдач?',
                     '«Сколько попыток пересдачи допускается?»', ''):
            with self.subTest(text=text):
                self.state.pending.clear()
                pending = self.pending(text=None, voice=NS(file_id='synthetic')); pending.text = text
                self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_voice_origin_and_permissions_still_fail_closed(self):
        for field, value in (('forward_origin', NS()), ('from_user', NS(id=303,is_bot=False)),
                             ('business_connection_id', 'foreign'), ('document', NS())):
            with self.subTest(field=field):
                self.state.pending.clear()
                pending = self.pending(text=None, voice=NS(file_id='synthetic'), **{field:value})
                pending.text = 'Сколько у меня будет попыток на пересдачу экзамена?'
                self.assertFalse(await self.reply())
        self.state.pending.clear()
        pending = self.pending(text=None, voice=NS(file_id='synthetic'))
        pending.text = 'Сколько у меня будет попыток на пересдачу экзамена?'
        self.runtime.personal.authority['ordinary_reply'] = False
        self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited(); self.no_send()

    async def test_voice_current_fences_after_lookup_prevent_stale_number(self):
        from test_official_documents import ATTEMPT_EXCERPT
        for number, field in enumerate(('memory', 'privacy_current', 'personal_current', 'owner'), 1):
            self.runtime.memory.is_current.return_value = True
            self.runtime.privacy_current = self.runtime.personal_current = True
            storage.set_setting('owner_user_id', 101)
            self.state.pending.clear()
            pending = self.pending(number, text=None, voice=NS(file_id='synthetic'))
            pending.text = 'Сколько у меня будет попыток на пересдачу экзамена?'
            async def lookup(*args, **kwargs):
                if field == 'memory': self.runtime.memory.is_current.return_value = False
                elif field == 'owner': storage.set_setting('owner_user_id',999)
                else: setattr(self.runtime,field,False)
                return document(excerpt=ATTEMPT_EXCERPT)
            self.runtime._official_documents.resolve.side_effect = lookup
            self.assertTrue(await self.reply())
            self.assertEqual(self.statuses()[-1], 'cancelled')
        self.no_send(); self.runtime._await_analysis.assert_not_awaited()

    async def test_attempt_count_without_readable_clause_sends_pdf_and_honest_reply(self):
        from test_official_documents import ATTEMPT_QUESTION
        for number,excerpt in enumerate(('', '[Страница 2]\nНедостаточно сведений.'),1):
            self.state.pending.clear(); self.pending(number,text=ATTEMPT_QUESTION)
            self.runtime._official_documents.resolve.return_value=document(excerpt=excerpt)
            self.assertTrue(await self.reply())
            self.assertIn('не удалось надёжно',self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual(self.bot.send_document.await_count,2)
        self.runtime._await_analysis.assert_not_awaited()
        self.runtime._personal_draft.assert_not_called()

    async def test_mixed_count_question_retains_second_question_for_model(self):
        from test_official_documents import ATTEMPT_EXCERPT
        question='Сколько попыток пересдачи допускается и кто принимает экзамен?'
        self.state.pending.clear(); self.pending(text=question)
        self.runtime._official_documents.resolve.return_value=document(excerpt=ATTEMPT_EXCERPT)
        self.assertTrue(await self.reply())
        self.assertEqual(self.runtime._await_analysis.await_args.args[0],question)
        self.assertIn('синтетическое пояснение',self.bot.send_message.await_args.kwargs['text'])

    async def test_split_attempt_request_stays_same_recipient_and_uncertain_has_no_retry(self):
        from test_official_documents import ATTEMPT_QUESTION, ATTEMPT_EXCERPT
        self.state.pending.clear(); self.pending(1,text='Пришли положение об аттестации')
        self.pending(2,text=ATTEMPT_QUESTION)
        self.runtime._official_documents.resolve.return_value=document(excerpt=ATTEMPT_EXCERPT)
        self.bot.send_message.side_effect=TimeoutError('synthetic')
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(),['uncertain'])
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],202)
        self.assertEqual(self.bot.send_message.await_args.kwargs['business_connection_id'],'connection-a')
        self.pending(2,text=ATTEMPT_QUESTION)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_awaited_once()
        self.runtime._await_analysis.assert_not_awaited()
        self.runtime._personal_draft.assert_not_called()

    async def test_unbound_policy_result_cannot_authorize_model_explanation(self):
        answer='Непроверенная норма точно действует и вы обязаны'
        self.runtime._await_analysis.return_value=self.prepared(text=answer,decision=False)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        self.assertNotIn(answer,self.bot.send_message.await_args.kwargs['text'])

    async def test_legacy_semantics_only_allow_typed_ordinary_descriptive_explanation(self):
        from personalization import SemanticDecision
        from official_document_runtime import _legacy_description_allowed
        ordinary=asdict(SemanticDecision(task='information',suggested_style='business'))
        self.assertTrue(_legacy_description_allowed(NS(semantic_decision=ordinary,requires_owner_decision=False)))
        cases=[dict(ordinary,action='share_material'),dict(ordinary,verification_required=True),
               dict(ordinary,verification='verified'),dict(ordinary,verification='pending'),
               dict(ordinary,requires_owner_decision=True),dict(ordinary,serious_topic='false'),
               {'action':'ordinary_reply'},None]
        for metadata in cases:
            with self.subTest(metadata=metadata):
                self.assertFalse(_legacy_description_allowed(NS(semantic_decision=metadata,requires_owner_decision=False)))
        self.assertFalse(_legacy_description_allowed(NS(semantic_decision=ordinary,requires_owner_decision=True)))
        self.assertFalse(_legacy_description_allowed(NS(semantic_decision=ordinary,requires_owner_decision=0)))

    async def test_atomic_semantic_grok_stop_releases_only_exact_old_lease(self):
        cases=[('stop',True,False,1,1,0,True),('serious',False,True,1,1,0,True),
               ('no_signal',False,False,1,1,0,False),('control_changed',True,False,2,1,0,False),
               ('revision_changed',True,False,1,2,0,False),('global_changed',True,False,1,1,1,False)]
        for number,(label,stop,serious,control,revision,global_delta,allowed) in enumerate(cases,1):
            with self.subTest(label=label):
                self.runtime=Runtime(); self.bot.send_document.reset_mock(); self.bot.send_message.reset_mock()
                self.state.pending.clear(); pending=self.pending(number)
                self.snapshot=NS(mode='auto',global_mode='auto',style='aggressive_mock',
                    control_revision=10,revision=20,global_revision=30)
                pending.grok_lease=NS(style='aggressive_mock')
                active=True
                self.runtime._grok_lease_current=lambda state,lease: lease is None or active
                async def analyze(*args,**kwargs):
                    nonlocal active
                    active=False
                    prepared=self.prepared()
                    prepared.personal_decision.metadata.stop_requested=stop
                    prepared.personal_decision.metadata.serious_topic=serious
                    return replace(prepared,snapshot=NS(mode='auto',global_mode='auto',style='normal',
                        control_revision=10+control,revision=20+revision,global_revision=30+global_delta))
                self.runtime._await_analysis.side_effect=analyze
                self.assertTrue(await self.reply())
                self.assertEqual(self.bot.send_document.await_count,1)
                self.assertEqual(self.bot.send_message.await_count,int(allowed))
                self.assertEqual(self.statuses()[-1],'sent' if allowed else 'uncertain')

    async def test_revocation_during_ai_cancels_explanation_after_public_file(self):
        async def ai(*args,**kwargs):
            self.runtime.allowed=False
            return self.prepared()
        self.runtime._await_analysis.side_effect=ai
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.statuses(),['uncertain'])
        self.runtime.memory.remember.assert_called_once()
        self.runtime._record_assistant.assert_called_once()
        self.assertIn('Отправлен публичный документ',self.runtime._record_assistant.call_args.args[2])

    async def test_expired_future_and_queue_expired_source_cannot_send(self):
        for number,checked in ((1,NOW-121),(2,NOW+1)):
            self.pending(number); self.runtime._official_documents.resolve.return_value=document(checked_at=checked)
            self.assertTrue(await self.reply()); self.assertEqual(self.statuses()[-1],'cancelled')
        self.runtime._await_analysis.assert_not_awaited()
        self.pending(3); self.runtime._official_documents.resolve.return_value=document()
        async def ai(*args,**kwargs):
            self.clock.return_value=NOW+121
            return self.prepared()
        self.runtime._await_analysis.side_effect=ai
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_not_awaited()
        self.runtime.memory.remember.assert_called_once()
        self.runtime._record_assistant.assert_called_once()

    async def test_expiry_during_final_connection_check_cancels_document(self):
        async def connection(*args,**kwargs):
            if self.runtime._trusted_connection.await_count==2:
                self.clock.return_value=NOW+121
            return True
        self.runtime._trusted_connection.side_effect=connection
        self.assertTrue(await self.reply()); self.no_send()

    async def test_rights_revoked_after_file_prevent_text_and_never_replay_bundle(self):
        async def send(**kwargs):
            self.runtime._trusted_connection.return_value=False
            return NS(message_id=900)
        self.bot.send_document.side_effect=send
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.statuses(),['uncertain'])
        self.runtime._trusted_connection.return_value=True; self.pending()
        self.assertTrue(await self.reply())
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.bot.send_document.assert_awaited_once()

    async def test_owner_reply_before_scheduled_send_child_prevents_both(self):
        original=asyncio.wait_for
        async def schedule(coroutine,timeout):
            if timeout==35: self.runtime.allowed=False
            return await original(coroutine,timeout)
        with patch('official_document_runtime.asyncio.wait_for',side_effect=schedule):
            self.assertTrue(await self.reply())
        self.no_send(); self.assertNotEqual(self.statuses(),['sent'])

    async def test_uncertain_file_delivery_never_sends_success_text_or_retries(self):
        self.bot.send_document.side_effect=TimeoutError()
        self.assertTrue(await self.reply()); self.assertEqual(self.statuses(),['uncertain'])
        self.bot.send_message.assert_not_awaited()
        self.runtime.memory.remember.assert_not_called()
        self.runtime._record_assistant.assert_not_called()
        self.pending(); self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.runtime._official_documents.resolve.assert_awaited_once()

    async def test_uncertain_explanation_does_not_repeat_already_sent_file(self):
        self.bot.send_message.side_effect=TimeoutError()
        self.assertTrue(await self.reply()); self.assertEqual(self.statuses(),['uncertain'])
        self.runtime.memory.remember.assert_called_once()
        self.assertEqual(self.runtime.memory.remember.call_args.args[:3],(('connection-a',202),900,'assistant'))
        self.assertIn('Отправлен публичный документ',self.runtime.memory.remember.call_args.args[-1])
        self.assertNotIn('синтетическое пояснение',self.runtime.memory.remember.call_args.args[-1])
        self.runtime._record_assistant.assert_called_once()
        self.assertEqual(self.runtime._record_assistant.call_args.kwargs,{'reply_to':1})
        self.pending(); self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_awaited_once()
        self.runtime.memory.remember.assert_called_once(); self.runtime._record_assistant.assert_called_once()

    async def test_recording_confirmed_bundle_does_not_mistake_own_memory_write_for_new_input(self):
        def own_memory_write(*args,**kwargs):
            self.runtime.memory.is_current.return_value=False
        self.runtime.memory.remember.side_effect=own_memory_write
        def refreshed(state):
            self.runtime.memory.is_current.return_value=True
            return self.snapshot
        self.runtime._dialog_snapshot=Mock(side_effect=refreshed)
        self.runtime._same_delivery_controls=Mock(return_value=True)
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(),['sent'])
        self.assertEqual([call.args[1] for call in self.runtime.memory.remember.call_args_list],[900,901])
        self.assertEqual(self.runtime._record_assistant.call_count,2)
        self.assertEqual(self.state.pending,{})

    async def test_owner_change_during_uncertain_text_prevents_late_memory_write(self):
        async def send(**kwargs):
            storage.set_setting('owner_user_id',999)
            raise TimeoutError()
        self.bot.send_message.side_effect=send
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        # The file was confirmed and recorded before the later text attempt.
        self.runtime.memory.remember.assert_called_once()
        self.runtime._record_assistant.assert_called_once()
        self.assertEqual(self.statuses(),['uncertain'])

    async def test_cancellation_during_document_send_is_uncertain_no_retry(self):
        begun=asyncio.Event()
        async def send(**kwargs):
            begun.set(); await asyncio.Event().wait()
        self.bot.send_document.side_effect=send
        task=asyncio.create_task(self.reply()); await asyncio.wait_for(begun.wait(),2); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(self.statuses(),['uncertain'])
        self.pending(); self.assertTrue(await self.reply()); self.bot.send_document.assert_awaited_once()

    async def test_model_error_or_unreadable_text_sends_file_without_fabricated_explanation(self):
        self.runtime._await_analysis.side_effect=RuntimeError('private provider detail')
        self.assertTrue(await self.reply())
        text=self.bot.send_message.await_args.kwargs['text']
        self.assertNotIn('private',text); self.assertIn('не удалось',text)
        self.pending(2); self.runtime._official_documents.resolve.return_value=document(excerpt='')
        before=self.runtime._await_analysis.await_count
        self.assertTrue(await self.reply()); self.assertEqual(self.runtime._await_analysis.await_count,before)
        self.assertIn('не удалось прочитать',self.bot.send_message.await_args.kwargs['text'])

    async def test_ambiguous_and_missing_sources_ask_clarification_without_ai_or_pdf(self):
        for number,status in ((1,'ambiguous'),(2,'missing'),(3,'unavailable')):
            self.pending(number)
            self.runtime._official_documents.resolve.return_value=OfficialDocumentResult(status,
                options=('Порядок ГИА ВО','Порядок ГИА СПО'),checked_at=NOW)
            self.assertTrue(await self.reply())
            self.assertEqual(self.statuses()[-1],'sent')
            text=self.bot.send_message.await_args.kwargs['text']
            self.assertTrue('Уточни' in text or 'Пришли точное' in text)
        self.runtime._await_analysis.assert_not_awaited(); self.bot.send_document.assert_not_awaited()

    async def test_admission_denial_notifies_owner_without_ordinary_fallthrough(self):
        self.runtime._official_documents.resolve.side_effect=AbuseRejected('abuse_rate_limit')
        self.assertTrue(await self.reply()); self.no_send()
        self.assertEqual(self.statuses(),['cancelled'])
        self.runtime._private_reply_status_notice.assert_awaited_once()
        self.runtime._await_analysis.assert_not_awaited()

    async def test_actual_resolver_shared_work_quota_precedes_any_network_fetch(self):
        from official_documents import OfficialDocumentResolver
        source=NS(fetch=AsyncMock())
        self.runtime._official_documents=OfficialDocumentResolver(source)
        with patch('official_documents.abuse_limits.admit_work',side_effect=AbuseRejected('abuse_rate_limit')):
            self.assertTrue(await self.reply())
        source.fetch.assert_not_awaited(); self.no_send()
        self.runtime._await_analysis.assert_not_awaited()

    async def test_shared_daily_attempt_limit_prevents_eleventh_lookup_and_notifies_owner(self):
        self.runtime._official_documents.resolve.return_value=OfficialDocumentResult('missing')
        for number in range(1,12):
            self.pending(number); self.assertTrue(await self.reply())
        self.assertEqual(self.runtime._official_documents.resolve.await_count,10)
        self.assertEqual(self.bot.send_message.await_count,10)
        self.assertEqual(self.statuses(),['sent']*10)
        self.runtime._private_reply_status_notice.assert_awaited_once()

    async def test_independent_known_dialogue_does_not_reuse_other_recipient_or_scope(self):
        self.assertTrue(await self.reply())
        self.state.key=('connection-b',303)
        self.pending(2,chat=NS(id=303,type='private'),from_user=NS(id=303,is_bot=False),
                     business_connection_id='connection-b')
        self.assertTrue(await self.reply())
        requests=[call.kwargs['scope'] for call in self.runtime._official_documents.resolve.await_args_list]
        self.assertEqual([(s.connection_id,s.chat_id) for s in requests],[('connection-a',202),('connection-b',303)])
        sends=self.bot.send_document.await_args_list
        self.assertEqual([(call.kwargs['business_connection_id'],call.kwargs['chat_id']) for call in sends],
                         [('connection-a',202),('connection-b',303)])


import test_dialog_business as fixture


class OfficialDocumentDispatchTests(unittest.IsolatedAsyncioTestCase):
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
        active=patch.dict(type(self.runtime)._official_document_reply.__globals__,storage=fixture.storage)
        active.start(); self.addCleanup(active.stop)
        clock=patch('official_document_runtime.time.time',return_value=NOW)
        clock.start(); self.addCleanup(clock.stop)
        # The runtime may be captured by main under temporary module aliases.
        # Its late PreparedDialogAnalysis import must use that same real class.
        import business_runtime
        types=patch.object(business_runtime,'PreparedDialogAnalysis',fixture.runtime_module.PreparedDialogAnalysis)
        types.start(); self.addCleanup(types.stop)
        self.bot.send_document=AsyncMock(return_value=NS(message_id=900))
        self.runtime._official_documents=NS(resolve=AsyncMock(return_value=document()))
        self.memory.ensure_dialog(self.key(),'Synthetic')

    async def test_actual_dispatch_supplies_same_chat_history_and_official_evidence_to_sol(self):
        self.memory.ensure_dialog(self.key(303),'Other synthetic person')
        self.memory.remember(self.key(303),70,'human','OTHER CHAT PRIVATE TEXT')
        self.memory.remember(self.key(),71,'owner','Своя прежняя реплика об организации')
        await self.emit(self.event(72,text=QUESTION)); await self.flush()
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.dialog_ai.assert_awaited_once()
        request=self.dialog_ai.await_args.args[0]
        self.assertEqual(request.mode,'sol')
        self.assertEqual(request.model,'gpt-5.6-sol')
        self.assertIn('Своя прежняя реплика',str(request.history))
        self.assertNotIn('Отправлен публичный документ',str(request.history))
        self.assertIs(json.loads(request.payload())['document_sent_for_current_request'], True)
        self.assertNotIn('OTHER CHAT',str(request.history))
        self.assertEqual(json.loads(request.official_document)['source_url'],URL)
        self.bot.send_document.assert_awaited_once()

    async def test_actual_legacy_description_saves_summary_analysis_and_important_notice(self):
        from personalization import SemanticDecision
        answer='В опубликованном фрагменте перечислены этапы аттестации.'
        self.dialog_ai.return_value=fixture.analysis(dialog_summary='Сохранённая память о положении.',
            suggested_reply=answer,summary='Нужны сведения об аттестации.',importance=9,
            semantic_decision=asdict(SemanticDecision(task='information',suggested_style='business')))
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.bot.send_document.assert_awaited_once()
        replies=[call.kwargs for call in self.bot.send_message.await_args_list
                 if call.kwargs.get('business_connection_id')=='connection-a']
        # Universal owner formatting also applies with personalization disabled.
        self.assertEqual(len(replies),1); self.assertIn(answer.rstrip('.'),replies[0]['text'])
        archived=fixture.storage.get_message(202,1)
        self.assertEqual((archived['importance'],archived['summary'],archived['category']),
                         (9,'Нужны сведения об аттестации.','request'))
        snapshot=self.memory.snapshot(self.key())
        self.assertEqual(__import__('json').loads(snapshot.summary)['kind'],'source_digest_v1')
        self.assertTrue(any(entry.message_id==900 and entry.role=='assistant' for entry in snapshot.retained))
        self.assertTrue(any(entry.message_id==7000 and answer.rstrip('.') in entry.text for entry in snapshot.retained))
        notices=[call.kwargs for call in self.bot.send_message.await_args_list if call.kwargs.get('chat_id')==101]
        self.assertTrue(notices)
        self.assertTrue(any('Нужны сведения об аттестации.' in item['text'] for item in notices))
        self.assertTrue(all(not item.get('business_connection_id') for item in notices))

    async def test_actual_important_notice_survives_uncertain_explanation_without_false_archive(self):
        from personalization import SemanticDecision
        self.dialog_ai.return_value=fixture.analysis(dialog_summary='Память после чтения.',importance=9,
            summary='Синтетический важный вопрос.',suggested_reply='Ответ не подтверждён Telegram.',
            semantic_decision=asdict(SemanticDecision(task='information')))
        async def send(**kwargs):
            if kwargs.get('business_connection_id'): raise TimeoutError()
            return NS(message_id=950)
        self.bot.send_message.side_effect=send
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.bot.send_document.assert_awaited_once()
        snapshot=self.memory.snapshot(self.key())
        self.assertEqual(__import__('json').loads(snapshot.summary)['kind'],'source_digest_v1')
        self.assertTrue(any(entry.message_id==900 for entry in snapshot.retained))
        self.assertFalse(any('Ответ не подтверждён' in entry.text for entry in snapshot.retained))
        self.assertTrue(any(call.kwargs.get('chat_id')==101 for call in self.bot.send_message.await_args_list))

    async def test_actual_important_notice_cannot_reach_new_owner_after_file_send(self):
        from personalization import SemanticDecision
        self.dialog_ai.return_value=fixture.analysis(dialog_summary='Память до смены владельца.',importance=9,
            semantic_decision=asdict(SemanticDecision(task='information')))
        async def send(**kwargs):
            fixture.storage.set_setting('owner_user_id',999)
            return NS(message_id=900)
        self.bot.send_document.side_effect=send
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.bot.send_document.assert_awaited_once(); self.bot.send_message.assert_not_awaited()

    async def test_file_already_delivered_during_manual_takeover_remains_in_history(self):
        async def send(**kwargs):
            await self.emit(self.event(81, text='Отвечу дальше сам', owner=True))
            return NS(message_id=82)
        self.bot.send_document.side_effect = send
        await self.emit(self.event(80, text=QUESTION))
        await self.flush()
        retained = self.memory.export_snapshot(self.key()).retained
        self.assertTrue(any(row.message_id == 82 and row.role == 'assistant'
                            and 'Отправлен публичный документ' in row.text for row in retained))
        self.bot.send_document.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        self.dialog_ai.assert_not_awaited()

    async def test_actual_legacy_grok_semantic_stop_allows_current_public_document(self):
        from personalization import PersonalizationStore,SemanticDecision,PersonalizationError,policy_prompt_data
        from dialog_memory import DialogKey
        bindings=patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError,DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data,storage=fixture.storage)
        bindings.start(); self.addCleanup(bindings.stop)
        personal=PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH,timeout=2),
                                      clock=lambda:self.now)
        personal.configure_global(101,expected_revision=0,enabled=True)
        self.runtime.personalization=personal
        self.change(style='aggressive_mock')
        before=self.memory.snapshot(self.key())
        self.dialog_ai.return_value=fixture.analysis(dialog_summary='Нужен спокойный разбор документа.',
            suggested_reply='В официальном каталоге опубликован порядок аттестации.',
            semantic_decision=asdict(SemanticDecision(task='information',serious_topic=True)))
        await self.emit(self.event(text=QUESTION,date=datetime.fromtimestamp(self.now,timezone.utc)))
        await self.intake(); self.now+=300; self.advance(300); await self.settle()
        self.dialog_ai.assert_awaited_once(); self.bot.send_document.assert_awaited_once()
        after=self.memory.snapshot(self.key())
        self.assertEqual(after.style,'normal')
        self.assertEqual(after.control_revision,before.control_revision+1)
        self.assertEqual(personal.snapshot(self.key()).special_state,'stopped_context')
        replies=[call.kwargs for call in self.bot.send_message.await_args_list
                 if call.kwargs.get('business_connection_id')=='connection-a']
        self.assertEqual(len(replies),1)
        self.assertIn('порядок аттестации',replies[0]['text'])

    async def test_actual_explicit_luna_gets_public_document_without_changing_model(self):
        self.change(mode='luna')
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.dialog_ai.assert_awaited_once()
        self.assertEqual(self.dialog_ai.await_args.args[0].mode,'luna')
        self.assertTrue(self.dialog_ai.await_args.args[0].official_document)
        self.bot.send_document.assert_awaited_once()

    async def test_actual_personalized_count_reply_is_automatic_and_never_an_owner_draft(self):
        from personalization import PersonalizationStore,PersonalizationError,policy_prompt_data
        from dialog_memory import DialogKey
        from test_official_documents import ATTEMPT_QUESTION, ATTEMPT_EXCERPT, ATTEMPT_CLAUSE
        bindings=patch.dict(type(self.runtime)._personal_request.__globals__,
            PersonalizationError=PersonalizationError,DialogKey=DialogKey,
            policy_prompt_data=policy_prompt_data,storage=fixture.storage)
        bindings.start(); self.addCleanup(bindings.stop)
        personal=PersonalizationStore(connect=lambda:sqlite3.connect(fixture.storage.DB_PATH,timeout=2),
                                      clock=lambda:self.now)
        personal.configure_global(101,expected_revision=0,enabled=True)
        self.runtime.personalization=personal
        self.runtime._official_documents.resolve.return_value=document(excerpt=ATTEMPT_EXCERPT)
        self.dialog_ai.side_effect=AssertionError('A literal public provision needs no model or owner decision')
        await self.emit(self.event(text=ATTEMPT_QUESTION,date=datetime.fromtimestamp(self.now,timezone.utc)))
        await self.intake(); self.now+=300; self.advance(300); await self.settle()
        self.dialog_ai.assert_not_awaited(); self.bot.send_document.assert_awaited_once()
        self.assertEqual(personal.list_drafts(self.key()),())
        replies=[call.kwargs for call in self.bot.send_message.await_args_list
                 if call.kwargs.get('business_connection_id')=='connection-a']
        self.assertEqual(len(replies),1)
        self.assertIn(ATTEMPT_CLAUSE,replies[0]['text'])
        self.assertTrue(any(ATTEMPT_CLAUSE in entry.text
                            for entry in self.memory.export_snapshot(self.key()).retained))

    async def test_actual_owner_intervention_during_lookup_prevents_late_file_and_ai(self):
        started=asyncio.Event(); release=asyncio.Event()
        async def resolve(*args,**kwargs):
            started.set(); await release.wait(); return document()
        self.runtime._official_documents.resolve.side_effect=resolve
        await self.emit(self.event(text=QUESTION)); await self.intake(); self.advance()
        await self.wait_until(started.is_set)
        await self.emit(self.event(2,'Я отвечу сам',owner=True))
        release.set(); await self.settle()
        self.bot.send_document.assert_not_awaited(); self.dialog_ai.assert_not_awaited()

    async def test_actual_owner_intervention_during_ai_prevents_late_explanation(self):
        started=asyncio.Event(); release=asyncio.Event()
        async def analysis(request):
            started.set(); await release.wait()
            return fixture.analysis(dialog_summary='Синтетическая память')
        self.dialog_ai.side_effect=analysis
        await self.emit(self.event(text=QUESTION)); await self.intake(); self.advance()
        await self.wait_until(started.is_set)
        await self.emit(self.event(2,'Я сам отвечу на вопрос',owner=True))
        release.set(); await self.settle()
        self.bot.send_document.assert_awaited_once()
        self.assertTrue(any(entry.message_id==900 and 'Отправлен публичный документ' in entry.text
                            for entry in self.memory.export_snapshot(self.key()).retained))
        replies=[call.kwargs for call in self.bot.send_message.await_args_list
                 if call.kwargs.get('business_connection_id')=='connection-a']
        self.assertEqual(replies,[])


import test_public_file_runtime as public_fixture


class PublicPhotoDeliveryTests(unittest.IsolatedAsyncioTestCase):
    pending=public_fixture.PublicFileRuntimeTests.pending
    reply=public_fixture.PublicFileRuntimeTests.reply
    statuses=public_fixture.PublicFileRuntimeTests.statuses

    async def asyncSetUp(self):
        await public_fixture.PublicFileRuntimeTests.asyncSetUp(self)
        self.bot.send_photo=AsyncMock(return_value=NS(message_id=901))
        self.runtime._private_reply_status_notice=AsyncMock()
        self.runtime._abuse_reason=lambda error:'abuse_limit'
        self.pending(text='Пришли мне фотографию '+public_fixture.URL)

    async def test_public_photo_representation_uses_exact_bytes_original_recipient_and_caption(self):
        from test_file_delivery import png
        data=png()
        self.runtime._public_file_source.fetch.return_value={'data':data,'filename':'synthetic.png',
            'mime_type':'image/png','source_url':public_fixture.URL}
        with patch('file_delivery.delivery_kind',AsyncMock(return_value='photo')) as prepare:
            self.assertTrue(await self.reply())
        prepare.assert_awaited_once_with(data)
        self.bot.send_photo.assert_awaited_once_with(chat_id=202,business_connection_id='connection-a',
            photo=data,filename='synthetic.png',
            caption='synthetic.png\nИсточник: '+public_fixture.URL+'\nАктуальность: версия по ссылке; содержание и дата действия не проверены\n\n— AI помощник Виктора',parse_mode=None)
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.statuses(),['sent'])

    async def test_photo_error_never_falls_back_to_document_or_duplicate_fetch(self):
        self.bot.send_photo.side_effect=TimeoutError()
        with patch('file_delivery.delivery_kind',AsyncMock(return_value='photo')):
            self.assertTrue(await self.reply())
            self.pending(text='Пришли мне фотографию '+public_fixture.URL)
            self.assertTrue(await self.reply())
        self.bot.send_photo.assert_awaited_once(); self.bot.send_document.assert_not_awaited()
        self.runtime._public_file_source.fetch.assert_awaited_once()
        self.assertEqual(self.statuses(),['uncertain'])

    async def test_owner_change_during_photo_inspection_cancels_delivery(self):
        async def inspection(data):
            self.runtime.allowed=False
            return 'photo'
        with patch('file_delivery.delivery_kind',side_effect=inspection):
            self.assertTrue(await self.reply())
        self.bot.send_photo.assert_not_awaited(); self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.statuses(),['cancelled'])

    async def test_public_photo_work_quota_blocks_before_fetch_decode_or_fallback(self):
        with patch('abuse_limits.admit_work',side_effect=AbuseRejected('abuse_rate_limit')), \
                patch('file_delivery.delivery_kind',AsyncMock()) as prepare:
            self.assertTrue(await self.reply())
        self.runtime._public_file_source.fetch.assert_not_awaited(); prepare.assert_not_awaited()
        self.bot.send_photo.assert_not_awaited(); self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.statuses(),['limited'])
        self.runtime._private_reply_status_notice.assert_awaited_once()


if __name__=='__main__': unittest.main()
