import tempfile
from pathlib import Path
from types import SimpleNamespace as S
import unittest
from unittest.mock import patch
import storage
from usage_meter import record_usage, usage_summary


class UsageTests(unittest.TestCase):
    def test_records_aggregate_no_chat_data_and_estimates_both_models(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(storage,'DB_PATH',Path(folder)/'usage.sqlite'):
            storage.initialize_storage()
            usage=S(input_tokens=3000, output_tokens=300, input_tokens_details=S(cached_tokens=1000))
            record_usage('gpt-5.6-luna',usage)
            record_usage('gpt-5.6-sol',usage)
            summary=usage_summary()
            self.assertEqual(summary['calls'],2)
            self.assertAlmostEqual(summary['estimated_usd'],.01518)
            record_usage('arbitrary-private-string',usage)
            record_usage('gpt-5.6-luna',S(input_tokens='secret'))
            self.assertEqual(usage_summary()['calls'],2)
