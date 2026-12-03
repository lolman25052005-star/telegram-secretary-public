import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
import httpx2
from test_personalization_budget_wire import PersonalizationBudgetWireTests as Fixture
from test_model_context_contract import response_body


class AutoSemanticTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=Fixture.asyncSetUp
    install_transport=Fixture.install_transport
    request=Fixture.request
    assert_full_context=Fixture.assert_full_context

    def wire(self, *, complex=True, fail_sol=False):
        calls=[]
        def handle(request):
            body=json.loads(request.content)
            if request.url.path.endswith('/input_tokens'):
                return httpx2.Response(200,json={'object':'response.input_tokens','input_tokens':100})
            calls.append(body)
            if fail_sol and body['model']=='gpt-5.6-sol':
                return httpx2.Response(503,json={'error':{'message':'synthetic','type':'server_error'}})
            result={**self.data,'dialog_summary':'Synthetic summary.','semantic_decision':{
                'task':'negotiate' if complex else 'information','action':'ordinary_reply',
                'suggested_style':'business','business_topic':True,'serious_topic':False,
                'stop_requested':False,'verification_required':False,'verification':'not_needed',
                'requires_owner_decision':False}}
            return httpx2.Response(200,json=response_body(body['model'],json.dumps(result)))
        self.install_transport(handle)
        return calls

    async def test_auto_complex_uses_one_stronger_pass_with_same_allowed_facts(self):
        calls=self.wire()
        await self.ai.analyze_dialog_async(self.request(mode='auto'))
        self.assertEqual([c['model'] for c in calls],['gpt-5.6-luna','gpt-5.6-sol'])
        for body in calls:self.assert_full_context(body)

    async def test_explicit_luna_and_ordinary_auto_never_escalate(self):
        for mode,complex in [('luna',True),('auto',False)]:
            calls=self.wire(complex=complex)
            await self.ai.analyze_dialog_async(self.request(mode=mode))
            self.assertEqual([c['model'] for c in calls],['gpt-5.6-luna'])

    async def test_sol_failure_not_retried_or_replaced_with_unvalidated_luna(self):
        calls=self.wire(fail_sol=True)
        with self.assertRaises(self.ai.AnalysisUnavailableError):
            await self.ai.analyze_dialog_async(self.request(mode='auto'))
        self.assertEqual(len(calls),2)

    async def test_escalation_shares_deadline_and_rejects_cancel_suppressing_result(self):
        result = self.ai.PersonalizedAnalysis(**self.data, dialog_summary='Synthetic summary.',
            semantic_decision=dict(task='negotiate', action='ordinary_reply', suggested_style='business',
                business_topic=True, serious_topic=False, stop_requested=False,
                verification_required=False, verification='not_needed', requires_owner_decision=False))
        models, cancellations = [], []
        async def provider(**kwargs):
            models.append(kwargs['model'])
            if len(models) == 1:
                await asyncio.sleep(.06)
            else:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancellations.append(True)
            return SimpleNamespace(status='completed', output_parsed=result)
        self.parse.side_effect = provider
        with patch.object(self.ai.AnalysisLimits, 'from_environment',
                          return_value=self.ai.AnalysisLimits(total_timeout_seconds=.2)), \
             patch('memory_budget.choose_payload', AsyncMock(return_value=('{}', True))), \
             patch('usage_meter.record_usage'):
            with self.assertRaises(self.ai.AnalysisUnavailableError) as error:
                await self.ai.analyze_dialog_async(self.request(mode='auto'))
        self.assertEqual(error.exception.reason, 'model_timeout')
        self.assertEqual(models, ['gpt-5.6-luna', 'gpt-5.6-sol'])
        self.assertTrue(cancellations)
        # The second transport timeout uses only what remains of the first
        # request's budget, rather than obtaining another full interval.
        options = self.client.with_options.call_args_list
        self.assertLess(options[1].kwargs['timeout'], options[0].kwargs['timeout'] - .04)
