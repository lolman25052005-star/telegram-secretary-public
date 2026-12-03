"""Synthetic owner-only speech wiring; never calls a provider."""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import test_miniapp_service as fixture
from miniapp_auth import MiniAppError


class OwnerSpeechIntegrationTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp

    def answer(self):
        store=self.service.assistant_chat
        before=store.snapshot(self.identity)
        lease=store.begin(self.identity,before['revision'],'synthetic_speech_'+'a'*24)
        store.finish(self.identity,lease,'Private question','Server answer',0)
        return store.snapshot(self.identity)['messages'][-1]['speech_id']

    async def test_owner_speech_uses_server_text_and_current_guard(self):
        ident=self.answer()
        audio=SimpleNamespace(data=b'synthetic',content_type='audio/wav')
        async def synthesize(**kwargs):
            self.assertEqual(kwargs['owner_id'],self.owner)
            self.assertEqual(kwargs['answer_id'],ident)
            self.assertEqual(kwargs['text'],'Server answer')
            self.assertTrue(kwargs['current']())
            return audio
        self.service.speech=SimpleNamespace(available=True,speak=AsyncMock(side_effect=synthesize))
        self.assertIs(await self.service.speak_answer(self.identity,ident),audio)
        self.service.speech.speak.assert_awaited_once()

    async def test_clear_while_synthesizing_prevents_audio_response(self):
        ident=self.answer()
        async def synthesize(**kwargs):
            store=self.service.assistant_chat
            store.clear(self.identity,store.snapshot(self.identity)['revision'])
            return SimpleNamespace(data=b'synthetic',content_type='audio/wav')
        self.service.speech=SimpleNamespace(available=True,speak=AsyncMock(side_effect=synthesize))
        with self.assertRaises(MiniAppError) as error:
            await self.service.speak_answer(self.identity,ident)
        self.assertEqual(error.exception.code,'stale')
        self.service.speech.speak.assert_awaited_once()

    async def test_missing_answer_or_disabled_speech_cannot_call_provider(self):
        ident=self.answer()
        self.service.speech=SimpleNamespace(available=False,speak=AsyncMock())
        with self.assertRaises(MiniAppError) as error:
            await self.service.speak_answer(self.identity,ident)
        self.assertEqual(error.exception.code,'speech_disabled')
        self.service.speech.available=True
        with self.assertRaises(MiniAppError):
            await self.service.speak_answer(self.identity,'999')
        self.service.speech.speak.assert_not_awaited()
