"""Owner/session-scoped API actions and manual draft independence; offline."""
from dataclasses import replace
from unittest.mock import Mock
import unittest

import test_personalization_service as fixture
from miniapp_auth import MiniAppError


class ReplyTimingServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.PersonalizationServiceTests.setUp
    request_id=fixture.PersonalizationServiceTests.request_id
    action=fixture.PersonalizationServiceTests.action
    change_owner=fixture.PersonalizationServiceTests.change_owner
    draft=fixture.PersonalizationServiceTests.draft
    view=fixture.PersonalizationServiceTests.view
    send=fixture.PersonalizationServiceTests.send
    state=fixture.PersonalizationServiceTests.state

    async def timing(self, selected=False):
        query={'id':self.service.opaque(self.identity,'dialog',self.key)} if selected else {}
        return await self.service.screen(self.identity,'timing',query)

    async def configure(self,**changes):
        _,revision=await self.timing()
        return await self.action('timing.configure',changes,revision)

    async def test_global_and_person_view_contract_uses_opaque_ids_and_safe_numbers(self):
        global_view,rev=await self.timing()
        self.assertTrue(global_view['configured']);self.assertLess(rev,2**53)
        self.assertEqual(global_view['limits']['burst_max'],60)
        self.assertEqual(global_view['limits']['wait_max'],3600)
        view,local=await self.timing(True)
        self.assertEqual(view['global_revision'],rev)
        self.assertEqual(view['effective']['mode'],'normal')
        self.assertTrue(all(v is None for v in view['overrides'].values()))
        self.assertNotIn('connection_id',repr(view));self.assertNotIn('chat_id',repr(view))

    async def test_global_timing_reports_active_stealth_instead_of_silently_selecting_normal(self):
        prior=self.store.global_settings(101)
        self.store.configure_global(101,expected_revision=prior.revision,global_stealth=True)
        view,_=await self.timing()
        self.assertEqual(view['effective']['mode'],'stealth')
        self.assertEqual(view['effective']['active_wait_seconds'],120)

    async def test_configure_uses_timing_only_callback_and_preserves_draft(self):
        runtime=Mock();self.application.bot_data['business_runtime']=runtime
        await self.configure(auto_enabled=False,normal_wait_seconds=0,burst_seconds=0)
        runtime.reply_timing_changed.assert_called_once_with(101,connection_id=None,chat_id=None)
        runtime.reply_control_changed.assert_not_called()
        self.assertTrue(self.store.is_current(self.lease))
        result=await self.send()
        self.assertEqual(result['delivery_state'],'sent')

    async def test_person_action_requires_both_current_effective_and_global_revision(self):
        view,rev=await self.timing(True)
        await self.configure(burst_seconds=1)
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('timing.configure',{'id':view['id'],'global_revision':view['global_revision'],
                'normal_wait_seconds':0},rev)
        self.assertIsNone(self.store.reply_timing(self.key).overrides['normal_wait_seconds'])

    async def test_person_null_restores_actual_global_values(self):
        await self.configure(normal_wait_seconds=10,stealth_wait_seconds=3,burst_seconds=2)
        view,rev=await self.timing(True)
        runtime=Mock();self.application.bot_data['business_runtime']=runtime
        await self.action('timing.configure',{'id':view['id'],'global_revision':view['global_revision'],
            'normal_wait_seconds':0,'burst_seconds':0},rev)
        runtime.reply_timing_changed.assert_called_once_with(101,
            connection_id=self.key.connection_id,chat_id=self.key.chat_id)
        view,rev=await self.timing(True)
        self.assertEqual(view['effective']['normal_wait_seconds'],0)
        await self.action('timing.configure',{'id':view['id'],'global_revision':view['global_revision'],
            'normal_wait_seconds':None,'stealth_wait_seconds':None,'burst_seconds':None,'auto_enabled':None},rev)
        view,_=await self.timing(True)
        self.assertEqual(view['effective']['normal_wait_seconds'],10)
        self.assertEqual(view['effective']['burst_seconds'],2)

    async def test_settings_and_personalization_display_actual_timing(self):
        await self.configure(auto_enabled=False,normal_wait_seconds=31,stealth_wait_seconds=7,burst_seconds=0,
                             normal_owner_pause_seconds=19,stealth_owner_pause_seconds=0)
        settings,_=await self.service.screen(self.identity,'settings')
        personal,_=await self.service.screen(self.identity,'personalization')
        self.assertEqual((settings['normal_wait_seconds'],settings['stealth_wait_seconds'],settings['reply_delay_seconds']),(31,7,0))
        self.assertFalse(settings['auto_reply_enabled'])
        self.assertEqual(personal['global']['stealth_wait_seconds'],7)
        self.assertFalse(personal['global']['timing_auto_enabled'])
        self.assertEqual(settings['owner_pause_seconds'],19)
        self.assertEqual(personal['global']['normal_owner_pause_seconds'],19)
        self.assertEqual(personal['global']['stealth_owner_pause_seconds'],0)
        prior=self.store.global_settings(101)
        self.store.configure_global(101,expected_revision=prior.revision,global_stealth=True)
        screen,_=await self.timing()
        self.assertEqual(screen['effective']['active_owner_pause_seconds'],0)
        self.assertEqual((await self.service.screen(self.identity,'settings'))[0]['owner_pause_seconds'],0)

    async def test_cross_session_recipient_id_and_revoked_owner_fail_closed(self):
        view,rev=await self.timing(True)
        other=replace(self.identity,session_id='B'*43)
        with self.assertRaises(MiniAppError):
            await self.service.action(other,'timing.configure',{'id':view['id'],
                'global_revision':view['global_revision'],'auto_enabled':False},rev,self.request_id())
        self.change_owner()
        with self.assertRaisesRegex(MiniAppError,'unauthorized'):
            await self.configure(auto_enabled=False)

    async def test_unrecognized_or_malformed_input_does_not_mutate(self):
        before=self.store.global_reply_timing(101)
        for payload in ({'id':'','auto_enabled':False},{'auto_enabled':0},
                        {'normal_wait_seconds':-1},{'burst_seconds':0.5},
                        {'enabled':False},{'auto_enabled':None},{}):
            with self.subTest(payload=payload),self.assertRaises(MiniAppError):
                _,rev=await self.timing()
                await self.action('timing.configure',payload,rev)
        self.assertEqual(self.store.global_reply_timing(101),before)

    async def test_emergency_pause_warning_is_independent_and_never_unpaused(self):
        import storage
        storage.set_setting('auto_reply_enabled','0')
        await self.configure(auto_enabled=True,normal_wait_seconds=0,burst_seconds=0)
        view,_=await self.timing()
        self.assertTrue(view['blocked_by_emergency_pause'])
        self.assertEqual(storage.get_setting('auto_reply_enabled'),'0')
