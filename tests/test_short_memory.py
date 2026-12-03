"""Full source windows, exact quote grounding, privacy races and cache isolation."""
from dataclasses import replace
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from claude_budget import ClaudeBudgetError
from dialog_memory import DialogKey, MemoryEntry, DialogMemoryError
from privacy_vault import PrivacyLease
import short_memory as sm
import test_dialog_memory as fixture


def snapshot(chat=202, **changes):
    values = dict(key=DialogKey(101,'synthetic-business',chat),global_revision=1,
                  control_revision=1,summary='legacy unverified private facts')
    values.update(changes)
    return SimpleNamespace(**values)


def entries(count=70):
    return tuple(MemoryEntry(i,i,('owner','human','assistant')[i%3],
                            f'Synthetic full message {i}.',bool(i%2)) for i in range(1,count+1))


def selection(index, quote):
    return sm.WindowSelection(quotes=[sm.QuoteSelection(source_index=index,quote=quote)])


class ShortMemoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sm._cache.clear()
        self.addCleanup(sm._cache.clear)
        env=patch.dict('os.environ',{'SECRETARY_TEXT_PROVIDER':'openai',
                                    'SECRETARY_SHORT_MEMORY_SYNTHESIS':'auto'})
        env.start();self.addCleanup(env.stop)
        for target in ('socket.create_connection','socket.socket.connect','socket.getaddrinfo'):
            guard=patch(target,side_effect=AssertionError('offline only'))
            guard.start();self.addCleanup(guard.stop)

    async def test_all_seventy_full_sources_sent_and_exact_quotes_attributed(self):
        source=entries()
        request=AsyncMock(return_value=selection(70,source[-1].text))
        rendered=await sm.short_summary(snapshot(),source,current=lambda:True,request=request)
        payload=json.loads(request.await_args.args[0])
        self.assertEqual([item['text'] for item in payload],[item.text for item in source])
        self.assertNotIn('legacy unverified',request.await_args.args[0])
        digest=json.loads(rendered)
        self.assertEqual((digest['source_count'],digest['model_input_count'],digest['omitted_count']),(70,70,69))
        self.assertEqual(digest['quotes'],[{'source_message_id':70,'role':'human',
                         'quote':source[-1].text,'partial_source':False,'voice':False}])
        self.assertTrue(digest['partial'])

    async def test_only_last_seventy_in_input_and_partial_quote_marked(self):
        request=AsyncMock(return_value=selection(1,'Synthetic full'))
        result=await sm.short_summary(snapshot(),entries(80),current=lambda:True,request=request)
        self.assertEqual([row['message_id'] for row in json.loads(request.await_args.args[0])],list(range(11,81)))
        self.assertTrue(json.loads(result)['quotes'][0]['partial_source'])

    async def test_cache_same_window_then_full_source_change_invalidates(self):
        source=entries()
        request=AsyncMock(return_value=selection(1,source[0].text))
        first=await sm.short_summary(snapshot(),source,current=lambda:True,request=request)
        self.assertEqual(await sm.short_summary(snapshot(),source,current=lambda:True,request=request),first)
        self.assertEqual(request.await_count,1)
        changed=source[:-1]+(replace(source[-1],text='Edited last text not selected previously.'),)
        await sm.short_summary(snapshot(),changed,current=lambda:True,request=request)
        self.assertEqual(request.await_count,2)

    async def test_scope_control_and_privacy_revisions_invalidate(self):
        source=entries(1)
        request=AsyncMock(return_value=selection(1,source[0].text))
        base=snapshot()
        lease=PrivacyLease(base.key,1,1)
        for snap, permission in ((base,lease),(snapshot(303),replace(lease,key=snapshot(303).key)),
                (snapshot(control_revision=2),lease),(base,replace(lease,recipient_revision=2)),
                (base,replace(lease,global_revision=2))):
            await sm.short_summary(snap,source,lease=permission,current=lambda:True,request=request)
        self.assertEqual(request.await_count,5)

    async def test_privacy_fence_removes_old_rows_before_model_and_cache(self):
        source=entries(5)
        request=AsyncMock(return_value=selection(1,source[3].text))
        lease=PrivacyLease(snapshot().key,1,1,managed=True,history_after_sequence=3)
        result=await sm.short_summary(snapshot(),source,lease=lease,current=lambda:True,request=request)
        self.assertEqual([row['sequence'] for row in json.loads(request.await_args.args[0])],[4,5])
        self.assertEqual(json.loads(result)['source_count'],2)
        empty=await sm.short_summary(snapshot(),source,lease=replace(lease,history_after_sequence=5),
                                     current=lambda:True,request=request)
        self.assertEqual(empty,'')
        self.assertFalse(sm._cache)
        request.assert_awaited_once()

    async def test_revocation_during_generation_drops_result_without_cache(self):
        allowed=True
        async def request(payload):
            nonlocal allowed
            allowed=False
            return selection(1,entries(1)[0].text)
        with self.assertRaises(sm.ShortMemoryStale):
            await sm.short_summary(snapshot(),entries(1),current=lambda:allowed,request=request)
        self.assertFalse(sm._cache)

    async def test_budget_failure_propagates_no_fallback_or_cache(self):
        request=AsyncMock(side_effect=ClaudeBudgetError('claude_monthly_limit'))
        with self.assertRaisesRegex(ClaudeBudgetError,'claude_monthly_limit'):
            await sm.short_summary(snapshot(),entries(),current=lambda:True,request=request)
        request.assert_awaited_once();self.assertFalse(sm._cache)

    async def test_hallucinated_or_misattributed_quote_becomes_honest_local_extracts(self):
        for selected in (selection(1,'A made-up decision.'),selection(1,entries(2)[1].text),
                sm.WindowSelection(quotes=[sm.QuoteSelection(source_index=1,quote='Synthetic'),
                                           sm.QuoteSelection(source_index=1,quote='full')])):
            sm._cache.clear()
            request=AsyncMock(return_value=selected)
            result=json.loads(await sm.short_summary(snapshot(),entries(2),current=lambda:True,request=request))
            self.assertEqual(result['method'],'local_extracts')
            self.assertEqual(result['model_input_count'],2)
            self.assertNotIn('made-up',json.dumps(result))
            self.assertTrue(all(not row['partial_source'] for row in result['quotes']))
            request.assert_awaited_once()

    async def test_oversized_window_not_silently_truncated_or_sent(self):
        source=tuple(replace(item,text='Long source '+str(item.message_id)+'!'*2000) for item in entries())
        request=AsyncMock()
        result=json.loads(await sm.short_summary(snapshot(),source,current=lambda:True,request=request))
        self.assertEqual((result['source_count'],result['model_input_count'],result['omitted_count']),(70,0,70))
        self.assertTrue(result['partial']);self.assertEqual(result['quotes'],[])
        request.assert_not_awaited()

    async def test_default_openai_is_local_and_claude_uses_optional_synthesis(self):
        with patch.object(sm,'_request',AsyncMock(return_value=selection(1,entries(1)[0].text))) as request:
            result=await sm.short_summary(snapshot(),entries(1),current=lambda:True)
            self.assertEqual(json.loads(result)['method'],'local_extracts')
            request.assert_not_awaited()
            with patch.dict('os.environ',{'SECRETARY_TEXT_PROVIDER':'claude'}):
                result=await sm.short_summary(snapshot(),entries(1),current=lambda:True)
            self.assertEqual(json.loads(result)['method'],'source_verified_quotes')
            request.assert_awaited_once()

    async def test_wrong_lease_scope_fails_before_request(self):
        request=AsyncMock()
        with self.assertRaises(sm.ShortMemoryStale):
            await sm.short_summary(snapshot(),entries(),lease=PrivacyLease(snapshot(303).key,1,1),
                                   current=lambda:True,request=request)
        request.assert_not_awaited()

    async def test_cache_bound_and_expiry(self):
        with patch.object(sm,'MAX_CACHE',2),patch.object(sm.time,'monotonic',return_value=1):
            for chat in (202,203,204):
                await sm.short_summary(snapshot(chat),entries(1),current=lambda:True)
        self.assertEqual(len(sm._cache),2)
        self.assertNotIn((101,'synthetic-business',202),sm._cache)
        with patch.object(sm.time,'monotonic',return_value=3602):
            await sm.short_summary(snapshot(205),entries(1),current=lambda:True)
        self.assertEqual(len(sm._cache),1)


class ShortWindowStoreTests(unittest.TestCase):
    setUp=fixture.DialogMemoryTests.setUp

    def test_full_seventy_read_is_independent_of_snapshot_character_limit(self):
        self.store.ensure_dialog(self.key)
        for i in range(1,82):
            self.assertTrue(self.store.remember(self.key,i,'human',f'Message {i} '+('x'*1000)))
        view=self.store.snapshot(self.key)
        self.assertLess(len(view.retained),70)
        rows=self.store.short_memory_entries(view,exclude_ids={81})
        self.assertEqual([row.message_id for row in rows],list(range(11,81)))
        self.assertTrue(all(len(row.text)>1000 for row in rows))
        self.assertEqual(self.store.snapshot(self.key),view)

    def test_fence_exclusions_and_stale_reads_are_enforced(self):
        self.store.ensure_dialog(self.key)
        for i in range(1,7):self.store.remember(self.key,i,'human',f'Message {i}')
        view=self.store.snapshot(self.key)
        rows=self.store.short_memory_entries(view,exclude_ids={6},after_sequence=3)
        self.assertEqual([row.message_id for row in rows],[4,5])
        self.store.remember(self.key,7,'human','New pending message')
        with self.assertRaisesRegex(DialogMemoryError,'stale_short_memory_window'):
            self.store.short_memory_entries(view)

    def test_other_chat_and_owner_cannot_supply_sources(self):
        other=replace(self.key,chat_id=303)
        for key in (self.key,other):
            self.store.ensure_dialog(key)
            self.store.remember(key,1,'human',f'Only chat {key.chat_id}')
        view=self.store.snapshot(self.key)
        self.assertEqual([entry.text for entry in self.store.short_memory_entries(view)],['Only chat 202'])
        with self.assertRaises(DialogMemoryError):
            self.store.short_memory_entries(replace(view,key=replace(self.key,owner_id=999)))

    def test_late_transcript_uses_telegram_order_while_privacy_uses_intake_sequence(self):
        self.store.ensure_dialog(self.key)
        for number, role, voice in ((20,'owner',False),(15,'owner',True),(22,'human',False),
                                    (27,'assistant',False),(17,'human',True)):
            self.store.remember(self.key, number, role, str(number), voice=voice)
        view=self.store.snapshot(self.key)
        rows=self.store.short_memory_entries(view, exclude_ids={22}, before_message_id=22)
        self.assertEqual([(r.message_id,r.voice) for r in rows],[(15,True),(17,True),(20,False)])
        rows=self.store.short_memory_entries(view, before_message_id=22, after_sequence=2)
        self.assertEqual([r.message_id for r in rows], [17])
