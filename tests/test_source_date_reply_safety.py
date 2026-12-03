"""Publication attribution is not an owner promise; other commitments remain."""
import unittest
from reply_safety import requires_owner_commitment
from academic_conversation import attribute_report_dates


class SourceDateSafetyTests(unittest.TestCase):
    def test_only_returned_citation_dates_are_expanded(self):
        dates=('2026-10-14','2026-10-18')
        reply='— 14.10: на вопрос о халате ответили утвердительно; 18.10 про то же писали снова'
        self.assertFalse(requires_owner_commitment(attribute_report_dates(reply, dates)))
        for text in (reply+'\n— 15.10: про халат писали другое', reply+'\nВиктор будет на встрече',
                     reply+'; в 18:30 в кафе', '— 14.10: встречаемся', reply+'\nОплата 500 рублей'):
            with self.subTest(text=text):
                self.assertTrue(requires_owner_commitment(attribute_report_dates(text,dates)))
        self.assertEqual(attribute_report_dates(reply,()),reply)

    def test_attributed_publication_date_is_informational(self):
        for date in ('13 октября', '13 октября 2026', '13.10.2026', '2026-10-13'):
            with self.subTest(date=date):
                self.assertFalse(requires_owner_commitment(
                    'В сообщении Старостата от ' + date + ' указано: справку передают в учебную часть.'))

    def test_named_chat_before_a_verified_date_and_past_reporting_verb(self):
        dates=('2026-10-12',)
        for source in ('В чате «Учебный совет»','В группе „Учебный совет“','В канале "Учебные новости"',
                       'В чате старостата','В учебном совете','В «Учебном совете»'):
            for date in ('12.10.2026','12/10','12-10-2026','2026-10-12','12 октября','12 октября 2026 года'):
                text=f'{source} {date} писали, что на консультацию приносили зачётку'
                attributed=attribute_report_dates(text,dates)
                self.assertIn('в сообщении от '+date,attributed)
                self.assertFalse(requires_owner_commitment(attributed))
        for text in ('В чате «Учебный совет» 13.10.2026 писали о занятиях',
                     'В чате «Учебный совет» 12.10.2026 встречаемся',
                     'В чате «Учебный совет» 12.10.2026 писали об этом. Я приду завтра в 10:00'):
            self.assertTrue(requires_owner_commitment(attribute_report_dates(text,dates)))

    def test_attribution_cannot_hide_owner_actions_other_dates_or_money(self):
        prefix = 'В сообщении Старостата от 13 октября указано: '
        for tail in ('я приду.', 'Виктор будет на встрече.', 'хорошо, завтра в 10:00.',
                     'оплата 500 рублей.', 'встречаемся.', 'сделаю задание.'):
            with self.subTest(tail=tail):
                self.assertTrue(requires_owner_commitment(prefix + tail))
        self.assertTrue(requires_owner_commitment('Хорошо, 13 октября в кафе.'))


if __name__ == '__main__':
    unittest.main()
