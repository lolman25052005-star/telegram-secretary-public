"""Actual Business pipeline creates the owner card, with deterministic clocks."""
from types import SimpleNamespace
from contextlib import closing
import sqlite3
import unittest
from unittest.mock import patch

import owner_drafts
from owner_drafts import OwnerDraftService
import test_personalized_runtime as fixture
from test_dialog_business import storage


class OwnerDraftRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp=fixture.PersonalizedRuntimeTests.asyncSetUp
    cleanup_runtime=fixture.PersonalizedRuntimeTests.cleanup_runtime
    emit=fixture.PersonalizedRuntimeTests.emit
    settle=fixture.PersonalizedRuntimeTests.settle
    replies=fixture.PersonalizedRuntimeTests.replies
    notices=fixture.PersonalizedRuntimeTests.notices
    wait_until=fixture.PersonalizedRuntimeTests.wait_until
    intake=fixture.PersonalizedRuntimeTests.intake
    key=fixture.PersonalizedRuntimeTests.key
    change=fixture.PersonalizedRuntimeTests.change
    new_runtime=fixture.PersonalizedRuntimeTests.new_runtime
    result=fixture.PersonalizedRuntimeTests.result
    event=fixture.PersonalizedRuntimeTests.event
    advance=fixture.PersonalizedRuntimeTests.advance
    flush=fixture.PersonalizedRuntimeTests.flush
    global_change=fixture.PersonalizedRuntimeTests.global_change

    def install_cards(self):
        # Existing fixture intentionally keeps its captured storage module; bind
        # the real vault to that same temporary database, not a fake policy.
        binding=patch.dict(owner_drafts.PrivacyVault.snapshot.__globals__,storage=storage)
        binding.start();self.addCleanup(binding.stop)
        self.application.bot_data['dialog_store']=self.memory
        service=OwnerDraftService(self.application,connect=lambda:sqlite3.connect(storage.DB_PATH))
        service.store=self.personal
        service.cards.clock=lambda:self.now
        self.application.bot_data['owner_draft_service']=service
        return service

    async def test_new_business_draft_has_exact_body_source_and_actions_in_owner_chat(self):
        service=self.install_cards()
        self.dialog_ai.return_value=self.result(task='proposal',action='accept_request')
        await self.emit(self.event(text='Согласен на условия?'))
        await self.flush()
        drafts=self.personal.list_drafts(self.key())
        self.assertEqual(len(drafts),1)
        notices=self.notices()
        self.assertEqual(len(notices),1)
        self.assertIn('Согласен на условия?',notices[0]['text'])
        self.assertIn(drafts[0]['body'],notices[0]['text'])
        buttons=[button.text for row in notices[0]['reply_markup'].inline_keyboard for button in row]
        self.assertIn('Отправить',buttons)
        self.assertIn('Изменить',buttons)
        with closing(service.cards.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM owner_draft_cards WHERE message_id IS NOT NULL').fetchone()[0],1)

    async def test_owner_intervention_during_first_card_part_keeps_later_parts_inert(self):
        self.install_cards()
        result=self.result(task='proposal',action='accept_request')
        result.suggested_reply='Очень длинный вымышленный ответ. '*100
        self.dialog_ai.return_value=result
        owner_parts=[]
        async def takeover(**kwargs):
            if kwargs['chat_id']==101:
                owner_parts.append(kwargs)
                await self.emit(self.event(2,'Отвечу сам',owner=True))
                await self.intake()
            return SimpleNamespace(message_id=7000)
        self.bot.send_message.side_effect=takeover
        await self.emit(self.event(text='Согласен на условия?'))
        await self.flush()
        self.assertEqual(len(owner_parts),1)
        self.assertIsNone(owner_parts[0]['reply_markup'])
        self.assertFalse(self.replies())


if __name__=='__main__':unittest.main()

