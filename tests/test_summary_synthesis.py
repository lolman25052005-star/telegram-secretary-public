"""Synthetic topic partitions, no keys/provider/Telegram connections."""
import asyncio
import json
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from analysis_notifications import summary_parts
import summary_synthesis as synthesis


def row(number, *, sender=202, connection='connection-a', chat=None, text='Synthetic text', **changes):
    values = dict(id=number, sender_id=sender, chat_id=chat or sender, business_connection_id=connection,
                  sender_name=f'Sender {sender}', username='sender', current_text=text, summary=text,
                  deleted=0, importance=5, action_required=0, action=None,
                  event_detected=0, event_date=None, event_time=None, location=None)
    values.update(changes)
    return values


def result(*topics):
    return synthesis.SummaryResult(topics=[synthesis.TopicResult(source_ids=ids, subject=subject, summary=body)
                                          for ids, subject, body in topics])


class SummarySynthesisTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        for name in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(name, side_effect=AssertionError('offline only'))
            guard.start()
            self.addCleanup(guard.stop)

    async def test_connected_fragments_group_by_topic_with_original_actions_and_dates(self):
        rows = [row(1, text='Давай встретимся завтра', action_required=1, action='Решить насчёт встречи',
                    event_detected=1, event_date='2026-09-13'),
                row(2, text='в 18:00 возле метро', event_detected=1, event_time='18:00', location='метро'),
                row(3, text='Ещё отправил тебе счёт на 500 рублей', action_required=1, action='Посмотреть счёт'),
                row(4, sender=303, text='Один независимый вопрос')]
        request = AsyncMock(return_value=result(
            ([3], 'Счёт', 'Отправил счёт на 500 рублей.'),
            ([2, 1], 'Встреча', 'Предлагает встретиться 13 сентября в 18:00 возле метро; решения пока нет.')))
        topics = await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=request)
        self.assertEqual([topic.source_ids for topic in topics], [(1, 2), (3,)])
        self.assertEqual(request.await_count, 1)
        payload = json.loads(request.await_args.args[0])
        self.assertEqual([item['id'] for item in payload], [1, 2, 3])
        self.assertEqual(len({item['sender_group'] for item in payload}), 1)
        rendered = '\n'.join(summary_parts(rows, topics))
        self.assertEqual(rendered.count('<b>Sender 202</b>'), 1)
        for saved in ('Решить насчёт встречи', 'Посмотреть счёт', '2026-09-13', '18:00', 'метро',
                      'Один независимый вопрос', 'Новых сообщений:</b> 4'):
            self.assertIn(saved, rendered)

    async def test_foreign_sender_connection_chat_unknown_duplicate_or_missing_ids_fallback(self):
        rows = [row(1), row(2), row(3, sender=303), row(4, sender=303),
                row(5, connection='connection-b'), row(6, connection='connection-b'),
                row(7, chat=909), row(8, chat=909)]
        invalid = [result(([1, 3], 'Bad', 'cross sender')),
                   result(([1, 5], 'Bad', 'cross connection')),
                   result(([1, 7], 'Bad', 'cross chat')),
                   result(([1, 99], 'Bad', 'unknown')),
                   result(([1, 1], 'Bad', 'duplicate')),
                   result(([1], 'Bad', 'missing'))]
        for response in invalid:
            request = AsyncMock(return_value=response)
            self.assertEqual(await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=request), ())
            self.assertEqual(request.await_count, 1)

    async def test_deleted_single_and_oversized_rows_are_not_sent_or_dropped(self):
        rows = [row(1), row(2), row(3, text='secret deleted', deleted=1),
                row(4, sender=303), row(5, text='large' * 10000)]
        request = AsyncMock(return_value=result(([1, 2], 'Topic', 'Combined')))
        topics = await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=request)
        payload = json.loads(request.await_args.args[0])
        self.assertEqual([item['id'] for item in payload], [1, 2])
        rendered = '\n'.join(summary_parts(rows, topics))
        self.assertIn('secret deleted', rendered)
        self.assertIn('[УДАЛЕНО]', rendered)
        self.assertIn('Sender 303', rendered)
        # Oversized fields still go through the existing lossless page splitter.
        self.assertGreater(len(summary_parts(rows, topics)), 5)
        request.reset_mock()
        self.assertEqual(await synthesis.synthesize_topics([row(1)], owner_guard=lambda: True, request=request), ())
        request.assert_not_awaited()

    async def test_one_capped_request_failure_and_owner_loss_return_fallback_without_logging(self):
        rows = [row(i) for i in range(1, 80)]
        request = AsyncMock(side_effect=ValueError('private raw response must never be printed'))
        with patch('builtins.print') as printed:
            self.assertEqual(await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=request), ())
        printed.assert_not_called()
        self.assertEqual(request.await_count, 1)
        self.assertLessEqual(len(json.loads(request.await_args.args[0])), synthesis.MAX_ROWS)
        self.assertLessEqual(len(request.await_args.args[0]), synthesis.MAX_INPUT_CHARS)
        owner = [True]
        async def change_owner(*args, **kwargs):
            owner[0] = False
            return result(([1, 2], 'Topic', 'Combined'))
        self.assertEqual(await synthesis.synthesize_topics(rows[:2], owner_guard=lambda: owner[0], request=change_owner), ())

    async def test_deadline_and_cancellation_do_not_leak_late_result(self):
        async def late(*args, **kwargs):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                return result(([1, 2], 'Topic', 'late'))
        with patch.object(synthesis, 'MAX_SECONDS', 0.01):
            self.assertEqual(await synthesis.synthesize_topics([row(1), row(2)], owner_guard=lambda: True, request=late), ())
        async def cancelled(*args, **kwargs):
            raise asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await synthesis.synthesize_topics([row(1), row(2)], owner_guard=lambda: True, request=cancelled)

    async def test_actual_request_seam_has_separate_client_and_pinned_bounds(self):
        response = SimpleNamespace(status='completed', output_parsed=result(([1, 2], 'Topic', 'Combined')))
        client = SimpleNamespace(responses=SimpleNamespace(parse=AsyncMock(return_value=response)), close=AsyncMock())
        client.with_options = Mock(return_value=client)
        fake = SimpleNamespace(OPENAI_API_KEY='offline-test-placeholder', AsyncOpenAI=Mock(return_value=client),
            _business_client=object(), AnalysisLimits=SimpleNamespace(
            from_environment=lambda: SimpleNamespace(timeout_seconds=45, total_timeout_seconds=30, max_output_tokens=1024)))
        with patch.dict(sys.modules, {'ai': fake}), patch.object(synthesis, '_summary_client', None):
            topics = await synthesis.synthesize_topics([row(1), row(2)], owner_guard=lambda: True)
            self.assertIs(synthesis._summary_client, client)
            self.assertIsNot(fake._business_client, client)
            await synthesis.close_summary_client()
            client.close.assert_awaited_once()
            self.assertIsNone(synthesis._summary_client)
        self.assertEqual(len(topics), 1)
        call = client.responses.parse.await_args.kwargs
        self.assertEqual((call['model'], call['max_output_tokens'], call['store']), ('gpt-5.6-luna', 1024, False))
        self.assertEqual(client.with_options.call_args.kwargs['max_retries'], 0)
        self.assertLessEqual(client.with_options.call_args.kwargs['timeout'], 20)

    async def test_interleaved_senders_reserve_pairs_instead_of_discarding_first_24_singletons(self):
        rows = [row(i, sender=200+i, text=f'Вопрос {i}') for i in range(1, 25)]
        rows += [row(24+i, sender=200+i, text=f'Уточнение {i}') for i in range(1, 25)]
        async def request(payload, *, deadline):
            groups = {}
            for item in json.loads(payload):
                groups.setdefault(item['sender_group'], []).append(item['id'])
            self.assertEqual(len(groups), 12)
            self.assertTrue(all(len(items) == 2 for items in groups.values()))
            return result(*[(ids, 'Вопрос с уточнением', 'Подробности сохранены.') for ids in groups.values()])
        called = AsyncMock(side_effect=request)
        topics = await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=called)
        called.assert_awaited_once()
        self.assertEqual({number for topic in topics for number in topic.source_ids},
                         set(range(1, 13)) | set(range(25, 37)))
        self.assertEqual(topics[0].source_ids, (1, 25))

    async def test_complete_small_pair_survives_large_first_row_and_source_details_are_verbatim(self):
        rows = [row(1, text='large' * 4000),
                row(2, text='Предлагаю завтра, не подтверждал.', summary='Встреча',
                    received_at='2026-09-13T00:05:00', action_required=1, action='Подтвердить?',
                    event_detected=1, event_date='2026-09-14', event_time='09:30', location='Дом 2'),
                row(3, text='Лучше в 10:30; подходит?', received_at='2026-09-13T00:06:00')]
        request = AsyncMock(return_value=result(([2, 3], 'Перенос встречи', 'Время предложено, согласия нет.')))
        topics = await synthesis.synthesize_topics(rows, owner_guard=lambda: True, request=request)
        self.assertEqual(topics[0].source_ids, (2, 3))
        payload = json.loads(request.await_args.args[0])
        self.assertEqual(payload[0]['text'], rows[1]['current_text'])
        for key in ('received_at', 'summary', 'action', 'event_date', 'event_time', 'location'):
            self.assertEqual(payload[0][key], rows[1][key])
        self.assertIsNone(payload[1]['summary'])  # Identical text is not sent twice.
        self.assertLessEqual(len(request.await_args.args[0]), synthesis.MAX_INPUT_CHARS)

    async def test_character_budget_never_spends_a_last_slot_on_an_unpaired_sender(self):
        rows = [row(1, text='a' * 1000), row(2, text='b' * 1000),
                row(3, sender=303, text='c' * 1000), row(4, sender=303, text='d' * 1000)]
        with patch.object(synthesis, 'MAX_INPUT_CHARS', 2800):
            sources, payload = synthesis._prepare(rows)
        self.assertEqual(set(sources), {1, 2})
        self.assertLessEqual(len(payload), 2800)
        self.assertEqual([item['id'] for item in json.loads(payload)], [1, 2])
