"""Shared admission across distinct provider adapters, with synthetic clients only."""
import asyncio
from contextlib import closing
import sqlite3
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import abuse_limits
from mail_summary import OpenAIMailSummary, PreparedMailSummary
from owner_response_fixtures import completed_response
from owner_tasks import AsyncOwnerResponse, select_model
from voice_pipeline import OpenAITranscription
import summary_synthesis
import xai_runtime
import test_miniapp_service as fixture


class ProviderCoverageTests(unittest.IsolatedAsyncioTestCase):
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action

    def setUp(self):
        fixture.MiniAppServiceTests.setUp(self)
        self.limits = abuse_limits.AbuseLimits(self.path, clock=lambda: 1791374400)
        runtime = patch.object(abuse_limits, '_runtime', self.limits)
        runtime.start(); self.addCleanup(runtime.stop)
        self.provider = Mock()
        self.provider.with_options.return_value = self.provider
        self.provider.responses.create = AsyncMock(return_value=completed_response('Synthetic answer.'))
        self.provider.responses.parse = AsyncMock(return_value=SimpleNamespace(status='completed', output_parsed='Synthetic summary.'))
        self.provider.audio.transcriptions.create = AsyncMock(return_value=SimpleNamespace(text='Synthetic speech.'))
        self.provider.close = AsyncMock()
        factory = patch('owner_api.create_client', return_value=self.provider)
        factory.start(); self.addCleanup(factory.stop)

    def paid_kinds(self):
        with closing(sqlite3.connect(self.path)) as db:
            return [row[0] for row in db.execute("SELECT kind FROM abuse_events WHERE category='owner_paid'")]

    def exhaust(self):
        for index in range(6):
            abuse_limits.admit_provider('synthetic', 'gpt-5.6-luna', str(index))

    async def test_miniapp_ask_cannot_bypass_existing_owner_provider_quota(self):
        self.exhaust()
        with self.assertRaises(abuse_limits.AbuseRejected) as error:
            await self.action('ask', {'text': 'Synthetic question.', 'model': 'luna'})
        self.assertEqual(error.exception.reason, 'abuse_rate_limit')
        self.provider.responses.create.assert_not_awaited()
        self.provider.close.assert_awaited_once()

    async def test_distinct_paid_features_share_one_owner_quota(self):
        adapter = AsyncOwnerResponse(self.provider, self.policy)
        text = 'Synthetic owner task.'
        await adapter(select_model(text, self.policy), text)
        await OpenAIMailSummary()(PreparedMailSummary('Synthetic email.', 'synthetic-fingerprint', False))
        limits = SimpleNamespace(total_timeout_seconds=30, timeout_seconds=30, max_output_tokens=1024)
        fake_ai = SimpleNamespace(AnalysisLimits=SimpleNamespace(from_environment=lambda: limits))
        with patch.dict(sys.modules, {'ai': fake_ai}), patch.object(summary_synthesis, '_summary_client', self.provider):
            await summary_synthesis._request('Synthetic report payload.', deadline=asyncio.get_running_loop().time() + 30)
        await OpenAITranscription(self.provider)(b'synthetic-audio',
            SimpleNamespace(filename='synthetic.wav', content_type='audio/wav'))
        with patch.object(xai_runtime, '_client', self.provider), \
             patch.object(xai_runtime, '_credential', return_value='synthetic-offline-placeholder'):
            await xai_runtime.analyze_grok(payload='Synthetic dialogue.', instructions='Synthetic instructions.',
                text_format=summary_synthesis.SummaryResult, limits=limits)
        await self.service.analyze_file_text(self.identity, {'filename': 'Synthetic.txt'},
            'Synthetic file excerpt.', 'Synthetic question.', source_current=lambda: True)
        self.assertEqual(set(self.paid_kinds()),
            {'owner_task', 'mail_summary', 'summary', 'transcription', 'grok', 'file_analysis'})
        self.assertEqual(len(self.paid_kinds()), 6)
        before = self.provider.responses.create.await_count
        with self.assertRaises(abuse_limits.AbuseRejected):
            await self.action('ask', {'text': 'Synthetic seventh request.', 'model': 'sol'})
        self.assertEqual(self.provider.responses.create.await_count, before)

    async def test_miniapp_ask_success_records_admission_and_standard_tier(self):
        await self.action('ask', {'text': 'Synthetic miniapp request.', 'model': 'luna'})
        self.assertEqual(len(self.paid_kinds()), 1)
        self.assertEqual(self.provider.responses.create.await_args.kwargs['service_tier'], 'default')
        self.provider.responses.create.assert_awaited_once()


if __name__ == '__main__':
    unittest.main()
