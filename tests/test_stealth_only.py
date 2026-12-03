"""Single presentation mode never switches on private facts or reply authority."""
import asyncio
import os
import unittest
from unittest.mock import patch

from dialog_request import DialogRequest
from personalization import stealth_only, PersonalizationError
from personalization_runtime import PersonalizedRuntimeMixin
from privacy_vault import PrivacyVault
from private_reply_policy import prepare_private_request
import test_personalization as policy_fixture
import test_personalized_runtime as runtime_fixture
import test_reply_timing_runtime as timing_fixture
import test_personalization_service as service_fixture


class StealthOnlyPolicyTests(unittest.TestCase):
    setUp=policy_fixture.PersonalizationTests.setUp

    def test_strict_flag_and_effective_settings_preserve_legacy_on_unrelated_write(self):
        self.store.configure_global(101,expected_revision=0,enabled=False,
                                    global_stealth=False,signature_enabled=True)
        with patch.dict(os.environ,SECRETARY_STEALTH_ONLY='1'):
            self.assertTrue(stealth_only())
            settings=self.store.global_settings(101)
            self.assertTrue(settings.global_stealth);self.assertFalse(settings.signature_enabled)
            self.assertFalse(settings.enabled)
            self.store.configure_global(101,expected_revision=1,stealth_wait_seconds=45)
            self.assertTrue(self.store.global_reply_timing(101).global_stealth)
            for change in ({'global_stealth':False},{'signature_enabled':True}):
                with self.assertRaisesRegex(PersonalizationError,'stealth_only'):
                    self.store.configure_global(101,expected_revision=2,**change)
        with patch.dict(os.environ,SECRETARY_STEALTH_ONLY='0'):
            settings=self.store.global_settings(101)
            self.assertFalse(settings.global_stealth);self.assertTrue(settings.signature_enabled)
            self.assertEqual(settings.stealth_wait_seconds,45)
        for value in ('true','', '2'):
            with patch.dict(os.environ,SECRETARY_STEALTH_ONLY=value):
                with self.assertRaisesRegex(PersonalizationError,'configuration'):stealth_only()

    def test_disabled_or_absent_personalization_still_uses_presentation_only(self):
        mixin=PersonalizedRuntimeMixin()
        snapshot=self.memory.snapshot(self.one)
        policy=self.store.snapshot(self.one)
        request=DialogRequest('Синтетический вопрос',privacy_facts=())
        with patch.dict(os.environ,SECRETARY_STEALTH_ONLY='1'):
            for selected in (None,policy):
                actual=mixin._personal_request(request,snapshot,selected,None)
                self.assertTrue(actual.stealth)
                self.assertTrue(mixin._actual_stealth(None,selected))
                self.assertTrue(mixin._signature_hidden(None,selected))
                self.assertEqual(actual.personalization,'')
                self.assertEqual(actual.privacy_facts,())
            self.assertFalse(self.store.snapshot(self.one).enabled)

    def test_flag_does_not_activate_selected_private_fact_or_mutate_lease(self):
        vault=PrivacyVault()
        vault.put_fact(101,'business-A',label='Синтетика',text='PRIVATE_SYNTHETIC_CANARY',
            level='selected',allowed_chat_ids=(202,),expected_revision=0)
        before=vault.snapshot(self.one)
        self.assertFalse(before.stealth);self.assertEqual(before.facts,())
        mixin=PersonalizedRuntimeMixin()
        with patch.dict(os.environ,SECRETARY_STEALTH_ONLY='1'):
            lease=vault.snapshot(self.one)
            request=prepare_private_request(DialogRequest('Помоги'),(),lease)
            actual=mixin._personal_request(request,self.memory.snapshot(self.one),self.store.snapshot(self.one),lease)
            self.assertTrue(actual.stealth)
            self.assertNotIn('PRIVATE_SYNTHETIC_CANARY',actual.payload())
            self.assertEqual(vault.snapshot(self.one),before)
            self.assertTrue(vault.is_current(before))


class StealthOnlyRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        flag=patch.dict(os.environ,SECRETARY_STEALTH_ONLY='1')
        flag.start();self.addCleanup(flag.stop)
        await runtime_fixture.PersonalizedRuntimeTests.asyncSetUp(self)

    new_runtime=runtime_fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime=runtime_fixture.PersonalizedRuntimeTests.cleanup_runtime
    result=runtime_fixture.PersonalizedRuntimeTests.result
    event=runtime_fixture.PersonalizedRuntimeTests.event
    emit=runtime_fixture.PersonalizedRuntimeTests.emit
    intake=runtime_fixture.PersonalizedRuntimeTests.intake
    settle=runtime_fixture.PersonalizedRuntimeTests.settle
    wait_until=runtime_fixture.PersonalizedRuntimeTests.wait_until
    replies=runtime_fixture.PersonalizedRuntimeTests.replies
    notices=runtime_fixture.PersonalizedRuntimeTests.notices
    advance=runtime_fixture.PersonalizedRuntimeTests.advance
    flush=runtime_fixture.PersonalizedRuntimeTests.flush
    key=runtime_fixture.PersonalizedRuntimeTests.key
    change=runtime_fixture.PersonalizedRuntimeTests.change
    global_change=runtime_fixture.PersonalizedRuntimeTests.global_change
    timing=timing_fixture.ReplyTimingRuntimeTests.timing

    async def test_stealth_wait_and_owner_pause_use_local_overrides_when_style_disabled(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.memory.ensure_dialog(self.key(303),'Synthetic')
        self.timing(normal_wait_seconds=1,stealth_wait_seconds=20,burst_seconds=0,
                    normal_owner_pause_seconds=1,stealth_owner_pause_seconds=30)
        self.timing(chat=202,stealth_wait_seconds=10,stealth_owner_pause_seconds=15)
        self.global_change(enabled=False)
        self.assertEqual(self.runtime._owner_pause_seconds(101,('connection-a',202)),15)
        self.assertEqual(self.runtime._owner_pause_seconds(101,('connection-a',303)),30)
        await self.emit(self.event());await self.intake()
        self.advance(9);await asyncio.sleep(.015);self.dialog_ai.assert_not_awaited()
        self.advance(1);await self.settle()
        self.assertEqual(len(self.replies()),1)
        self.assertTrue(self.dialog_ai.await_args.args[0].stealth)
        self.assertNotIn('— AI помощник',self.replies()[0]['text'])

    async def test_global_auto_pause_still_dominates_local_enable(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.timing(auto_enabled=False,stealth_wait_seconds=0,burst_seconds=0)
        self.timing(chat=202,auto_enabled=True)
        await self.emit(self.event());await self.flush(120)
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_explicit_person_disable_is_still_a_send_stop(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,enabled=False)
        await self.emit(self.event());await self.flush(120)
        self.dialog_ai.assert_not_awaited();self.assertEqual(self.replies(),[])

    async def test_ordinary_authority_and_owner_decisions_are_not_expanded(self):
        self.memory.ensure_dialog(self.key(),'Synthetic')
        self.personal.configure(self.key(),expected_revision=0,authority={'ordinary_reply':False})
        await self.emit(self.event());await self.flush(120)
        self.assertEqual(self.replies(),[])

    async def test_direct_identity_and_physical_disclosure_remain_honest(self):
        result=self.result(action='accept_request');result.suggested_reply='Да, приду.'
        self.dialog_ai.return_value=result
        await self.emit(self.event(text='Приди помочь перенести шкаф'));await self.flush(120)
        self.assertIn('Я ИИ-помощник',self.replies()[0]['text'])
        self.assertNotIn('Да, приду',self.replies()[0]['text'])
        self.assertEqual(len(self.personal.list_drafts(self.key())),1)


class StealthOnlyServiceTests(unittest.IsolatedAsyncioTestCase):
    setUp=service_fixture.PersonalizationServiceTests.setUp
    draft=service_fixture.PersonalizationServiceTests.draft
    request_id=service_fixture.PersonalizationServiceTests.request_id

    async def test_global_person_timing_and_settings_agree_when_style_is_off(self):
        prior=self.store.global_settings(101)
        self.store.configure_global(101,expected_revision=prior.revision,enabled=False)
        timing=self.store.global_reply_timing(101)
        self.store.configure_reply_timing(101,expected_revision=timing.revision,changes={
            'normal_wait_seconds':300,'stealth_wait_seconds':17,
            'normal_owner_pause_seconds':600,'stealth_owner_pause_seconds':23})
        with patch.dict(os.environ,SECRETARY_STEALTH_ONLY='1'):
            personal,_=await self.service.screen(self.identity,'personalization')
            self.assertTrue(personal['stealth_only'])
            self.assertFalse(personal['global']['enabled'])
            self.assertTrue(personal['global']['global_stealth'])
            self.assertFalse(personal['global']['signature_enabled'])
            for query in ({},{'id':self.service.opaque(self.identity,'dialog',self.key)}):
                view,_=await self.service.screen(self.identity,'timing',query)
                self.assertEqual(view['effective']['mode'],'stealth')
                self.assertEqual(view['effective']['active_wait_seconds'],17)
                self.assertEqual(view['effective']['active_owner_pause_seconds'],23)
            settings,_=await self.service.screen(self.identity,'settings')
            self.assertTrue(settings['stealth_only'])
            self.assertEqual(settings['owner_pause_seconds'],23)


if __name__=='__main__':unittest.main()
