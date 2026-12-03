"""Synthetic durable delivery, shared payment admission and revocation races."""
import asyncio
from contextlib import closing
import json
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

import httpx
import storage
from business_speech import BusinessSpeech
from business_speech_store import BusinessSpeechStore,BusinessSpeechError,caption,LABEL,answer_identity
from speech_output import SpeechOutput,pcm_audio
from speech_budget import SpeechBudget,SpeechError
from speech_telegram import EncodedVoice
import test_personalization as fixture


class BusinessSpeechTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture.PersonalizationTests.setUp(self)
        self.store.initialize(101)
        self.delivery=BusinessSpeechStore(clock=lambda:self.now)
        self.delivery.configure(self.one,enabled=True,expected_revision=0)
        self.budget=SpeechBudget(storage.DB_PATH,monthly_limit_usd='20',now=lambda:1793311200)
        self.requests=[]
        def response(request):
            from test_speech_output import response as audio_response
            self.requests.append(request)
            return audio_response()
        self.speech=SpeechOutput(self.budget,api_key='synthetic-test-key',transport=httpx.MockTransport(response))
        self.addCleanup(self.speech.clear_cache)
        self.encoder=AsyncMock(return_value=EncodedVoice(b'synthetic-ogg',1.0))
        self.service=BusinessSpeech(self.delivery,self.speech,enabled=True,encoder=self.encoder)
        self.bot=SimpleNamespace(send_voice=AsyncMock(return_value=SimpleNamespace(message_id=70)),
                                 send_message=AsyncMock(return_value=SimpleNamespace(message_id=71)))
        self.allowed=True
        self.rights=AsyncMock(return_value=True)

    async def send(self,**changes):
        args=dict(key=self.one,message_ids=(1,2),text='Точный безопасный ответ.',policy_token='a'*64,
                  current=lambda:self.allowed,authorize=self.rights,bot=self.bot)
        args.update(changes)
        return await self.service.deliver(**args)

    def rows(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            return db.execute('SELECT state,format,body FROM business_speech_deliveries').fetchall()

    def charges(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            return db.execute('SELECT state,debit_nano FROM speech_output_attempts').fetchall()

    async def test_exact_saved_text_single_voice_full_caption_and_shared_ledger(self):
        result=await self.send()
        self.assertTrue(result.handled);self.assertEqual(result.sent.message_id,70)
        kwargs=self.bot.send_voice.await_args.kwargs
        self.assertEqual(kwargs['caption'],'Точный безопасный ответ.\n\n'+LABEL)
        self.assertEqual(kwargs['business_connection_id'],'business-A');self.assertEqual(kwargs['chat_id'],202)
        self.assertIsNone(kwargs['parse_mode']);self.assertNotIn('allow_paid_broadcast',kwargs)
        self.assertEqual(json.loads(self.requests[0].content)['input'],'Точный безопасный ответ.')
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.rows(),[('sent','voice','')]);self.assertEqual(len(self.speech._cache),0)
        self.assertEqual(self.charges()[0][0],'completed')

    async def test_default_optout_and_caption_limit_do_not_pay(self):
        result=await self.send(key=self.two)
        self.assertFalse(result.handled)
        result=await self.send(text='🙂'*510)
        self.assertFalse(result.handled);self.assertEqual(self.requests,[])
        self.bot.send_voice.assert_not_awaited()
        self.assertIsNone(caption('🙂'*510))

    async def test_concurrent_duplicate_and_changed_text_have_one_paid_attempt_and_send(self):
        entered=asyncio.Event();release=asyncio.Event()
        async def encoder(audio):entered.set();await release.wait();return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        first=asyncio.create_task(self.send());await asyncio.wait_for(entered.wait(),3)
        second=await self.send(text='Новый текст не разрешает повтор.')
        self.assertTrue(second.handled);self.assertIsNone(second.sent)
        release.set();await first
        self.assertEqual(len(self.requests),1);self.bot.send_voice.assert_awaited_once()
        self.assertIsNone((await self.send()).sent)

    async def test_unknown_telegram_delivery_never_falls_back_or_retries(self):
        self.bot.send_voice.side_effect=TimeoutError('PRIVATE_ERROR_NOT_LOGGED')
        result=await self.send()
        self.assertIsNone(result.sent);self.assertEqual(self.rows(),[('send_uncertain','voice','')])
        self.bot.send_message.assert_not_awaited()
        self.delivery.recover();await self.send()
        self.bot.send_voice.assert_awaited_once();self.assertEqual(len(self.requests),1)

    async def test_cancel_after_send_started_keeps_uncertain_and_cost(self):
        entered=asyncio.Event()
        async def send(**kwargs):entered.set();await asyncio.Future()
        self.bot.send_voice.side_effect=send
        task=asyncio.create_task(self.send());await asyncio.wait_for(entered.wait(),3);task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual(self.rows(),[('send_uncertain','voice','')]);self.assertEqual(len(self.charges()),1)
        self.bot.send_message.assert_not_awaited()

    async def test_encoder_error_uses_one_guarded_text_send_but_keeps_paid_debit(self):
        self.encoder.side_effect=SpeechError('speech_invalid_audio')
        result=await self.send()
        self.assertEqual(result.sent.message_id,71);self.bot.send_voice.assert_not_awaited()
        self.assertEqual(self.rows(),[('sent','text','')]);self.assertEqual(len(self.charges()),1)
        await self.send();self.bot.send_message.assert_awaited_once()

    async def test_damaged_or_prior_paid_ledger_is_not_text_fallback(self):
        self.budget.reserve(101,answer_identity(self.one,(1,2)),'Точный безопасный ответ.')
        self.assertIsNone((await self.send()).sent)
        self.assertEqual(self.requests,[]);self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.rows(),[('cancelled','','')])

    async def test_budget_refusal_falls_back_without_a_new_paid_attempt(self):
        self.budget.monthly_limit=1
        result=await self.send()
        self.assertEqual(result.sent.message_id,71);self.assertEqual(self.requests,[])
        self.bot.send_voice.assert_not_awaited()

    async def test_final_authorize_await_cannot_refresh_invalid_original_lease(self):
        async def authorize():
            if self.rights.await_count>1:self.allowed=False
            return True
        self.rights.side_effect=authorize
        result=await self.send()
        self.assertIsNone(result.sent);self.bot.send_voice.assert_not_awaited();self.bot.send_message.assert_not_awaited()
        self.assertEqual(self.rows(),[('cancelled','','')])

    async def test_preference_revoked_during_encoding_cancels_and_clears(self):
        async def encoder(audio):
            self.delivery.configure(self.one,enabled=False,expected_revision=1)
            return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        self.assertIsNone((await self.send()).sent)
        self.bot.send_voice.assert_not_awaited();self.assertEqual(self.rows(),[('cancelled','','')])

    async def test_archive_write_failure_after_ack_does_not_change_delivery_or_retry(self):
        original=self.delivery.finish
        self.delivery.finish=lambda *args,**kwargs:(_ for _ in ()).throw(BusinessSpeechError())
        result=await self.send();self.assertEqual(result.sent.message_id,70)
        self.delivery.finish=original;self.delivery.recover()
        await self.send();self.bot.send_voice.assert_awaited_once()
        self.assertEqual(self.rows(),[('send_uncertain','voice','')])

    async def test_owner_playback_and_business_share_single_limit(self):
        await self.speech.speak(101,'17','Ответ владельцу',current=lambda:True)
        used=self.charges()[0][1];self.budget.monthly_limit=used+1
        result=await self.send()
        self.assertEqual(result.sent.message_id,71);self.assertEqual(len(self.requests),1)
        self.assertEqual(len(self.charges()),1)

    async def test_restart_cancels_prepared_body_without_replaying_paid_or_send(self):
        pref=self.delivery.preference(self.one)
        self.delivery.prepare(self.one,(1,2),'Синтетический текст',pref,'a'*64)
        self.delivery.recover()
        self.assertEqual(self.rows(),[('cancelled','','')])
        await self.send();self.assertEqual(self.requests,[]);self.bot.send_voice.assert_not_awaited()

    async def test_privacy_source_clear_erases_body_but_keeps_tombstone(self):
        pref=self.delivery.preference(self.one)
        lease=self.delivery.prepare(self.one,(1,2),'Синтетический текст',pref,'a'*64)
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            db.execute("UPDATE dialog_memory SET excluded=1 WHERE connection_id='business-A' AND chat_id=202")
        self.assertFalse(self.delivery.current(lease));self.assertEqual(self.rows(),[('cancelled','','')])

    async def test_preference_cas_scopes_and_auto_off_unchanged(self):
        storage.set_setting('auto_reply_enabled','0')
        with self.assertRaises(BusinessSpeechError):self.delivery.configure(self.one,enabled=False,expected_revision=0)
        self.delivery.configure(self.one,enabled=False,expected_revision=1)
        self.assertFalse(self.delivery.preference(self.other).enabled)
        self.assertEqual(storage.get_setting('auto_reply_enabled'),'0')


if __name__=='__main__':unittest.main()
