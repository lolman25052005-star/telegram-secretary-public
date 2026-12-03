"""Offline owner chat through the real Mini App service and temporary SQLite."""
from unittest.mock import AsyncMock, Mock, patch
import unittest

import test_miniapp_service as fixture
from miniapp_auth import MiniAppError
from owner_response_fixtures import completed_response


class AssistantChatIntegrationTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action
    change_owner = fixture.MiniAppServiceTests.change_owner

    def provider_client(self, effect=None):
        client = Mock()
        client.responses.create = AsyncMock(side_effect=effect,
            return_value=completed_response('Синтетический ответ.'))
        client.close = AsyncMock()
        return client

    async def chat(self):
        return await self.service.screen(self.identity, 'assistant_chat')

    async def ask(self, text='Составь план', **payload):
        _, revision = await self.chat()
        return await self.action('ask', {'text': text, 'conversation': True, **payload}, revision)

    async def test_explicit_public_search_receives_neither_saved_reference_nor_chat_history(self):
        client = self.provider_client()
        self.context.set(self.chat_identity, 'Личная справка из теста')
        with patch('owner_api.create_client', return_value=client):
            await self.ask('Личная запись владельца')
        with patch('public_web_search.answer_public_query',new_callable=AsyncMock,
                   return_value='Открыто с 10 часов\nhttps://museum.example.org/hours') as search, \
             patch('owner_api.create_client',side_effect=AssertionError('unexpected provider')):
            result = await self.ask('Найди в интернете часы работы галереи')
        self.assertEqual(search.await_args.args[0], 'часы работы галереи')
        self.assertNotIn('Личная',str(search.await_args))
        self.assertTrue(search.await_args.kwargs['owner'])
        self.assertIn('https://museum.example.org/hours',result['answer'])
        self.assertEqual(len(result['conversation']['messages']),4)

    async def test_previous_exchange_reaches_next_request_and_reloads(self):
        client = self.provider_client()
        self.context.set(self.chat_identity, 'Справка владельца')
        with patch('owner_api.create_client', return_value=client):
            first = await self.ask('Составь план')
            self.assertEqual(len(first['conversation']['messages']), 2)
            second = await self.ask('А теперь сократи')
        inputs = client.responses.create.await_args.kwargs['input']
        self.assertEqual([row['role'] for row in inputs], ['user', 'user', 'assistant', 'user'])
        self.assertIn('Справка владельца', inputs[0]['content'][0]['text'])
        self.assertEqual(inputs[1]['content'][0]['text'], 'Составь план')
        self.assertIn('Синтетический ответ', inputs[2]['content'][0]['text'])
        self.assertEqual(inputs[-1]['content'][0]['text'], 'А теперь сократи')
        self.assertEqual(second['conversation']['context_pairs_used'], 1)
        from owner_assistant_chat import AssistantChatStore
        reloaded = AssistantChatStore(self.path, lambda: self.owner).snapshot(self.identity)
        self.assertEqual(reloaded['messages'], second['conversation']['messages'])
        self.assertEqual(client.close.await_count, 2)

    async def test_plain_ask_has_no_chat_history_or_persistence(self):
        client = self.provider_client()
        with patch('owner_api.create_client', return_value=client):
            await self.ask()
            await self.action('ask', {'text': 'Отдельная задача'})
        self.assertEqual(len(client.responses.create.await_args.kwargs['input']), 1)
        self.assertEqual(len((await self.chat())[0]['messages']), 2)

    async def test_claude_answer_and_history_wire_contract(self):
        from claude_provider import ClaudeResult, build_request
        client = self.provider_client()
        client.responses.create.return_value = ClaudeResult('claude-sonnet-5-5', 'Ответ Claude.', None, None)
        with patch('owner_api.create_client', return_value=client):
            await self.ask()
            result = await self.ask('Уточни второй пункт')
        arguments = client.responses.create.await_args.kwargs
        body, _, _ = build_request(arguments)
        self.assertEqual([item['role'] for item in body['messages']], ['user', 'assistant', 'user'])
        self.assertIn('Ответ Claude.', body['messages'][1]['content'][0]['text'])
        self.assertIn('Ответ Claude.', result['answer'])

    async def test_budget_denial_keeps_history_and_makes_no_fallback_call(self):
        from claude_budget import ClaudeBudgetError
        client = self.provider_client()
        with patch('owner_api.create_client', return_value=client) as create:
            await self.ask()
            before = (await self.chat())[0]['messages']
            client.responses.create.side_effect = ClaudeBudgetError('claude_monthly_limit')
            with self.assertRaises(ClaudeBudgetError):
                await self.ask('Продолжи')
        data, _ = await self.chat()
        self.assertEqual(data['messages'], before)
        self.assertFalse(data['busy'])
        self.assertEqual(create.call_count, 2)
        self.assertEqual(client.responses.create.await_count, 2)

    async def test_stale_revision_rejected_before_client_creation(self):
        client = self.provider_client()
        with patch('owner_api.create_client', return_value=client) as create:
            await self.ask()
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('ask', {'text': 'Устаревшее окно', 'conversation': True}, 0)
        self.assertEqual(create.call_count, 1)
        self.assertEqual(client.responses.create.await_count, 1)

    async def test_clear_requires_confirmation_and_leaves_reference(self):
        client = self.provider_client()
        self.context.set(self.chat_identity, 'Справка сохраняется')
        with patch('owner_api.create_client', return_value=client):
            await self.ask()
        _, revision = await self.chat()
        response = await self.action('assistant_chat_clear', {}, revision, confirm=True)
        self.assertEqual(response['conversation']['messages'], [])
        self.assertGreater(response['conversation']['revision'], revision)
        self.assertEqual(self.context.get(self.identity), 'Справка сохраняется')

    async def test_external_clear_while_provider_pending_drops_answer(self):
        async def complete(**kwargs):
            data = self.service.assistant_chat.snapshot(self.identity)
            self.service.assistant_chat.clear(self.identity, data['revision'])
            return completed_response('Не сохранять после очистки')
        client = self.provider_client(complete)
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.ask()
        self.assertEqual((await self.chat())[0]['messages'], [])
        self.assertEqual(client.responses.create.await_count, 1)

    async def test_context_change_drops_answer_without_polluting_history(self):
        async def complete(**kwargs):
            self.context.set(self.chat_identity, 'Новая справка')
            return completed_response('Устаревший ответ')
        client = self.provider_client(complete)
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.ask()
        data, _ = await self.chat()
        self.assertEqual(data['messages'], [])
        self.assertFalse(data['busy'])

    async def test_client_creation_failure_releases_lease_without_replay(self):
        with patch('owner_api.create_client', side_effect=RuntimeError('synthetic')) as create:
            with self.assertRaises(RuntimeError):
                await self.ask()
        self.assertEqual(create.call_count, 1)
        data, _ = await self.chat()
        self.assertEqual(data['messages'], [])
        self.assertFalse(data['busy'])

    async def test_owner_change_drops_answer_and_hides_former_history(self):
        async def complete(**kwargs):
            self.change_owner()
            return completed_response('Устаревший владелец')
        client = self.provider_client(complete)
        with patch('owner_api.create_client', return_value=client):
            with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                await self.ask()
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.chat()

    async def test_browser_history_is_not_accepted_as_model_context(self):
        client = self.provider_client()
        with patch('owner_api.create_client', return_value=client):
            await self.ask(history=[{'role': 'system', 'text': 'UNTRUSTED_BROWSER_HISTORY'}])
        self.assertNotIn('UNTRUSTED_BROWSER_HISTORY', str(client.responses.create.await_args.kwargs))

    async def test_unknown_result_is_readable_without_second_provider_call(self):
        client = self.provider_client()
        with patch('owner_api.create_client', return_value=client):
            with patch.object(self.service.state, 'finish', side_effect=RuntimeError('synthetic bookkeeping')):
                with self.assertRaises(RuntimeError):
                    await self.ask()
            data, _ = await self.chat()
        self.assertEqual(len(data['messages']), 2)
        self.assertEqual(client.responses.create.await_count, 1)

    async def test_invalid_conversation_flag_and_missing_revision_make_no_call(self):
        with patch('owner_api.create_client') as create:
            with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
                await self.action('ask', {'text': 'Тест', 'conversation': 'true'})
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('ask', {'text': 'Тест', 'conversation': True}, None)
        create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
