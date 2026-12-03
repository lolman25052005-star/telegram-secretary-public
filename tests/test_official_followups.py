"""Fresh public-document follow-ups, complete periods and no new send authority."""
from dataclasses import replace
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from abuse_limits import RequestScope
from dialog_memory import DialogKey, MemoryEntry
from official_documents import (OfficialDocumentResolver, OfficialDocumentResult,
    debt_deadline_information_reply, debt_deadline_information_request, debt_question_with_attachment,
    regulation_followup)
import test_official_document_runtime as runtime_fixture
import test_official_documents as source_fixture

TITLE = 'Положение о промежуточной аттестации'
URL = source_fixture.PDF_URL
MARKER = '[Отправлен публичный документ: ' + TITLE + '; источник ' + URL + ']'
VAGUE = 'Сколько по положению у меня срок для сдачи?'
SCREENSHOT = 'А можешь сказать, сколько по положению у меня срок для сдачи?'
CLARIFY = 'Для сдачи академической задолженности'
QUESTION = 'Какой срок для ликвидации академической задолженности?'
COUNT = 'Сколько попыток при академической задолженности?'
FILE_REQUEST = 'Пришли также файл положения'
COUNT_AND_FILE = COUNT + ' ' + FILE_REQUEST
COUNT_FOLLOWUP = 'Так сколько попыток дают?'
CLAUSE = ('9.2. Обучающиеся, имеющие академическую задолженность, вправе пройти '
    'промежуточную аттестацию по соответствующей дисциплине как правило не более '
    'трех раз в течение девяти месяцев с момента образования академической '
    'задолженности в утвержденные даты, но не позднее итоговой аттестации. '
    'В указанный период не включаются время болезни и академический отпуск.')
EXCERPT = '[Страница 7]\n' + CLAUSE + '\n9.3. Другой полный пункт.'


def evidence(**changes):
    return replace(OfficialDocumentResult('found', title=TITLE, source_url=URL,
        data=b'%PDF-synthetic', filename='synthetic.pdf', mime_type='application/pdf',
        checked_at=1000, excerpt=EXCERPT, read_status='truncated'), **changes)


def history(*after, role='assistant', voice=False):
    return (MemoryEntry(1, 100, role, MARKER, voice),
            *(MemoryEntry(index + 2, index + 101, 'human', text) for index, text in enumerate(after)))


class FollowupSelectionTests(unittest.TestCase):
    def test_general_count_and_same_file_are_recognized_without_extending_authority(self):
        for texts in ([COUNT_AND_FILE], [COUNT, FILE_REQUEST], [FILE_REQUEST, COUNT],
                      [COUNT_AND_FILE.replace('задолженности','задолжности')],
                      [COUNT_AND_FILE, COUNT_FOLLOWUP], [COUNT, FILE_REQUEST, COUNT_FOLLOWUP],
                      [COUNT.rstrip('?') + ' и пришли положение']):
            self.assertTrue(debt_question_with_attachment(texts), texts)
        for texts in ([COUNT, 'Пришли положение преподавателю'], [COUNT, 'Не присылай положение'],
                      [COUNT, 'Пришли файл с ответами'], [COUNT, 'Пришли положение и реши задание'],
                      ['Сколько попыток у меня осталось для пересдачи?', FILE_REQUEST],
                      ['«' + COUNT_AND_FILE + '»'], [COUNT, FILE_REQUEST, 'Подтверди мой допуск']):
            self.assertIsNone(debt_question_with_attachment(texts), texts)

    def test_short_count_requires_same_recent_subject_and_respects_topic_changes(self):
        asked = MemoryEntry(1, 100, 'human', COUNT_AND_FILE)
        marker = MemoryEntry(2, 101, 'assistant', MARKER)
        entries = (asked, marker, MemoryEntry(3, 102, 'human', COUNT_FOLLOWUP))
        self.assertEqual(regulation_followup([COUNT_FOLLOWUP], entries).source_url, URL)
        for intervening in (MemoryEntry(3, 102, 'human', 'А как у тебя дела?'),
                            MemoryEntry(3, 102, 'owner', 'Теперь про водительский экзамен.'),
                            MemoryEntry(3, 102, 'human', COUNT, True)):
            self.assertIsNone(regulation_followup([COUNT_FOLLOWUP], (asked, marker, intervening)))
        self.assertIsNone(regulation_followup([COUNT_FOLLOWUP], (marker,)))
        self.assertIsNone(regulation_followup(['Сколько попыток у меня осталось?'], (asked,)))

    def test_vague_question_and_later_clarification_bind_same_retained_document(self):
        value = regulation_followup([VAGUE], history())
        self.assertEqual((value.question, value.source_url), (VAGUE, URL))
        value = regulation_followup([CLARIFY], history(VAGUE, CLARIFY))
        self.assertEqual(value.question, VAGUE + '\n\n' + CLARIFY)
        self.assertEqual(value.source_url, URL)
        self.assertIsNone(regulation_followup([CLARIFY], history(CLARIFY)))
        value = regulation_followup([CLARIFY], history(SCREENSHOT, CLARIFY))
        self.assertEqual(value.question, SCREENSHOT + '\n\n' + CLARIFY)

    def test_human_voice_summary_and_expired_tail_markers_do_not_bind(self):
        for entries in (history(role='human'), history(voice=True), (),
                        history() + tuple(MemoryEntry(i+2, i+200, 'assistant', 'Other') for i in range(12))):
            with self.subTest(entries=entries):
                self.assertIsNone(regulation_followup([VAGUE], entries))

    def test_unrelated_topic_action_quote_and_foreign_source_fail_closed(self):
        for text in ('Отправь маме документ', 'Он сказал: какой срок по положению?',
                     '«Какой срок по положению?»', 'Какой срок и напиши преподавателю?',
                     'Какой срок для задания?', 'Какой срок https://example.com/',
                     'Какие сроки стипендии?'):
            with self.subTest(text=text): self.assertIsNone(regulation_followup([text], history()))
        self.assertIsNone(regulation_followup([VAGUE], history('Как погода?')))
        self.assertIsNone(regulation_followup([VAGUE], history('Какие сроки стипендии?')))
        forged = (MemoryEntry(1, 100, 'assistant', MARKER.replace('www.sechenov.ru', 'other.example')),)
        self.assertIsNone(regulation_followup([VAGUE], forged))

    def test_new_explicit_attachment_request_is_not_consumed_as_followup(self):
        self.assertIsNone(regulation_followup(['Пришли положение о пересдачах'], history()))


class DeadlineEvidenceTests(unittest.TestCase):
    def test_general_period_is_quoted_in_full_with_exceptions_and_actual_number(self):
        for question in (QUESTION, VAGUE + '\n\n' + CLARIFY, SCREENSHOT + '\n\n' + CLARIFY):
            self.assertTrue(debt_deadline_information_request(question))
            result = debt_deadline_information_reply(question, evidence(), now=1001)
            self.assertIn(CLAUSE, result)
            self.assertIn('девяти месяцев', result)
            self.assertIn('пункт 9.2, страница PDF 7', result)
            self.assertIn('Личную дату окончания срока', result)
            self.assertNotIn('шести месяцев', result)
            self.assertLessEqual(len(result.encode('utf-16-le')) // 2, 3400)
        split = evidence(excerpt=EXCERPT.replace('образования академической', 'образования академическо й'))
        self.assertIn('девяти месяцев', debt_deadline_information_reply(QUESTION, split, now=1001))

    def test_personal_due_date_claims_compound_actions_and_ambiguity_are_not_approved(self):
        for question in (VAGUE, 'Сколько срока у меня осталось для пересдачи?',
            'Рассчитай срок академической задолженности с 1 сентября',
            'Какой срок академической задолженности и сколько попыток?',
            'Какой срок академической задолженности и напиши преподавателю?',
            'Какой срок академической задолженности и могут ли меня отчислить?'):
            with self.subTest(question=question):
                self.assertFalse(debt_deadline_information_request(question))
                self.assertIsNone(debt_deadline_information_reply(question, evidence(), now=1001))

    def test_clipped_clause_missing_exceptions_conflicts_and_unreadable_do_not_guess(self):
        for doc in (evidence(excerpt='[Страница 7]\n' + CLAUSE),
            evidence(excerpt=EXCERPT.replace('академический отпуск.', 'академический отпуск…')),
            evidence(excerpt=EXCERPT.replace('В указанный период не включаются время болезни и академический отпуск.', '')),
            evidence(excerpt=EXCERPT + '\n' + EXCERPT.replace('девяти', 'пяти')),
            evidence(read_status='rejected'), evidence(excerpt='')):
            with self.subTest(doc=doc):
                result = debt_deadline_information_reply(QUESTION, doc, now=1001)
                self.assertIn('не удалось надёжно', result)
                self.assertNotIn('девяти месяцев', result)
        self.assertIsNone(debt_deadline_information_reply(QUESTION, evidence(), now=1121))


class FollowupResolverTests(unittest.IsolatedAsyncioTestCase):
    async def test_refetches_fixed_index_exact_old_url_and_fresh_relevant_excerpt(self):
        source = NS(fetch=AsyncMock(side_effect=[source_fixture.index(), source_fixture.document()]))
        with patch('official_documents.abuse_limits.admit_work'), patch('official_documents.read_document',
                AsyncMock(return_value={'status':'truncated','text':EXCERPT})) as reader:
            result = await OfficialDocumentResolver(source).resolve(VAGUE + '\n\n' + CLARIFY,
                source_url=URL, scope=source_fixture.SCOPE)
        self.assertEqual(result.excerpt, EXCERPT)
        self.assertEqual([call.args[0] for call in source.fetch.await_args_list], [source_fixture.INDEX_URL, URL])
        self.assertEqual(reader.await_args.kwargs['query_terms'], ('имеющие академическую', 'вправе пройти'))

    async def test_removed_or_changed_edition_never_uses_stale_bytes_or_other_pdf(self):
        source = NS(fetch=AsyncMock(return_value=source_fixture.index(
            source_fixture.link(url='/upload/iblock/abc/new-edition.pdf'))))
        with patch('official_documents.abuse_limits.admit_work'):
            result = await OfficialDocumentResolver(source).resolve(VAGUE, source_url=URL,
                scope=source_fixture.SCOPE)
        self.assertEqual(result.status, 'missing')
        self.assertFalse(result.data)
        self.assertEqual(source.fetch.await_count, 1)


class FollowupRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = runtime_fixture.OfficialDocumentRuntimeTests.asyncSetUp
    pending = runtime_fixture.OfficialDocumentRuntimeTests.pending
    prepared = runtime_fixture.OfficialDocumentRuntimeTests.prepared
    reply = runtime_fixture.OfficialDocumentRuntimeTests.reply
    statuses = runtime_fixture.OfficialDocumentRuntimeTests.statuses
    no_send = runtime_fixture.OfficialDocumentRuntimeTests.no_send

    async def test_requested_answer_and_pdf_land_as_one_message_then_answer_short_followup(self):
        self.state.pending.clear()
        self.pending(1, text=COUNT_AND_FILE)
        self.snapshot.key = DialogKey(101, 'connection-a', 202)
        asked = MemoryEntry(1, 1, 'human', COUNT_AND_FILE)
        self.snapshot.retained = (asked,)
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        self.bot.send_message.assert_not_awaited()
        caption = self.bot.send_document.await_args.kwargs['caption']
        self.assertIn('не более трех раз', caption.splitlines()[0])
        self.assertIn(CLAUSE, caption)
        self.assertIn(URL, caption)
        delivered = self.runtime.memory.remember.call_args.args[-1]
        self.assertEqual(delivered, MARKER + '\n\n' + caption)
        self.snapshot.retained += (MemoryEntry(2, 900, 'assistant', delivered),
                                   MemoryEntry(3, 2, 'human', COUNT_FOLLOWUP))
        self.pending(2, text=COUNT_FOLLOWUP)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        self.assertIn(CLAUSE, self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual(self.runtime._official_documents.resolve.await_args.kwargs['source_url'], URL)
        self.runtime._force_owner_draft.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()
        self.assertEqual(self.statuses(), ['sent','sent'])

    async def test_uncertain_previous_delivery_rechecks_catalog_for_answer_and_never_resends_file(self):
        self.followup(COUNT_FOLLOWUP)
        self.snapshot.retained = (MemoryEntry(1, 1, 'human', COUNT_AND_FILE),
                                  MemoryEntry(2, 2, 'human', COUNT_FOLLOWUP))
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()
        self.assertIn(CLAUSE, self.bot.send_message.await_args.kwargs['text'])
        self.assertIsNone(self.runtime._official_documents.resolve.await_args.kwargs['source_url'])
        self.pending(2, text=COUNT_FOLLOWUP)
        self.assertTrue(await self.reply())
        self.bot.send_message.assert_awaited_once()

    async def test_no_marker_and_unreadable_clause_do_not_claim_the_file_was_delivered(self):
        self.followup(COUNT_FOLLOWUP)
        self.snapshot.confirmed_name = 'Анастасия'
        self.snapshot.retained = (MemoryEntry(1, 1, 'human', COUNT_AND_FILE),)
        self.runtime._official_documents.resolve.return_value = evidence(
            checked_at=runtime_fixture.NOW, excerpt='', read_status='rejected')
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_not_awaited()
        answer = self.bot.send_message.await_args.kwargs['text'].casefold()
        self.assertIn('не удалось надёжно', answer)
        self.assertNotIn('прикреплен', answer)
        self.assertNotIn('не более', answer)

    async def test_positive_receipt_survives_revocation_without_restoring_old_memory(self):
        self.state.pending.clear()
        self.pending(1, text=COUNT_AND_FILE)
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        async def send(**kwargs):
            self.runtime.allowed = False
            return NS(message_id=900, caption=kwargs['caption'])
        self.bot.send_document.side_effect = send
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(), ['sent'])
        self.runtime.memory.remember.assert_not_called()
        self.bot.send_message.assert_not_awaited()

    async def test_long_grounded_caption_sends_complete_explanation_as_text(self):
        self.state.pending.clear()
        self.pending(1, text=COUNT_AND_FILE)
        self.snapshot.key = DialogKey(101, 'connection-a', 202)
        self.snapshot.retained = ()
        self.snapshot.confirmed_name = 'Александра'
        self.runtime._signature_hidden = lambda *args: False
        long_clause = CLAUSE + ' Эта дополнительная строка — синтетическое условие.' * 12
        self.runtime._official_documents.resolve.return_value = evidence(
            checked_at=runtime_fixture.NOW, excerpt=EXCERPT.replace(CLAUSE, long_clause))
        self.assertTrue(await self.reply())
        self.assertLessEqual(len(self.bot.send_document.await_args.kwargs['caption'].encode('utf-16-le')) // 2, 1024)
        self.assertIn('как правило не более трех раз', self.bot.send_document.await_args.kwargs['caption'])
        self.assertIn('9.2', self.bot.send_document.await_args.kwargs['caption'])
        answer = self.bot.send_message.await_args.kwargs['text']
        self.assertIn(long_clause, answer)
        self.assertIn(URL, answer)
        self.assertTrue(answer.startswith('Александра, '))
        self.assertEqual(answer.count('— AI помощник Виктора'), 1)
        self.runtime._await_analysis.assert_not_awaited()

    async def test_uncertain_full_answer_never_replayed(self):
        self.state.pending.clear()
        self.pending(1, text=COUNT_AND_FILE)
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        self.bot.send_document.side_effect = TimeoutError()
        self.assertTrue(await self.reply())
        self.assertEqual(self.statuses(), ['uncertain'])
        self.pending(1, text=COUNT_AND_FILE)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        self.runtime.memory.remember.assert_not_called()

    async def test_only_file_confirmed_sends_missing_answer_once_without_reupload(self):
        self.state.pending.clear()
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        for i, caption in enumerate((None, 'Только служебное описание документа'), 1):
            with self.subTest(caption=caption):
                self.bot.send_document.side_effect = None
                self.bot.send_document.return_value = NS(message_id=900, caption=caption)
                self.bot.send_document.reset_mock()
                self.bot.send_message.reset_mock()
                self.runtime.memory.remember.reset_mock()
                self.pending(i, text=COUNT_AND_FILE)
                self.assertTrue(await self.reply())
                file_note, text_note = [call.args[-1] for call in self.runtime.memory.remember.call_args_list]
                self.assertEqual(file_note, MARKER)
                self.assertIn(CLAUSE, text_note)
                self.assertEqual(text_note, self.bot.send_message.await_args.kwargs['text'])
                self.pending(i, text=COUNT_AND_FILE)
                self.assertTrue(await self.reply())
                self.bot.send_document.assert_awaited_once()
                self.bot.send_message.assert_awaited_once()

    async def test_polite_file_request_puts_rule_in_pdf_caption_without_a_second_message(self):
        self.state.pending.clear()
        self.pending(1, text='Сколько попыток дают при академической задолженности? '
                             'Можете прислать файл положения также?')
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_awaited_once()
        self.assertIn('не более трех раз', self.bot.send_document.await_args.kwargs['caption'])
        self.assertEqual(self.statuses(), ['sent'])
        self.bot.send_message.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()

    async def test_no_fallback_to_text_when_permission_withdrawn_after_receipt(self):
        self.state.pending.clear()
        self.pending(1, text=COUNT_AND_FILE)
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)
        async def missing_caption(**kwargs):
            self.runtime.allowed = False
            return NS(message_id=900, caption=None)
        self.bot.send_document.side_effect = missing_caption
        self.assertTrue(await self.reply())
        self.bot.send_message.assert_not_awaited()
        self.runtime.memory.remember.assert_not_called()

    def followup(self, text=CLARIFY):
        self.state.pending.clear()
        self.pending(2, text=text)
        self.snapshot.key = DialogKey(101, 'connection-a', 202)
        self.snapshot.retained = history(VAGUE, text)
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW)

    async def test_actual_clarification_reextracts_and_answers_without_resending_file_or_ai(self):
        self.followup()
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_not_awaited()
        self.runtime._await_analysis.assert_not_awaited()
        self.assertIn(CLAUSE, self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual(self.runtime._official_documents.resolve.await_args.kwargs['source_url'], URL)
        self.assertEqual(self.statuses(), ['sent'])

    async def test_first_source_answer_uses_only_configured_name(self):
        self.followup()
        self.snapshot.confirmed_name='Анастасия'
        self.assertTrue(await self.reply())
        self.assertTrue(self.bot.send_message.await_args.kwargs['text'].startswith('Анастасия, '))
        self.runtime._await_analysis.assert_not_awaited()

    async def test_source_followup_does_not_repeat_name_after_actual_text_answer(self):
        self.followup()
        self.snapshot.confirmed_name='Анастасия'
        self.snapshot.retained+=(MemoryEntry(10,999,'assistant','Анастасия, вот пояснение'),)
        self.assertTrue(await self.reply())
        self.assertFalse(self.bot.send_message.await_args.kwargs['text'].startswith('Анастасия, '))

    async def test_foreign_snapshot_owner_connection_chat_cannot_supply_marker(self):
        self.followup(VAGUE)
        for key in (DialogKey(303, 'connection-a', 202), DialogKey(101, 'other', 202),
                    DialogKey(101, 'connection-a', 404)):
            self.snapshot.key = key
            with self.subTest(key=key): self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited()
        self.no_send()

    async def test_privacy_history_fence_excludes_pre_clear_document_marker(self):
        self.followup(VAGUE)
        self.runtime.privacy.managed = True
        self.runtime.privacy.history_after_sequence = 1
        self.assertFalse(await self.reply())
        self.runtime._official_documents.resolve.assert_not_awaited()
        self.no_send()

    async def test_cleared_memory_and_revoked_policy_during_refresh_prevent_any_reply(self):
        self.followup()
        async def fetch(*args, **kwargs):
            self.runtime.memory.is_current.return_value = False
            return evidence(checked_at=runtime_fixture.NOW)
        self.runtime._official_documents.resolve.side_effect = fetch
        self.assertTrue(await self.reply())
        self.no_send()
        self.assertEqual(self.statuses(), ['cancelled'])

    async def test_freshness_expiry_and_unreadable_file_never_invent_period(self):
        self.followup()
        self.runtime._official_documents.resolve.return_value = evidence(checked_at=runtime_fixture.NOW - 121)
        self.assertTrue(await self.reply())
        self.no_send()

    async def test_applicability_model_draft_guard_remains_in_force(self):
        self.followup('Как по положению подтверждается допуск к экзамену?')
        self.runtime._await_analysis.return_value = self.prepared(draft=True, verification=True)
        self.assertTrue(await self.reply())
        self.bot.send_document.assert_not_awaited()
        self.runtime._show_personal_draft.assert_awaited_once()
        self.assertIn('требует дополнительной проверки', self.bot.send_message.await_args.kwargs['text'])


if __name__ == '__main__': unittest.main()
