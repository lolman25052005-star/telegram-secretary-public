"""Owner API actions reach real persistent adaptation state and stale guards."""
import unittest
import test_personalization_service as fixture
from miniapp_auth import MiniAppError


class AdaptationServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.PersonalizationServiceTests.setUp
    draft=fixture.PersonalizationServiceTests.draft
    action=fixture.PersonalizationServiceTests.action
    request_id=fixture.PersonalizationServiceTests.request_id

    async def screen(self):
        identifier=self.service.opaque(self.identity,'dialog',self.key)
        return await self.service.screen(self.identity,'personalization',{'id':identifier})

    def learn(self):
        for index in range(1,7):
            self.store.observe_owner_style(self.key,index,'синтетический короткий ответ '+str(index))

    async def test_switch_roundtrips_and_old_screen_cannot_overwrite(self):
        self.learn();data,revision=await self.screen()
        self.assertTrue(data['adaptation']['enabled'])
        await self.action('personalization.adaptation',{'id':data['id'],'enabled':False},revision)
        refreshed,current=await self.screen()
        self.assertFalse(refreshed['adaptation']['enabled'])
        with self.assertRaises(MiniAppError):
            await self.action('personalization.adaptation',{'id':data['id'],'enabled':True},revision)
        self.assertFalse(self.store.adaptation_view(self.key)['enabled'])
        with self.assertRaises(MiniAppError):
            await self.action('personalization.adaptation',{'id':data['id'],'enabled':'false'},current)

    async def test_delete_shown_example_removes_it_and_cancels_rollback(self):
        self.learn();data,revision=await self.screen()
        example=data['desired_examples'][0]
        version=data['adaptation']['version']
        await self.action('personalization.example_delete',{'id':data['id'],'example_id':example['id']},revision)
        refreshed,current=await self.screen()
        self.assertNotIn(example['id'],[row['id'] for row in refreshed['desired_examples']])
        with self.assertRaises(MiniAppError):
            await self.action('personalization.adaptation_rollback',{'id':data['id'],'version':version},current)

    async def test_visible_version_rolls_back_without_network_or_auto_send(self):
        self.learn();data,revision=await self.screen()
        version=data['adaptation']['versions'][-1]['version']
        await self.action('personalization.adaptation_rollback',{'id':data['id'],'version':version},revision)
        current,_=await self.screen()
        self.assertGreater(current['adaptation']['version'],data['adaptation']['version'])
        self.application.bot.send_message.assert_not_awaited()
