"""Offline public search, billing, link provenance and privacy boundaries."""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from claude_budget import ClaudeBudget, ClaudeBudgetError, WEB_SEARCH_NANO, parse_usage
from claude_provider import ClaudeUnavailable
import public_web_search as search

MODEL = 'claude-sonnet-5-5'
TOPIC = 'часы работы Третьяковской галереи'
URL = 'https://museum.example.org/hours'


def body(url=URL, citation=URL):
    return dict(type='message', role='assistant', model=MODEL, stop_reason='end_turn',
                usage=dict(input_tokens=90, output_tokens=20, server_tool_use={'web_search_requests':1}),
                content=[
                    {'type':'server_tool_use','id':'tool_1','name':'web_search'},
                    {'type':'web_search_tool_result','tool_use_id':'tool_1','content':[
                        {'type':'web_search_result','url':url}]},
                    {'type':'text','text':'Неподтверждённое вступление.'},
                    {'type':'text','text':'Галерея открывается в 10 утра.',
                     'citations':[{'type':'web_search_result_location','url':citation}]}])


class SourceTests(unittest.TestCase):
    def test_isolated_topic_or_local_refusal(self):
        self.assertEqual(search.public_query('Поищи в интернете, ' + TOPIC), TOPIC)
        for prefix in ('Проверь в официальных источниках', 'Найди научные источники по теме'):
            self.assertEqual(search.public_query(prefix + ' механизмы гипоксии'), 'механизмы гипоксии')
            self.assertEqual(search.public_query(prefix + ' мой телефон'), '')
        for text in ('Что ты знаешь?', 'Он написал: найди в интернете архив', 'см. приложение'):
            self.assertIsNone(search.public_query(text))
        for topic in ('мой телефон', 'user@example.org', 'Петров Иван', 'телефон коллеги',
                      'тема\nличное', '123-456-789', 'https://example.org/', 'наша переписка'):
            with self.subTest(topic=topic):
                self.assertEqual(search.public_query('Найди в интернете ' + topic), '')

    def test_untrusted_forward_burst_or_quote_never_becomes_a_query(self):
        text = 'Найди в интернете ' + TOPIC
        message = SimpleNamespace(text=text, from_user=SimpleNamespace(id=2,is_bot=False),
                                  chat=SimpleNamespace(id=2,type='private'),business_connection_id='c')
        item = SimpleNamespace(message=message, video_ids=())
        self.assertEqual(search.peer_query(text,{1:item},'c',2), TOPIC)
        self.assertEqual(search.peer_query(text,{1:item,2:item},'c',2), '')
        self.assertEqual(search.peer_query(text,{1:item},'c',3), '')
        for field in ('forward_origin','reply_to_message','via_bot','quote'):
            setattr(message, field, object())
            self.assertEqual(search.peer_query(text,{1:item},'c',2), '')
            delattr(message, field)

    def test_only_passages_with_a_matching_source_are_returned(self):
        self.assertEqual(search.cited_answer(body()), 'Галерея открывается в 10 утра.\n\n' + URL)
        fallback = search.cited_answer(body(citation=URL+'invented'))
        self.assertIn(URL, fallback)
        self.assertNotIn('invented', fallback)
        self.assertNotIn('Галерея открывается', fallback)
        for unsafe in ('https://127.0.0.1/x','https://docs.example.org/x?token=personal','http://museum.example.org/x'):
            self.assertEqual(search.cited_answer(body(unsafe,unsafe)), search.NO_SOURCE)
        result = body()
        result['content'][-1]['text'] += ' https://elsewhere.example.org'
        fallback = search.cited_answer(result)
        self.assertIn(URL, fallback)
        self.assertNotIn('elsewhere', fallback)
        result = body()
        result['stop_reason'] = 'pause_turn'
        self.assertEqual(search.cited_answer(result), search.NO_SOURCE)

    def test_uncited_search_returns_only_ranked_source_titles_and_real_links(self):
        result = body()
        del result['content'][-1]['citations']
        hits = result['content'][1]['content']
        hits[:] = [dict(type='web_search_result',url=URL+str(i),title='О музее '+str(i))
                   for i in range(5)]
        hits[0]['title']='@fake\nhttps://elsewhere.example.org'
        answer = search.cited_answer(result)
        self.assertIn('Подтверждённой выдержки пока нет', answer)
        self.assertIn('О музее 1', answer)
        self.assertNotIn('@fake', answer)
        self.assertNotIn('открывается', answer)
        self.assertEqual(answer.count('https://'), 3)
        self.assertNotIn(URL+'3', answer)
        hits.clear()
        self.assertEqual(search.cited_answer(result), search.NO_SOURCE)
        result['content'][1]['content'] = {'type':'web_search_tool_result_error'}
        self.assertEqual(search.cited_answer(result), search.NO_SOURCE)

    def test_paid_tools_default_to_zero_and_unknown_tools_fail_closed(self):
        usage = body()['usage']
        with self.assertRaises(ClaudeBudgetError):
            parse_usage(MODEL, usage)
        normal = parse_usage(MODEL, {'input_tokens':90,'output_tokens':20})
        self.assertEqual(parse_usage(MODEL,usage,web_search_limit=1).cost_nano,normal.cost_nano+WEB_SEARCH_NANO)
        for tools in ({'web_search_requests':2},{'web_search_requests':True},{'computer_use_requests':1}):
            with self.assertRaises(ClaudeBudgetError):
                parse_usage(MODEL, dict(usage, server_tool_use=tools), web_search_limit=1)


class RequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = str(Path(temp.name) / 'synthetic.sqlite')
        self.budget = ClaudeBudget(self.db, environ={})
        self.transport = AsyncMock(return_value=body())
        self.enterContext(patch.dict(os.environ, {'SECRETARY_TEXT_PROVIDER':'claude','SECRETARY_PUBLIC_WEB_SEARCH':'1',
            'SECRETARY_CLAUDE_DEFAULT_MODEL':MODEL, 'SECRETARY_CLAUDE_CACHE_TTL':'none'}))
        self.enterContext(patch('public_web_search._headers',return_value={}))
        self.enterContext(patch('public_web_search.ClaudeHTTP._apost',self.transport))
        self.enterContext(patch('public_web_search.ClaudeBudget',return_value=self.budget))
        self.enterContext(patch('storage.DB_PATH',self.db))
        self.admit = self.enterContext(patch('public_web_search.admit_provider'))

    async def test_single_tool_single_search_charged_and_cited(self):
        answer = await search.answer_public_query(TOPIC, 'gpt-5.6-luna')
        self.assertIn(URL, answer)
        self.admit.assert_called_once_with('public_web_search', MODEL, TOPIC)
        wire = self.transport.await_args.args[1]
        self.assertEqual(wire['tools'],[{'name':'web_search','type':'web_search_20250305','max_uses':1}])
        self.assertEqual(wire['messages'],[{'role':'user','content':[{'type':'text','text':TOPIC}]}])
        self.assertAlmostEqual(self.budget.snapshot()['spent_usd'],.01038)

    async def test_malformed_billing_retains_hold_no_retry(self):
        result = body()
        result['usage'].pop('server_tool_use')
        self.transport.return_value=result
        with self.assertRaises(ClaudeUnavailable):
            await search.answer_public_query(TOPIC,'gpt-5.6-luna')
        self.transport.assert_awaited_once()
        self.assertGreater(self.budget.snapshot()['reserved_usd'], .01)

    async def test_disabled_and_private_requests_cost_nothing(self):
        with patch.dict(os.environ, {'SECRETARY_PUBLIC_WEB_SEARCH':'0'}):
            self.assertEqual(await search.answer_public_query(TOPIC,'gpt-5.6-luna'), search.OFF_NOTICE)
        self.assertEqual(await search.answer_public_query('мой телефон','gpt-5.6-luna'), search.PRIVATE_NOTICE)
        self.transport.assert_not_awaited()
        self.admit.assert_not_called()
