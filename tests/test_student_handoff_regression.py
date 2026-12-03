"""Misclassified small talk and study information; synthetic providers/SQLite only."""
from contextlib import closing
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dialog_request import DialogRequest
from reply_safety import OWNER_DECISION_REPLY
import test_personalized_runtime as fixture
import test_dialog_voice as voice_fixture
import test_official_document_runtime as document_fixture


QUESTION = 'Сколько у меня будет попыток на пересдачу экзамена?'
SPOKEN = ('Слушай, брат, такой вопрос да, сколько у меня будет попыток на пересдачу экзамена, '
          'то есть у нас будет сколько?')
FOLLOWUP = 'В смысле? Это ведь должен знать ты, почему ты мне не отвечаешь?'
DISCLAIMER = 'Я автоматический помощник Виктора. У меня нет чувств, но я готов помочь.'


class StudentHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.PersonalizedRuntimeTests.asyncSetUp(self)
        # These tests exercise the model-result path; official lookup has its
        # own source/ASR tests and must never contact the public site here.
        self.runtime._public_file_reply = AsyncMock(return_value=False)
    new_runtime = fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime = fixture.PersonalizedRuntimeTests.cleanup_runtime
    result = fixture.PersonalizedRuntimeTests.result
    event = fixture.PersonalizedRuntimeTests.event
    emit = fixture.PersonalizedRuntimeTests.emit
    intake = fixture.PersonalizedRuntimeTests.intake
    settle = fixture.PersonalizedRuntimeTests.settle
    wait_until = fixture.PersonalizedRuntimeTests.wait_until
    replies = fixture.PersonalizedRuntimeTests.replies
    notices = fixture.PersonalizedRuntimeTests.notices
    advance = fixture.PersonalizedRuntimeTests.advance
    key = fixture.PersonalizedRuntimeTests.key
    change = fixture.PersonalizedRuntimeTests.change
    flush = fixture.PersonalizedRuntimeTests.flush
    global_change = fixture.PersonalizedRuntimeTests.global_change

    def blocked_result(self, reply=OWNER_DECISION_REPLY):
        # The reported model classification was proposal/accept_request, not a
        # missing category permission. Only the replacement question is ordinary.
        result = self.result(task='proposal', action='accept_request', requires_owner_decision=True)
        result.requires_owner_decision = True
        result.suggested_reply = reply
        return result

    async def test_smalltalk_does_not_volunteer_identity_or_emotion_lecture(self):
        self.global_change(signature_enabled=False)
        result = self.result(); result.suggested_reply = DISCLAIMER
        self.dialog_ai.return_value = result
        await self.emit(self.event(text='Брат, как твои дела?')); await self.flush()
        self.assertEqual(self.replies()[0]['text'], 'Я на связи. А ты как?')

    async def test_study_information_misclassification_and_followup_do_not_handoff(self):
        self.global_change(signature_enabled=False)
        self.dialog_ai.return_value = self.blocked_result()
        for mid, text in enumerate((SPOKEN, FOLLOWUP), 1):
            await self.emit(self.event(mid, text=text)); await self.flush()
        self.assertEqual(len(self.replies()), 2)
        for reply in self.replies():
            self.assertNotIn('решение', reply['text'])
            self.assertNotIn('ИИ-помощник', reply['text'])
            self.assertIn('положени', reply['text'])
            self.assertNotRegex(reply['text'], r'\d|\b(?:две|три)\b|расширени')
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_drafts').fetchone()[0], 0)

    async def test_plain_information_answer_is_preserved(self):
        self.global_change(signature_enabled=False)
        result = self.result(task='information', action='ordinary_reply')
        result.suggested_reply = 'В переданном пункте речь о повторной аттестации по задолженности.'
        self.dialog_ai.return_value = result
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.assertEqual(self.replies()[0]['text'], result.suggested_reply.rstrip('.'))

    async def test_fixed_clarification_does_not_bypass_ordinary_permission(self):
        self.memory.ensure_dialog(self.key(), 'Synthetic')
        self.personal.configure(self.key(), expected_revision=0, authority={'ordinary_reply': False})
        self.dialog_ai.return_value = self.blocked_result()
        await self.emit(self.event(text=QUESTION)); await self.flush()
        self.assertEqual(self.replies(), [])

    async def test_direct_identity_still_discloses_without_provider(self):
        self.global_change(signature_enabled=False)
        await self.emit(self.event(text='Ты ИИ?')); await self.flush()
        self.dialog_ai.assert_not_awaited()
        self.assertIn('автоматический', self.replies()[0]['text'])

    def test_followup_needs_permitted_same_dialogue_topic(self):
        fn = self.runtime._ordinary_conversation_result
        result = self.blocked_result()
        for history in ((), (('human', 'Приди вместо меня на пересдачу', False),),
                        (('human', '[Более ранний архив этого диалога]\n' + QUESTION, False),),
                        (('human', QUESTION, False), ('human', 'Оплати за меня', False))):
            with self.subTest(history=history):
                request = DialogRequest(FOLLOWUP, history=history)
                self.assertIs(fn(result, FOLLOWUP, request=request), result)

    def test_real_owner_actions_do_not_become_information_clarification(self):
        fn = self.runtime._ordinary_conversation_result
        result = self.blocked_result()
        for text in ('Сколько у меня будет попыток на пересдачу экзамена? Приди со мной.',
                     'Договорись о дополнительной попытке на пересдачу экзамена',
                     'Оплати пересдачу за меня', 'Разреши мне ещё одну попытку',
                     'Брат, как твои дела? Ты бот?', 'Брат, как твои дела? Приходи завтра.'):
            with self.subTest(text=text):
                self.assertIs(fn(result, text, request=DialogRequest(text)), result)
        for suffix in (' Оплати пересдачу.', ' И приди со мной.', ' И сколько это стоит?',
                       ' И когда экзамен?', ' То есть сколько дней?'):
            text = SPOKEN + suffix
            with self.subTest(suffix=suffix):
                self.assertIs(fn(result,text,request=DialogRequest(text)),result)

    def test_available_source_and_verification_hold_only_yield_fixed_clarification(self):
        from dataclasses import asdict
        from personalization import SemanticDecision
        result = self.blocked_result('Точно разрешены 99 попыток, я договорюсь лично.')
        result.semantic_decision = asdict(SemanticDecision(task='information',action='ordinary_reply',
            verification_required=True,verification='unavailable'))
        request = DialogRequest(QUESTION,academic_context='Разрешённый синтетический фрагмент')
        value = self.runtime._ordinary_conversation_result(result,QUESTION,request=request)
        self.assertNotIn('99',value.suggested_reply)
        self.assertNotIn('договорюсь',value.suggested_reply)
        self.assertIn('фрагмент',value.suggested_reply)
        self.assertFalse(value.requires_owner_decision)
        self.assertFalse(value.semantic_decision['verification_required'])
        self.assertEqual(value.semantic_decision['action'],'ordinary_reply')
        self.assertTrue(result.requires_owner_decision)  # original result is not mutated
        official = self.runtime._ordinary_conversation_result(result,QUESTION,
            request=DialogRequest(QUESTION),official_document=True)
        self.assertIn('фрагмент',official.suggested_reply)
        self.assertNotIn('99',official.suggested_reply)

    def test_complaint_continues_topic_but_technical_filename_demand_is_not_repeated(self):
        text = 'Брат, так дела не делаются'
        request = DialogRequest(text,history=(('human',QUESTION,True),))
        result = self.result(task='clarify',action='ordinary_reply')
        result.suggested_reply = 'Пришли точное имя файла с расширением.'
        value = self.runtime._ordinary_conversation_result(result,text,request=request)
        self.assertNotIn('расширени',value.suggested_reply)
        self.assertIn('положени',value.suggested_reply)

    def test_natural_social_answer_is_not_forced_to_template(self):
        result = self.result(); result.suggested_reply = 'На связи, брат. Что у тебя нового?'
        text = 'Брат, как твои дела?'
        self.assertIs(self.runtime._ordinary_conversation_result(result,text,request=DialogRequest(text)),result)


class StudentVoiceRuntimeTests(unittest.IsolatedAsyncioTestCase):
    cleanup_runtime = voice_fixture.DialogVoiceTests.cleanup_runtime
    new_runtime = voice_fixture.DialogVoiceTests.new_runtime
    event = voice_fixture.DialogVoiceTests.event
    deleted_event = voice_fixture.DialogVoiceTests.deleted_event
    replies = voice_fixture.DialogVoiceTests.replies
    notices = voice_fixture.DialogVoiceTests.notices
    emit = voice_fixture.DialogVoiceTests.emit
    settle = voice_fixture.DialogVoiceTests.settle
    until = voice_fixture.DialogVoiceTests.until
    voice = voice_fixture.DialogVoiceTests.voice
    attempts = voice_fixture.DialogVoiceTests.attempts
    save_audio = voice_fixture.DialogVoiceTests.save_audio
    key = voice_fixture.DialogVoiceTests.key
    flush = voice_fixture.DialogVoiceTests.flush

    async def asyncSetUp(self):
        await voice_fixture.DialogVoiceTests.asyncSetUp(self)
        clock = patch('official_document_runtime.time.time',return_value=document_fixture.NOW)
        clock.start(); self.addCleanup(clock.stop)
        bindings = patch.dict(type(self.runtime)._official_document_reply.__globals__,storage=voice_fixture.storage)
        bindings.start(); self.addCleanup(bindings.stop)
        from test_official_documents import ATTEMPT_EXCERPT
        self.runtime._official_documents = SimpleNamespace(resolve=AsyncMock(
            return_value=document_fixture.document(excerpt=ATTEMPT_EXCERPT)))
        self.transcribe.return_value = SPOKEN

    async def test_exact_spoken_question_and_followup_use_actual_voice_and_dialogue_paths(self):
        from dataclasses import asdict
        from personalization import SemanticDecision
        from test_official_documents import ATTEMPT_CLAUSE
        self.dialog_ai.return_value = voice_fixture.analysis(
            suggested_reply=OWNER_DECISION_REPLY,requires_owner_decision=True,
            semantic_decision=asdict(SemanticDecision(task='proposal',action='accept_request',
                                                      requires_owner_decision=True)))
        await self.emit(self.voice()); await self.flush()
        self.transcribe.assert_awaited_once()
        self.runtime._official_documents.resolve.assert_awaited_once()
        self.assertEqual(self.runtime._official_documents.resolve.await_args.args[0],
                         'сколько у меня будет попыток на пересдачу экзамена?')
        self.dialog_ai.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()
        self.assertIn(ATTEMPT_CLAUSE,self.replies()[0]['text'])
        self.assertEqual(voice_fixture.storage.get_voice_transcript('connection-a',202,1),SPOKEN)
        self.assertTrue(any(entry.role=='human' and entry.text==SPOKEN
                            for entry in self.memory.snapshot(self.key()).retained))
        await self.emit(self.event(2,text=FOLLOWUP)); await self.flush()
        self.assertEqual(len(self.replies()),2)
        self.assertNotIn(OWNER_DECISION_REPLY,self.replies()[1]['text'])
        self.assertNotIn('расширени',self.replies()[1]['text'])
        self.transcribe.assert_awaited_once()
        self.bot.send_document.assert_not_awaited()

    async def test_spoken_count_with_new_action_is_not_canonicalized_or_fetched(self):
        self.transcribe.return_value = SPOKEN + ' И оплати за меня.'
        await self.emit(self.voice()); await self.flush()
        self.transcribe.assert_awaited_once()
        self.runtime._official_documents.resolve.assert_not_awaited()
        self.bot.send_document.assert_not_awaited()
        self.assertEqual(self.dialog_ai.await_args.args[0].text,SPOKEN+' И оплати за меня.')


if __name__ == '__main__':
    unittest.main()
