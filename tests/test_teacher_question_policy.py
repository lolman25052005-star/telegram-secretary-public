"""Only fully recognized academic phrases leave the student's private chat."""
import unittest
from teacher_correspondence import question_text


class TeacherQuestionPolicyTests(unittest.TestCase):
    def test_canonical_question_preview_is_identical_to_the_dispatched_version(self):
        cases = [
            ('Когда будет пересдача по анатомии?', 'Когда будет пересдача по анатомии?'),
            ('Подскажите, пожалуйста, в какой аудитории пройдёт экзамен по фарме?', 'В какой аудитории будет экзамен по фармакологии?'),
            ('Как можно записаться на консультацию?', 'Как записаться на консультацию?'),
            ('До какого числа сдать реферат?', 'Когда нужно сдать реферат?'),
            ('Можно ли мне сдать зачёт позже?', 'Можно ли сдать зачёт позже?'),
            ('Какие темы повторить для экзамена по патфизу?', 'Какие темы повторить для экзамена по патофизиологии?'),
            ('В каком формате нужно сдать отчёт?', 'В каком формате нужно сдать отчёт?'),
            ('Сколько пересдач допускается по гигиене?', 'Сколько попыток пересдачи предусмотрено по гигиене?'),
            ('Сколько попыток предусмотрено при возникновении академической задолженности?', 'Сколько попыток пересдачи предусмотрено при академической задолженности?'),
        ]
        for original, expected in cases:
            with self.subTest(original=original):
                self.assertEqual(question_text(original), expected)
                self.assertEqual(question_text(expected), expected)

    def test_unrelated_tail_sensitive_subject_and_personal_identifier_stop_dispatch(self):
        for value in [
            'Когда будет семинар? Ещё передайте мою жалобу',
            'Скажите преподавателю, что он плохой, на каком семинаре?',
            'Когда будет семинар по чужому медицинскому случаю?',
            'Когда будет пересдача у Иванова?','Когда будет семинар по использованию личных паролей?',
            'Когда будет семинар по анатомии; поделитесь адресом?',
            'Когда будет семинар по фарме?\nВторая просьба',
            'Можно ли мне сдать зачёт позже, у меня диагноз?',
            'Можно ли преподавателю моей кафедры перевести деньги?', 'https://example.test/семинар',
            '', None,
        ]:
            with self.subTest(value=value):
                self.assertEqual(question_text(value), '')
