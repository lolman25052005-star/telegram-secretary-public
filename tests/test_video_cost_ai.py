"""Real durable cost ledger + Responses SDK; synthetic HTTP, no provider calls."""
import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx2
from openai import AsyncOpenAI, OpenAI

import abuse_limits
from dialog_request import DialogRequest
from video_frames import VideoFrame
import test_ai_deadline as fixture
from test_model_context_contract import response_body
from test_personalization_budget_wire import policy_data


class VideoCostAITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await fixture.AIDeadlineTests.asyncSetUp(self)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = str(Path(temp.name) / 'synthetic.sqlite')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.ledger = abuse_limits.AbuseLimits(self.path, clock=lambda: 1791374400)
        runtime = patch.object(abuse_limits, '_runtime', self.ledger)
        runtime.start(); self.addCleanup(runtime.stop)
        source = abuse_limits.RequestScope(101, 'synthetic-connection', 202, '50')
        self.video = self.ledger.begin_video(source, 'synthetic-video')
        self.bound = abuse_limits.RequestScope(101, 'synthetic-connection', 202, '50', (self.video,))
        self.calls = []

    def sql(self, statement, arguments=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(statement, arguments).fetchall()

    def amount(self):
        return self.sql('SELECT reserved_micro_usd FROM abuse_videos WHERE video_id=?', (self.video,))[0][0]

    def scope(self):
        return abuse_limits.bind_scope(self.bound)

    def wire(self, *, tokens=100, failure=False, on_count=None):
        def handler(request):
            body = json.loads(request.content)
            self.calls.append((request, body, self.amount()))
            if request.url.path.endswith('/input_tokens'):
                if on_count is not None:
                    on_count()
                return httpx2.Response(200, json={'object': 'response.input_tokens', 'input_tokens': tokens})
            if failure:
                return httpx2.Response(503, json={'error': {'message': 'PRIVATE synthetic detail', 'type': 'server_error'}})
            properties = body['text']['format']['schema']['properties']
            if 'description' in properties:
                result = dict(description='Synthetic frame observation.', text='Synthetic readable text.')
            else:
                result = dict(self.data)
                if 'dialog_summary' in properties:
                    result['dialog_summary'] = 'Synthetic dialogue summary.'
                if 'semantic_decision' in properties:
                    result['semantic_decision'] = dict(task='negotiate', action='ordinary_reply',
                        suggested_style='business', business_topic=True, serious_topic=False,
                        stop_requested=False, verification_required=False, verification='not_needed',
                        requires_owner_decision=False)
            return httpx2.Response(200, json=response_body(body['model'], json.dumps(result)))
        client = AsyncOpenAI(api_key='offline-synthetic-placeholder', base_url='https://example.invalid/v1',
            max_retries=4, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
        self.ai._business_client = client
        self.addAsyncCleanup(client.close)
        return handler

    def generations(self):
        return [(request, body, amount) for request, body, amount in self.calls
                if request.url.path.endswith('/responses')]

    def assert_matching_wire(self):
        for index, (request, body, _) in enumerate(self.calls):
            self.assertEqual(request.headers['x-stainless-retry-count'], '0')
            if not request.url.path.endswith('/responses'):
                continue
            self.assertEqual(body['service_tier'], 'default')
            prior = self.calls[index - 1][1]
            for key in ('model', 'instructions', 'input', 'reasoning', 'text', 'tools'):
                if key in body:
                    self.assertEqual(prior[key], body[key], key)

    async def test_asr_frames_and_reply_share_one_cap_with_exact_schema_wire(self):
        self.wire(tokens=1500)
        with self.scope():
            permit = abuse_limits.admit_provider('asr', 'gpt-4o-mini-transcribe-2025-12-15')
            abuse_limits.reserve_asr(permit)
            await self.ai.describe_video_frames(tuple(VideoFrame(float(i), b'synthetic-jpeg') for i in range(3)))
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic question about this video.', mode='sol'))
        self.assertEqual(self.amount(), 30000 + (1500 * 5 + 700 * 20) + (1500 * 5 + 1024 * 20))
        self.assertEqual([amount for _, _, amount in self.generations()], [51500, 79480])
        self.assert_matching_wire()
        frames = self.generations()[0][1]
        self.assertEqual(frames['max_output_tokens'], 700)
        self.assertEqual(frames['reasoning'], {'effort': 'low'})
        self.assertEqual([part['detail'] for part in frames['input'][0]['content'] if part['type'] == 'input_image'], ['low'] * 3)

    async def test_exact_twenty_cent_boundary_is_admitted(self):
        self.wire()
        self.sql('UPDATE abuse_videos SET reserved_micro_usd=?', (200000 - (100 * 5 + 1024 * 20),))
        with self.scope():
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(self.amount(), 200000)
        self.assertEqual(len(self.generations()), 1)

    async def test_one_microdollar_over_boundary_refuses_before_generation(self):
        self.wire()
        prior = 200001 - (100 * 5 + 1024 * 20)
        self.sql('UPDATE abuse_videos SET reserved_micro_usd=?', (prior,))
        with self.scope(), self.assertRaises(abuse_limits.AbuseRejected) as error:
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(error.exception.reason, 'video_budget_exceeded')
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.generations(), [])
        self.assertEqual(self.amount(), prior)

    async def test_auto_second_pass_keeps_scope_and_cumulative_cost(self):
        self.wire()
        with self.scope():
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic question.', mode='auto',
                personalization=json.dumps(policy_data())))
        self.assertEqual([body['model'] for _, body, _ in self.generations()], ['gpt-5.6-luna', 'gpt-5.6-sol'])
        self.assertEqual(self.amount(), 1254 + 20980)
        self.assert_matching_wire()

    async def test_denied_auto_escalation_never_returns_first_pass(self):
        self.wire()
        self.sql('UPDATE abuse_videos SET reserved_micro_usd=190000')
        with self.scope(), self.assertRaises(abuse_limits.AbuseRejected) as error:
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic question.', mode='auto',
                personalization=json.dumps(policy_data())))
        self.assertEqual(error.exception.reason, 'video_budget_exceeded')
        self.assertEqual([body['model'] for _, body, _ in self.generations()], ['gpt-5.6-luna'])
        self.assertEqual(self.amount(), 191254)

    async def test_explicit_luna_does_not_escalate_for_complex_semantics(self):
        self.wire()
        with self.scope():
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic question.', mode='luna',
                personalization=json.dumps(policy_data())))
        self.assertEqual([body['model'] for _, body, _ in self.generations()], ['gpt-5.6-luna'])
        self.assertEqual(self.amount(), 1254)

    async def test_unpriced_grok_refuses_without_any_provider_or_reroute(self):
        self.wire()
        with self.scope(), patch('xai_runtime.analyze_grok', new_callable=AsyncMock) as grok:
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic question.', grok_mode='aggressive'))
        self.assertEqual(error.exception.reason, 'video_cost_unavailable')
        grok.assert_not_awaited()
        self.assertEqual(self.calls, [])

    async def test_expired_rates_refuse_before_counts(self):
        self.wire()
        with self.scope(), patch.object(self.ledger, 'clock', return_value=abuse_limits.PRICE_VALID_UNTIL):
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(error.exception.reason, 'video_cost_unavailable')
        self.assertEqual(self.calls, [])

    async def test_invalid_count_stops_generation_and_hides_provider_detail(self):
        self.wire(tokens=True)
        with self.scope(), self.assertRaises(abuse_limits.AbuseRejected) as error:
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(error.exception.reason, 'video_cost_unavailable')
        self.assertEqual(self.generations(), [])
        self.assertEqual(self.amount(), 0)

    async def test_failure_keeps_reservation_and_duplicate_cannot_retry(self):
        self.wire(failure=True)
        with self.scope():
            with self.assertRaises(self.ai.AnalysisUnavailableError):
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(error.exception.reason, 'abuse_duplicate')
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.amount(), 20980)

    async def test_revoked_owner_during_count_blocks_generation(self):
        self.wire(on_count=lambda: self.sql("UPDATE settings SET value='999' WHERE key='owner_user_id'"))
        with self.scope(), self.assertRaises(abuse_limits.AbuseRejected) as error:
            await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='sol'))
        self.assertEqual(error.exception.reason, 'abuse_scope_invalid')
        self.assertEqual(self.generations(), [])
        self.assertEqual(self.amount(), 0)

    async def test_counter_rate_refusal_is_not_contextless_fallback(self):
        self.wire()
        original = abuse_limits.admit_provider
        def refuse(kind, model, fingerprint=''):
            if kind == 'token_count':
                raise abuse_limits.AbuseRejected('abuse_rate_limit')
            return original(kind, model, fingerprint)
        with self.scope(), patch.object(abuse_limits, 'admit_provider', side_effect=refuse):
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic.', summary='Keep this summary.', mode='sol'))
        self.assertEqual(error.exception.reason, 'abuse_rate_limit')
        self.assertEqual(self.calls, [])

    async def test_image_and_legacy_entrypoints_use_same_cost_guard(self):
        handler = self.wire()
        with self.scope():
            await self.ai.describe_image(b'synthetic-image')
            await self.ai.analyze_message_async('Synthetic async question.')
            with httpx2.Client(transport=httpx2.MockTransport(handler)) as transport:
                with OpenAI(api_key='offline-synthetic-placeholder', base_url='https://example.invalid/v1',
                            http_client=transport) as client, patch.object(self.ai, 'client', client):
                    self.ai.analyze_message('Synthetic sync question.')
        self.assertEqual(len(self.generations()), 3)
        self.assertEqual(self.amount(), 745 + 1254 + 1254)
        self.assert_matching_wire()

    async def test_late_count_cannot_reserve_or_generate_after_deadline(self):
        from memory_budget import reserve_generation_cost
        async def late(**_):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return SimpleNamespace(input_tokens=100)
        self.client.with_options.return_value.responses.input_tokens = SimpleNamespace(count=late)
        with self.scope():
            permit = abuse_limits.admit_provider('dialog', 'gpt-5.6-sol', 'Synthetic.')
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await reserve_generation_cost(self.client, permit,
                    dict(model='gpt-5.6-sol', input='Synthetic.', instructions='Synthetic.',
                         text_format=self.ai.DialogAnalysis, max_output_tokens=1024), seconds=.01)
        self.assertEqual(error.exception.reason, 'video_cost_unavailable')
        self.assertEqual(self.amount(), 0)

    async def test_exhausted_common_quota_blocks_every_owned_provider_entrypoint(self):
        self.wire()
        with self.scope():
            for index in range(6):
                abuse_limits.admit_provider('synthetic', 'gpt-5.6-luna', str(index))
            callbacks = [
                lambda: self.ai.analyze_dialog_async(DialogRequest('Synthetic.', mode='luna')),
                lambda: self.ai.analyze_message_async('Synthetic.'),
                lambda: self.ai.describe_image(b'synthetic-image'),
                lambda: self.ai.describe_video_frames((VideoFrame(0., b'synthetic-jpeg'),)),
            ]
            for callback in callbacks:
                with self.assertRaises(abuse_limits.AbuseRejected) as error:
                    await callback()
                self.assertEqual(error.exception.reason, 'abuse_rate_limit')
            with self.assertRaises(abuse_limits.AbuseRejected):
                self.ai.analyze_message('Synthetic.')
        self.assertEqual(self.calls, [])
        self.assertEqual(self.amount(), 0)

    async def test_nonvideo_dialogues_are_count_limited_without_extra_token_request(self):
        self.wire()
        scope = abuse_limits.RequestScope(101, 'synthetic-connection', 202, 'plain')
        with abuse_limits.bind_scope(scope):
            for index in range(6):
                await self.ai.analyze_dialog_async(DialogRequest(f'Synthetic question {index}.', mode='luna'))
            with self.assertRaises(abuse_limits.AbuseRejected) as error:
                await self.ai.analyze_dialog_async(DialogRequest('Synthetic seventh question.', mode='luna'))
        self.assertEqual(error.exception.reason, 'abuse_rate_limit')
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(len(self.generations()), 6)
        self.assertEqual(self.amount(), 0)


if __name__ == '__main__':
    unittest.main()
