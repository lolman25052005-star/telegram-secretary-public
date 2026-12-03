"""Actual PTB ingestion/Business pipeline with synthetic TTS and no network."""
from contextlib import closing
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from business_speech import BusinessSpeech
from business_speech_store import BusinessSpeechStore,LABEL
from speech_output import pcm_audio
from speech_telegram import EncodedVoice
import test_personalized_runtime as fixture


class BusinessSpeechRuntimeTests(unittest.IsolatedAsyncioTestCase):
    new_runtime=fixture.PersonalizedRuntimeTests.new_runtime
    result=fixture.PersonalizedRuntimeTests.result
    event=fixture.PersonalizedRuntimeTests.event
    advance=fixture.PersonalizedRuntimeTests.advance
    flush=fixture.PersonalizedRuntimeTests.flush
    cleanup_runtime=fixture.PersonalizedRuntimeTests.cleanup_runtime
    emit=fixture.PersonalizedRuntimeTests.emit
    settle=fixture.PersonalizedRuntimeTests.settle
    replies=fixture.PersonalizedRuntimeTests.replies
    notices=fixture.PersonalizedRuntimeTests.notices
    wait_until=fixture.PersonalizedRuntimeTests.wait_until
    intake=fixture.PersonalizedRuntimeTests.intake
    key=fixture.PersonalizedRuntimeTests.key
    change=fixture.PersonalizedRuntimeTests.change

    async def asyncSetUp(self):
        await fixture.PersonalizedRuntimeTests.asyncSetUp(self)
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.voice_store=BusinessSpeechStore(lambda:sqlite3.connect(fixture.storage.DB_PATH),clock=lambda:self.now)
        self.voice_store.configure(self.key(),enabled=True,expected_revision=0)
        self.tts=SimpleNamespace(available=True,speak=AsyncMock(return_value=pcm_audio(b'\0\0'*24000)),discard=lambda *a:None)
        self.encoder=AsyncMock(return_value=EncodedVoice(b'synthetic-audio',1))
        self.runtime.business_speech=BusinessSpeech(self.voice_store,self.tts,enabled=True,encoder=self.encoder)
        self.bot.send_voice=AsyncMock(return_value=SimpleNamespace(message_id=700))

    async def test_optin_routes_final_reply_once_and_archives_as_assistant(self):
        await self.emit(self.event());await self.flush()
        self.bot.send_voice.assert_awaited_once();self.assertEqual(self.replies(),[])
        saved=self.tts.speak.await_args.args[2]
        self.assertEqual(self.bot.send_voice.await_args.kwargs['caption'],saved+'\n\n'+LABEL)
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            row=db.execute('SELECT text,origin FROM conversation_ledger WHERE message_id=700').fetchone()
            self.assertEqual(row,(saved,'assistant_auto'))
            self.assertEqual(db.execute('SELECT count(*) FROM owner_speech_observations').fetchone()[0],0)

    async def test_auto_pause_during_tts_suppresses_voice_and_text(self):
        async def speak(*a,**kw):
            fixture.storage.set_setting('auto_reply_enabled','0')
            return pcm_audio(b'\0\0'*24000)
        self.tts.speak.side_effect=speak
        await self.emit(self.event());await self.flush()
        self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])
        self.assertEqual(fixture.storage.get_setting('auto_reply_enabled'),'0')

    async def test_final_can_reply_revocation_blocks_delivery_after_paid_tts(self):
        async def encoder(audio):
            self.connection.rights.can_reply=False
            return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        await self.emit(self.event());await self.flush()
        self.tts.speak.assert_awaited_once();self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_person_source_revocation_during_encoding_blocks_both_formats(self):
        valid=[True]
        self.runtime.person_retrieval=lambda *a:SimpleNamespace(rendered='{"synthetic":"проверенный источник"}',current=lambda:valid[0])
        async def encoder(audio):valid[0]=False;return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        await self.emit(self.event());await self.flush()
        self.tts.speak.assert_awaited_once()
        self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_physical_help_and_handoff_are_text_without_tts(self):
        self.dialog_ai.return_value=self.result(task='proposal',action='accept_request')
        await self.emit(self.event(text='Придёшь лично помочь?'));await self.flush()
        self.tts.speak.assert_not_awaited();self.bot.send_voice.assert_not_awaited()
        self.assertTrue(self.replies());self.assertIn('ИИ-помощник',self.replies()[0]['text'])

    async def test_offline_rollback_old_path_cannot_replay_claimed_input(self):
        event=self.event()
        self.bot.send_voice.side_effect=TimeoutError('synthetic')
        await self.emit(event);await self.flush()
        async def restart(service):
            old=self.runtime
            await old.close()
            self.runtime=type(old)(analyze=old.analyze,analyze_async=old.analyze_async,archive=old.archive,notify=old.notify,
                edited=old.edited,deleted=old.deleted,policy=old.policy,clock=lambda:self.now,
                monotonic=lambda:self.tick,memory=self.memory,analyze_dialog=self.dialog_ai,
                personalization=self.personal,business_speech=service)
            self.application.bot_data['business_runtime']=self.runtime
        await restart(None)  # Fresh process-equivalent old text path, CURRENT DB.
        await self.emit(event);await self.flush()
        self.assertEqual(self.replies(),[]);self.bot.send_voice.assert_awaited_once()
        self.voice_store.recover()
        await restart(BusinessSpeech(self.voice_store,self.tts,enabled=True,encoder=self.encoder))
        await self.emit(event);await self.flush()
        self.tts.speak.assert_awaited_once();self.bot.send_voice.assert_awaited_once()

    async def test_academic_revocation_during_encoding_blocks_voice_and_text(self):
        allowed=[True]
        self.runtime.academic_retrieval=lambda *a:SimpleNamespace(rendered='Синтетическая выдержка',current=lambda:allowed[0])
        async def encoder(audio):allowed[0]=False;return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        await self.emit(self.event());await self.flush()
        self.tts.speak.assert_awaited_once();self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_category_membership_change_during_encoding_cancels_saved_reply(self):
        from contact_directory import ContactDirectory
        directory=ContactDirectory(lambda:sqlite3.connect(fixture.storage.DB_PATH))
        page=directory.list_contacts(101);contact=page['items'][0]['contact_id']
        category=directory.category_save(101,name='Синтетическая категория',style='business',expected_revision=page['revision'])
        directory.category_members(101,category['category_id'],add_ids=[contact],expected_revision=category['revision'])
        async def encoder(audio):
            current=directory.list_contacts(101)
            directory.category_members(101,category['category_id'],remove_ids=[contact],expected_revision=current['revision'])
            return EncodedVoice(b'ogg',1)
        self.encoder.side_effect=encoder
        await self.emit(self.event());await self.flush()
        self.tts.speak.assert_awaited_once();self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_new_message_during_tts_invalidates_original_callback(self):
        async def speak(*args,**kwargs):
            await self.emit(self.event(2,'Новое уточнение'))
            await self.intake()
            self.assertFalse(kwargs['current']())
            fixture.storage.set_setting('auto_reply_enabled','0')
            return pcm_audio(b'\0\0'*24000)
        self.tts.speak.side_effect=speak
        await self.emit(self.event());await self.flush()
        self.bot.send_voice.assert_not_awaited();self.assertEqual(self.replies(),[])


if __name__=='__main__':unittest.main()
