"""Deterministic human/topic blocks and lossless fallback; synthetic input only."""
from html import escape
import unittest

from analysis_notifications import summary_parts
from summary_synthesis import SummaryTopic
from test_analysis_notifications import parsed, field_text
from test_summary_synthesis import row


class SummaryLayoutTests(unittest.TestCase):
    def test_fallback_keeps_one_human_block_with_separate_records_and_all_details(self):
        rows = [row(1, text='Встреча завтра?', summary='Вопрос о встрече',
                    action_required=1, action='Подтвердить встречу',
                    event_detected=1, event_date='2026-09-14', event_time='18:30', location='Дом 8'),
                row(2, sender=303, text='Другой человек'),
                row(3, text='А счёт на 750 рублей оплачен?', summary='Вопрос об оплате')]
        parts = summary_parts(rows)
        visible = '\n'.join(parsed(part)[1] for part in parts)
        markup = '\n'.join(parts)
        self.assertEqual(markup.count('<b>Sender 202</b>'), 1)
        self.assertEqual(markup.count('<b>Sender 303</b>'), 1)
        self.assertLess(visible.index('А счёт'), visible.index('Другой человек'))
        self.assertIn('Отдельное сообщение 1', visible)
        self.assertIn('Отдельное сообщение 3', visible)
        for value in ('Встреча завтра?', 'Вопрос о встрече', '750 рублей', 'Подтвердить встречу',
                      '2026-09-14', '18:30', 'Дом 8'):
            self.assertIn(value, visible)

    def test_different_topics_remain_numbered_inside_the_same_human_block(self):
        rows = [row(1), row(2, sender=303), row(3), row(4)]
        topics = (SummaryTopic((4,), 'Счёт', '750 рублей; оплаты не подтвердили.'),
                  SummaryTopic((3, 1), 'Встреча', 'Встречу предложили на 18:30. Ответа пока нет.'))
        parts = summary_parts(rows, topics)
        visible = '\n'.join(parsed(part)[1] for part in parts)
        self.assertEqual('\n'.join(parts).count('<b>Sender 202</b>'), 1)
        self.assertLess(visible.index('Тема 1:\nВстреча'), visible.index('Тема 2:\nСчёт'))
        self.assertEqual(visible.count('750 рублей'), 1)

    def test_each_page_repeats_identity_only_once_and_preserves_long_fields(self):
        body, action = ('🙂<&> дата 14.09? ' * 500), ('Проверить условие & ' * 350)
        rows = [row(1, text=body, action_required=1, action=action), row(2, text='Короткое уточнение')]
        parts = summary_parts(rows)
        self.assertGreater(len(parts), 3)
        for part in parts:
            parsed(part)
            self.assertEqual(part.count('<b>Sender 202</b>'), 1)
        fields = field_text(parts, ['Суть', 'Действие'])
        self.assertEqual(fields['Суть'], body + 'Короткое уточнение')
        self.assertEqual(fields['Действие'], action)

    def test_events_keep_source_association_and_archival_timestamp_is_not_an_event(self):
        rows = [row(1, text='Первая встреча', event_detected=1, event_date='2026-09-14', event_time='09:00',
                    received_at='2026-09-13T20:01:00'),
                row(2, text='Вторая встреча', event_detected=1, event_date='2026-09-15', event_time='11:00',
                    received_at='2026-09-13T20:02:00')]
        parts = summary_parts(rows, (SummaryTopic((2, 1), 'Две встречи', 'Два разных предложения.'),))
        visible = '\n'.join(parsed(part)[1] for part in parts)
        self.assertIn('Время записи в архив:', visible)
        self.assertIn('Событие из сообщения:\n1\n\nДата:\n2026-09-14\n\nВремя:\n09:00', visible)
        self.assertIn('Событие из сообщения:\n2\n\nДата:\n2026-09-15\n\nВремя:\n11:00', visible)

    def test_malformed_partition_falls_back_without_losing_rows_or_trusting_model_identity(self):
        rows = [row(1, text='First'), row(2, text='Second'), row(3, sender=303, text='Third')]
        for bad in ((SummaryTopic((1, 99), 'Invalid', 'Do not render'),),
                    (SummaryTopic((1, 3), 'Invalid', 'Do not render'),),
                    (SummaryTopic((1, 2), 'Invalid', 'Do not render'), SummaryTopic((2,), 'Invalid', 'Duplicate'))):
            visible = '\n'.join(parsed(part)[1] for part in summary_parts(rows, bad))
            self.assertNotIn('Do not render', visible)
            for value in ('First', 'Second', 'Third'):
                self.assertEqual(visible.count(value), 1)

    def test_deleted_and_different_connections_keep_explicit_boundaries(self):
        rows = [row(1, text='Deleted text', deleted=1), row(2, text='Current text'),
                row(3, connection='connection-b', text='Other connection')]
        markup = '\n'.join(summary_parts(rows))
        visible = '\n'.join(parsed(part)[1] for part in summary_parts(rows))
        self.assertEqual(markup.count('<b>Sender 202</b>'), 2)
        self.assertIn('Отдельное сообщение 1 [УДАЛЕНО]', visible)
        self.assertIn('Раздел диалога: 1', visible)
        self.assertIn('Раздел диалога: 2', visible)
        self.assertLess(visible.index('Current text'), visible.index('Other connection'))

    def test_unknown_text_is_escaped_and_never_used_as_a_markup_heading(self):
        text = '<a href="https://example.test/">Данные & вопрос?</a>'
        part = summary_parts([row(1, text=text)])[0]
        parsed(part)
        self.assertIn(escape(text), part)
        self.assertNotIn('<a ', part)


if __name__ == '__main__':
    unittest.main()
