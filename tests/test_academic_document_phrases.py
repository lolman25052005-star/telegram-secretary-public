import unittest
from official_documents import debt_question_with_attachment, is_regulation_request


class AcademicDocumentPhraseTests(unittest.TestCase):
    def test_N16_public_document_requests(self):
        for query in ('Скинь пж положение о пересдачах','Есть документ про стипендию?',
                      'Пришли устав университета'):
            with self.subTest(query=query):self.assertTrue(is_regulation_request(query))

    def test_N16_boundaries_still_reject_quotes_private_and_other_recipient(self):
        for query in ('Пришли ему устав университета','Она сказала: скинь пж положение о пересдачах',
                      'Есть документ с моим диагнозом?', 'Не присылай положение о пересдачах'):
            with self.subTest(query=query):self.assertFalse(is_regulation_request(query))

    def test_general_count_and_polite_request_for_the_same_file(self):
        count = 'Сколько попыток при академической задолженности на сдачу?'
        for texts in (
                [count + ' Можешь прислать файл положения также?'],
                ['Привет! ' + count + ' Можешь, пожалуйста, прислать мне файл положения?'],
                ['Добрый день!', count, 'Не могли бы вы также приложить само положение?'],
                ['Здравствуйте! Пришлите мне, пожалуйста, файл этого положения.', count],
                [count, 'Также можешь прикрепить файл?'],
                [count, 'И пришлёшь положение тоже?']):
            with self.subTest(texts=texts):
                self.assertEqual(debt_question_with_attachment(texts), count)

    def test_unpunctuated_pair_keeps_both_clauses(self):
        count = 'Сколько попыток при академической задолженности'
        for phrase in (count + ', можешь прислать файл положения также?',
                       count + ' и пришли также положение',
                       'Пришли также положение, ' + count,
                       'Пришли файл и ' + count):
            with self.subTest(phrase=phrase):
                self.assertEqual(debt_question_with_attachment([phrase]), count)

    def test_count_with_other_recipient_source_or_task_is_not_a_paired_request(self):
        count = 'Сколько попыток при академической задолженности на сдачу?'
        for phrase in (
                count + ' Можешь прислать файл положения преподавателю также?',
                count + ' Можешь прислать файл положения с моего Google Диска?',
                count + ' Можешь прислать файл из другого диалога?',
                count + ' Можешь не присылать файл положения?',
                count + ' Можешь прислать файл положения и напиши преподавателю?',
                count + ' Можешь прислать файл положения? А когда экзамен?',
                'Сколько у меня осталось попыток при академической задолженности? Пришли также файл.',
                'Не говори, сколько попыток при академической задолженности и пришли также файл.',
                'Он сказал: «' + count + ' Можешь прислать файл положения также?»'):
            with self.subTest(phrase=phrase):
                self.assertIsNone(debt_question_with_attachment([phrase]))


if __name__=='__main__':unittest.main()
