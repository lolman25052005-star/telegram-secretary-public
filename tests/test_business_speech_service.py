from dataclasses import replace
from types import SimpleNamespace
import unittest

from business_speech import BusinessSpeech
from business_speech_store import BusinessSpeechStore
from miniapp_auth import MiniAppError
import test_miniapp_service as fixture
import storage


class BusinessSpeechServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.MiniAppServiceTests.setUp
    request_id=fixture.MiniAppServiceTests.request_id
    action=fixture.MiniAppServiceTests.action

    async def contacts(self):
        self.application.bot_data['business_speech']=BusinessSpeech(BusinessSpeechStore(self.connect),
            SimpleNamespace(available=True),enabled=True)
        return await self.service.screen(self.identity,'contacts')

    async def test_owner_optin_cas_does_not_enable_replies_or_grant_facts(self):
        storage.set_setting('auto_reply_enabled','0')
        data,revision=await self.contacts();person=data['items'][0]
        self.assertEqual(person['voice_reply'],{'available':True,'enabled':False,'revision':0})
        await self.action('contact.voice_reply',{'id':person['id'],'enabled':True,'voice_revision':0},revision)
        updated,_=await self.service.screen(self.identity,'contacts')
        self.assertTrue(updated['items'][0]['voice_reply']['enabled'])
        self.assertEqual(storage.get_setting('auto_reply_enabled'),'0')
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('contact.voice_reply',{'id':person['id'],'enabled':False,'voice_revision':0},revision)

    async def test_foreign_session_and_invalid_boolean_cannot_change_voice(self):
        data,revision=await self.contacts();person=data['items'][0]
        with self.assertRaises(MiniAppError):
            await self.service.action(replace(self.identity,session_id='B'*43),'contact.voice_reply',
                {'id':person['id'],'enabled':True,'voice_revision':0},revision,self.request_id())
        with self.assertRaises(MiniAppError):
            await self.action('contact.voice_reply',{'id':person['id'],'enabled':'true','voice_revision':0},revision)
        self.assertFalse(self.application.bot_data['business_speech'].store.preference(self.key).enabled)


if __name__=='__main__':unittest.main()
