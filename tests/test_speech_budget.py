from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from speech_budget import (MODEL_SUNSET, SpeechBudget, SpeechError, identity, money, quote)

NOW = datetime(2026, 10, 29, 22, tzinfo=timezone.utc).timestamp()


class SpeechBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'state.db'
        self.budget = SpeechBudget(self.path, monthly_limit_usd='20', now=lambda: NOW)

    def check_reason(self, reason, operation):
        with self.assertRaises(SpeechError) as caught:
            operation()
        self.assertEqual(reason, caught.exception.code)

    def test_utf8_reservation_bounds_unicode_and_never_stores_text(self):
        text = 'Привет 👋'
        attempt = self.budget.reserve(123, '42', text)
        self.assertEqual(attempt.debit_nano, len(text.encode()) * 30000)
        with closing(sqlite3.connect(self.path)) as db:
            columns = {row[1] for row in db.execute('PRAGMA table_info(speech_output_attempts)')}
            row = db.execute('SELECT text_sha256,state,model,voice FROM speech_output_attempts').fetchone()
        self.assertNotIn('text', columns)
        self.assertEqual(row, (quote(text)[0], 'reserved', 'tts-1-hd', 'nova'))

    def test_default_off_and_invalid_config(self):
        self.check_reason('speech_disabled', lambda: SpeechBudget(self.path, now=lambda: NOW).reserve(1, '1', 'Hello'))
        for invalid in ('nan', 'Infinity', '-1', '0.0000000001', 'word', True):
            with self.subTest(invalid=invalid):
                self.check_reason('speech_configuration', lambda: money(invalid))
        self.check_reason('speech_configuration', lambda: SpeechBudget(self.path, window_id='night'))
        self.check_reason('speech_configuration', lambda: SpeechBudget(self.path, window_limit_usd='5'))

    def test_no_retry_after_success_uncertainty_or_restart(self):
        first = self.budget.reserve(1, 'one', 'Hello')
        second = self.budget.reserve(1, 'two', 'World')
        self.budget.complete(first)
        self.budget.complete(first)
        self.budget.uncertain(second, reason='speech_timeout')
        restarted = SpeechBudget(self.path, monthly_limit_usd='20', now=lambda: NOW)
        for answer in ('one', 'two'):
            self.check_reason('speech_already_attempted', lambda: restarted.reserve(1, answer, 'changed text'))
        self.assertEqual(restarted.snapshot()['budget_debit_usd'], .0003)
        self.assertEqual(restarted.snapshot()['unresolved_attempts'], 1)

    def test_concurrent_instances_share_atomic_ceiling(self):
        budgets = [SpeechBudget(self.path, monthly_limit_usd='.00015', now=lambda: NOW) for _ in range(12)]
        self.budget.initialize()
        def attempt(i):
            try:
                budgets[i].reserve(1, str(i), 'Hello')
                return 'accepted'
            except SpeechError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt, range(12)))
        self.assertEqual(results.count('accepted'), 1)
        self.assertEqual(results.count('speech_monthly_limit'), 11)

    def test_concurrent_duplicate_creates_one_attempt(self):
        self.budget.initialize()
        def attempt(_):
            try:
                self.budget.reserve(1, 'same', 'Hello')
                return 'accepted'
            except SpeechError as error:
                return error.code
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(8)))
        self.assertEqual(results.count('accepted'), 1)
        self.assertEqual(results.count('speech_already_attempted'), 7)

    def test_uncertain_charge_carries_into_next_month(self):
        call = self.budget.reserve(1, 'one', 'Hello')
        self.budget.uncertain(call)
        future = datetime(2026, 11, 1, tzinfo=timezone.utc).timestamp()
        next_month = SpeechBudget(self.path, monthly_limit_usd='.00015', now=lambda: future)
        self.check_reason('speech_monthly_limit', lambda: next_month.reserve(1, 'two', 'x'))
        self.assertEqual(next_month.snapshot()['unresolved_attempts'], 1)

    def test_window_budget_additional_to_month_and_expires(self):
        clock = [NOW]
        budget = SpeechBudget(self.path, monthly_limit_usd='20', window_id='night-20261030',
            window_limit_usd='.00015', window_until='2026-10-30T09:00:00Z', now=lambda: clock[0])
        call = budget.reserve(1, 'one', 'Hello')
        budget.complete(call)
        self.check_reason('speech_window_limit', lambda: budget.reserve(1, 'two', 'x'))
        clock[0] = datetime(2026, 10, 30, 9, tzinfo=timezone.utc).timestamp()
        budget.reserve(1, 'two', 'x')
        self.assertFalse(budget.snapshot()['window_active'])

    def test_changed_monthly_limit_does_not_erase_debits(self):
        self.budget.reserve(1, 'one', 'Hello')
        smaller = SpeechBudget(self.path, monthly_limit_usd='.0001', now=lambda: NOW)
        self.check_reason('speech_monthly_limit', lambda: smaller.reserve(1, 'two', 'x'))

    def test_owner_is_part_of_attempt_identity(self):
        a = self.budget.reserve(1, 'one', 'Hello')
        b = self.budget.reserve(2, 'one', 'Hello')
        self.assertNotEqual(a.key, b.key)

    def test_expired_model_and_invalid_inputs_never_reserve(self):
        expired = SpeechBudget(self.path, monthly_limit_usd='20', now=lambda: MODEL_SUNSET)
        self.check_reason('speech_model_expired', lambda: expired.reserve(1, 'one', 'Hello'))
        for invalid in ('', '  ', 'x\x00', '\ud800', None):
            self.check_reason('speech_invalid', lambda: quote(invalid))
        self.check_reason('speech_text_limit', lambda: quote('x' * 1801))
        for owner, answer in ((True, 'a'), (0, 'a'), (1, '../x'), (1, ''), (1, 1)):
            self.check_reason('speech_invalid', lambda: identity(owner, answer))
        self.assertFalse(self.path.exists())

    def test_unknown_ledger_state_fails_closed(self):
        self.budget.reserve(1, 'one', 'Hello')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE speech_output_attempts SET state='unknown'")
        self.check_reason('speech_budget_unavailable', lambda: self.budget.reserve(1, 'two', 'Hello'))

    def test_unreadable_database_fails_closed(self):
        self.path.write_bytes(b'not a database')
        self.check_reason('speech_budget_unavailable', lambda: self.budget.reserve(1, 'one', 'Hello'))
        self.assertFalse(self.budget.snapshot()['available'])


if __name__ == '__main__':
    unittest.main()
