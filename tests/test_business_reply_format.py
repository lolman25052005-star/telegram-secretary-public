"""Synthetic Telegram reply boundaries; no provider or network calls."""
import unittest
from test_business_runtime import runtime_module, analysis


class BusinessReplyFormatTests(unittest.TestCase):
    def test_astral_reply_cannot_exceed_telegram_limit_after_signature(self):
        # Python len permits this under the old 3500-character guard.
        value = runtime_module.safe_reply(analysis(suggested_reply='\U0001f600' * 2100))
        self.assertTrue(value is None)

    def test_malformed_unicode_rejected_before_transport(self):
        self.assertIsNone(runtime_module.safe_reply(analysis(suggested_reply='text\ud800')))

    def test_final_budget_includes_signature_exactly_once(self):
        footer = '\n\n' + runtime_module.SIGNATURE
        body = 'a' * (3500 - len(footer.encode('utf-16-le')) // 2)
        result = runtime_module.safe_reply(analysis(suggested_reply=body + footer))
        self.assertEqual(result, body + footer)
        self.assertEqual(len(result.encode('utf-16-le')) // 2, 3500)
        self.assertTrue(runtime_module.safe_reply(analysis(suggested_reply=body + 'a')) is None)

    def test_unscoped_owner_decision_keeps_neutral_reply_and_configured_footer(self):
        result = runtime_module.safe_reply(analysis(requires_owner_decision=True,
                                                   suggested_reply='Agree to a meeting'))
        self.assertEqual(result, runtime_module.OWNER_DECISION_REPLY + '\n\n' + runtime_module.SIGNATURE)
        self.assertNotIn('Я ИИ-помощник', result)

    def test_owner_disclosure_remains_when_footer_is_off(self):
        result = runtime_module.safe_reply(analysis(requires_owner_decision=True),stealth=True)
        self.assertEqual(result,runtime_module.OWNER_DECISION_REPLY)
        self.assertNotIn(runtime_module.SIGNATURE,result)


if __name__ == '__main__':
    unittest.main()
