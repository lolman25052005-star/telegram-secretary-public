import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, AsyncMock

from pydantic import BaseModel
from dialog_request import DialogRequest, ContextBudgetUnavailable
from memory_budget import choose_payload


class Answer(BaseModel):
    summary: str


class MemoryBudgetTests(unittest.IsolatedAsyncioTestCase):
    def client(self, bare=100, remembered=500):
        async def count(**kwargs):
            data = json.loads(kwargs['input'])
            value = remembered if data['previous_dialogue_summary'] or data['available_history'] else bare
            return SimpleNamespace(input_tokens=value)
        counter = AsyncMock(side_effect=count)
        client = SimpleNamespace(with_options=Mock(return_value=SimpleNamespace(
            responses=SimpleNamespace(input_tokens=SimpleNamespace(count=counter)))))
        return client, counter

    async def test_exact_fivefold_boundary_and_same_wire_schema(self):
        client, counter = self.client()
        request = DialogRequest('новый вопрос', summary='прошлая справка',history=(('human','деталь',True),))
        payload, included = await choose_payload(request,'trusted instructions',client,Answer)
        self.assertTrue(included)
        self.assertEqual(json.loads(payload)['available_history'][0]['was_voice'],True)
        self.assertEqual(counter.await_count,2)
        for call in counter.await_args_list:
            self.assertEqual(call.kwargs['model'],'gpt-5.6-luna')
            self.assertEqual(call.kwargs['instructions'],'trusted instructions')
            self.assertTrue(call.kwargs['text']['format']['strict'])
            self.assertEqual(call.kwargs['reasoning'],{'effort':'none'})
        self.assertTrue(all(c.kwargs['max_retries']==0 for c in client.with_options.call_args_list))

    async def test_one_token_over_limit_refuses_instead_of_answering_without_memory(self):
        client,_=self.client(100,501)
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(DialogRequest('не менять',summary='история'),'',client,Answer)
        self.assertEqual(error.exception.reason,'budget_exceeded')

    async def test_unknown_failed_and_malformed_counts_fail_closed(self):
        for bad in (True,0,-1,None,'100',100.0,1000000):
            client,_=self.client(bare=bad)
            with self.assertRaises(ContextBudgetUnavailable) as error:
                await choose_payload(DialogRequest('новое',summary='история'),'',client,Answer)
            self.assertEqual(error.exception.reason,'count_unavailable')
        client,counter=self.client()
        counter.side_effect=RuntimeError('private transport details')
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(DialogRequest('новое',summary='история'),'',client,Answer)
        self.assertNotIn('private',str(error.exception))
        self.assertEqual(error.exception.reason,'count_unavailable')

    async def test_plain_request_needs_no_extra_request(self):
        client,counter=self.client()
        await choose_payload(DialogRequest('новое'),'',client,Answer)
        counter.assert_not_awaited()

    async def test_recent_seventy_include_human_owner_assistant_and_voice_without_model_promotion(self):
        client,counter=self.client(100,100)
        history=tuple((('human','owner','assistant')[n%3],f'{n}: текст',bool(n%2)) for n in range(140))
        request=DialogRequest('короткий вопрос',history=history,summary='Общий контекст')
        payload,included=await choose_payload(request,'',client,Answer)
        self.assertTrue(included)
        data=json.loads(payload)
        history=data['available_history']
        self.assertEqual(len(history),70)
        self.assertTrue(history[0]['text'].startswith('70:'))
        self.assertTrue(history[-1]['text'].startswith('139:'))
        self.assertEqual(data['previous_dialogue_summary'],'Общий контекст')
        self.assertEqual(set(x['speaker'] for x in history),{'human','owner','assistant'})
        self.assertTrue(any(x['was_voice'] for x in history))
        self.assertEqual(request.model,'gpt-5.6-luna')
        self.assertEqual(counter.await_count,4)

    async def test_compact_budget_admits_all_seventy_speakers_and_recent_owner_correction(self):
        client, counter = self.client()
        async def count(**kwargs):
            rows = json.loads(kwargs['input'])['available_history']
            chars = sum(len(row['text']) + len(row.get('text_end', '')) for row in rows)
            return SimpleNamespace(input_tokens=501 if chars > 12_000 else 100)
        counter.side_effect = count
        history = tuple((('human','owner','assistant')[n % 3],
                         f'BEGIN-{n:02} ' + 'a' * 480 + ' corrected in the middle ' + 'b' * 480 + f' END-{n:02}',
                         n % 2 == 0) for n in range(70))
        request = DialogRequest('Question', scoped_recent_history=True, history=history,
            summary='Recent index', earlier_archive='Separate older evidence.')
        payload, included = await choose_payload(request, '', client, Answer)
        self.assertTrue(included)
        data = json.loads(payload)
        rows = data['available_history']
        self.assertEqual(len(rows), 70)
        self.assertEqual(data['earlier_dialogue_archive'], 'Separate older evidence.')
        self.assertEqual(data['previous_dialogue_summary'], 'Recent index')
        self.assertEqual(counter.await_count, 4)
        self.assertEqual(sum(len(row['text']) + len(row.get('text_end', '')) for row in rows), 12_000)
        for i, (row, (speaker, text, voice)) in enumerate(zip(rows, history)):
            self.assertEqual((row['speaker'], row['was_voice']), (speaker, voice))
            if i == 67:  # The latest manual reply survives whole, including its middle correction.
                self.assertEqual(row['text'], text)
            else:
                self.assertTrue(row['partial_source'])
                self.assertTrue(row['text'].startswith(f'BEGIN-{i:02}'))
                self.assertTrue(row['text_end'].endswith(f'END-{i:02}'))

    def test_full_window_survives_near_limit_question_with_redundant_digest(self):
        history = tuple(('owner', f'Owner reply {i}', True) for i in range(70))
        digest = json.dumps({'kind':'short_memory_v1','excerpts':['d' * 1200]}, separators=(',',':'))
        request = DialogRequest('x' * 11500, history=history, summary=digest,
                                person_context='m' * 499, scoped_recent_history=True)
        data = json.loads(request.payload())
        self.assertEqual(len(data['available_history']), 70)
        self.assertEqual(data['incoming_message_or_burst'], request.text)
        self.assertEqual(data['owner_supplied_reference']['specific_to_this_person'], 'm' * 499)
        self.assertEqual(data['previous_dialogue_summary'], '')
        with self.assertRaises(ContextBudgetUnavailable):
            DialogRequest('x' * 11500, history=history, summary=digest,
                          person_context='m' * 501, scoped_recent_history=True).payload()

    async def test_smaller_verified_tail_keeps_complete_summary_and_newest_correction(self):
        client,counter=self.client()
        async def count(**kwargs):
            data=json.loads(kwargs['input'])
            size=len(data['available_history'])
            return SimpleNamespace(input_tokens=100 if not data['previous_dialogue_summary'] else
                                   501 if size>10 else 500)
        counter.side_effect=count
        request=DialogRequest('Новый вопрос',summary='Полная общая справка',
            history=tuple(('owner',f'Уточнение {i}',False) for i in range(20)))
        payload,included=await choose_payload(request,'',client,Answer)
        data=json.loads(payload)
        self.assertTrue(included)
        self.assertEqual(data['previous_dialogue_summary'],request.summary)
        self.assertEqual([x['text'] for x in data['available_history']],
                         [f'Уточнение {i}' for i in range(10,20)])
        self.assertEqual(counter.await_count,4)

    async def test_only_one_newest_record_can_fit_but_is_never_silently_dropped(self):
        client,counter=self.client()
        async def count(**kwargs):
            data=json.loads(kwargs['input']);size=len(data['available_history'])
            return SimpleNamespace(input_tokens=100 if not data['previous_dialogue_summary'] else
                                   501 if size>1 else 500)
        counter.side_effect=count
        request=DialogRequest('Вопрос',summary='Долгая договоренность',
            history=tuple(('human',f'Реплика {i}',False) for i in range(9)))
        payload,_=await choose_payload(request,'',client,Answer)
        self.assertEqual([x['text'] for x in json.loads(payload)['available_history']],['Реплика 8'])
        self.assertEqual(json.loads(payload)['previous_dialogue_summary'],request.summary)

    async def test_long_latest_record_is_whole_and_older_history_not_skipped_over(self):
        client,_=self.client(100,100)
        latest='latest '+('x'*5000)
        request=DialogRequest('Current',summary='Summary',history=(
            ('human','old',False),('owner','y'*8000,False),('assistant',latest,False)))
        payload,_=await choose_payload(request,'',client,Answer)
        self.assertEqual(json.loads(payload)['available_history'],[
            {'speaker':'assistant','text':latest,'was_voice':False}])

    async def test_summary_or_newest_message_that_cannot_fit_is_not_truncated(self):
        for request in (DialogRequest('x'*11500,summary='s'*1000),
                        DialogRequest('x'*11000,summary='s'*500,history=(('owner','r'*501,False),))):
            client,counter=self.client()
            with self.assertRaises(ContextBudgetUnavailable) as error:
                await choose_payload(request,'',client,Answer)
            self.assertEqual(error.exception.reason,'content_limit')
            counter.assert_not_awaited()

    async def test_timeout_cancels_both_counts_without_retry(self):
        client,counter=self.client();cancelled=[]
        async def hang(**kwargs):
            try:await asyncio.Event().wait()
            finally:cancelled.append(True)
        counter.side_effect=hang
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(DialogRequest('новое',summary='история'),'',client,Answer,seconds=.03)
        self.assertEqual(error.exception.reason,'count_unavailable')
        self.assertEqual(cancelled,[True,True]);self.assertEqual(counter.await_count,2)

    async def test_unavailable_rich_count_still_allows_independently_verified_short_tail(self):
        for mode in ('timeout','failure','malformed'):
            client,counter=self.client();cancelled=[]
            async def count(**kwargs):
                data=json.loads(kwargs['input']);size=len(data['available_history'])
                if size>5:
                    if mode=='failure':raise RuntimeError('private provider error')
                    if mode=='malformed':return SimpleNamespace(input_tokens=True)
                    try:await asyncio.Event().wait()
                    finally:cancelled.append(True)
                return SimpleNamespace(input_tokens=100 if not size else 500)
            counter.side_effect=count
            request=DialogRequest('Now',summary='Summary',history=tuple(('owner',str(i),False) for i in range(9)))
            payload,_=await choose_payload(request,'',client,Answer,seconds=.03)
            self.assertEqual(len(json.loads(payload)['available_history']),5)
            self.assertEqual(counter.await_count,4)
            if mode=='timeout':self.assertEqual(cancelled,[True])

    async def test_missing_baseline_never_authorizes_candidate_counts(self):
        client,counter=self.client()
        async def count(**kwargs):
            data=json.loads(kwargs['input'])
            if not data['previous_dialogue_summary']:raise RuntimeError('private failure')
            return SimpleNamespace(input_tokens=1)
        counter.side_effect=count
        with self.assertRaises(ContextBudgetUnavailable) as error:
            await choose_payload(DialogRequest('Now',summary='Summary'),'',client,Answer)
        self.assertEqual(error.exception.reason,'count_unavailable')

    async def test_verified_rich_candidate_returns_without_waiting_for_smaller_hung_counts(self):
        client,counter=self.client();cancelled=[]
        async def count(**kwargs):
            data=json.loads(kwargs['input']);size=len(data['available_history'])
            if size in (1,5):
                try:await asyncio.Event().wait()
                finally:cancelled.append(size)
            return SimpleNamespace(input_tokens=100 if not size else 500)
        counter.side_effect=count
        request=DialogRequest('Now',summary='Whole summary',
            history=tuple(('assistant',str(i),False) for i in range(9)))
        payload,_=await asyncio.wait_for(choose_payload(request,'',client,Answer,seconds=1),.5)
        self.assertEqual(len(json.loads(payload)['available_history']),9)
        self.assertEqual(sorted(cancelled),[1,5])
        self.assertEqual(counter.await_count,4)

    async def test_default_budget_accepts_count_beyond_previous_two_seconds(self):
        client,counter=self.client();original=counter.side_effect
        async def slower_count(**kwargs):
            await asyncio.sleep(2.05)
            return await original(**kwargs)
        counter.side_effect=slower_count
        payload,included=await choose_payload(DialogRequest('новое',summary='история'),'',client,Answer)
        self.assertTrue(included)
        self.assertEqual(json.loads(payload)['previous_dialogue_summary'],'история')
        self.assertEqual(counter.await_count,2)
        self.assertTrue(all(call.kwargs=={'timeout':4,'max_retries':0}
                            for call in client.with_options.call_args_list))

    def test_diagnostic_reason_never_contains_arbitrary_provider_text(self):
        for reason in ('private provider text',None,{},True):
            error=ContextBudgetUnavailable(reason)
            self.assertEqual(error.reason,'count_unavailable')
            self.assertNotIn('private provider text',str(error))
