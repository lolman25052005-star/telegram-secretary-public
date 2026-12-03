"""Temporary database and deterministic pause/resume races; no real transport."""
import asyncio
from types import SimpleNamespace
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from dialog_memory import OwnerCommand
import test_business_runtime as fixture

# Full discovery imports main inside temporary config/module aliases. Use the
# exact control/storage objects retained by that callback fixture, rather than
# importing another copy that still points at the default database.
storage = fixture.storage
control = fixture.runtime_module.secretary_control


class ControlStorageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        db = patch.object(storage, 'DB_PATH', Path(temporary.name)/'synthetic.db')
        db.start(); self.addCleanup(db.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', '101')
        self.command = OwnerCommand(999, 101, 101, 10)

    def test_persisted_pause_resume_and_old_commands_cannot_reenable(self):
        self.assertTrue(control.enabled())
        self.assertTrue(control.apply_control(self.command, False, now=100))
        self.assertFalse(control.enabled())
        self.assertTrue(control.suppress_event(101))
        self.assertFalse(control.apply_control(self.command, True, now=101))
        self.assertTrue(control.apply_control(replace(self.command,message_id=11), True, now=102))
        self.assertTrue(control.enabled())
        self.assertTrue(control.suppress_event(101))
        self.assertTrue(control.suppress_event(102))
        self.assertFalse(control.suppress_event(103))
        self.assertFalse(control.apply_control(self.command, False, now=103))
        self.assertTrue(control.enabled())

    def test_repeated_enable_does_not_move_the_backlog_boundary(self):
        control.apply_control(self.command, False, now=100)
        control.apply_control(replace(self.command,message_id=11), True, now=101)
        control.apply_control(replace(self.command,message_id=12), True, now=102)
        self.assertEqual(storage.get_setting('secretary_resumed_at'), '101')

    def test_foreign_owner_and_invalid_identity_cannot_change_settings(self):
        for bad in (replace(self.command,owner_id=202),replace(self.command,chat_id=202),
                    replace(self.command,message_id=True),replace(self.command,bot_id=0)):
            self.assertFalse(control.apply_control(bad, False, now=100))
        self.assertTrue(control.enabled())
        storage.set_setting('owner_user_id', '202')
        self.assertFalse(control.apply_control(self.command, False, now=100))


class ControlRuntimeTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixture.BusinessDispatchTests.asyncSetUp
    new_runtime = fixture.BusinessDispatchTests.new_runtime
    cleanup_runtime = fixture.BusinessDispatchTests.cleanup_runtime
    event = fixture.BusinessDispatchTests.event
    emit = fixture.BusinessDispatchTests.emit
    settle = fixture.BusinessDispatchTests.settle
    replies = fixture.BusinessDispatchTests.replies
    notices = fixture.BusinessDispatchTests.notices

    def switch(self, value, number):
        self.assertTrue(control.apply_control(OwnerCommand(999,101,101,number),value,now=self.now))
        self.runtime.reply_control_changed(101)

    async def test_pause_during_connection_then_resume_preserves_archive_without_reply(self):
        self.assertTrue(await self.runtime._trusted_connection(SimpleNamespace(bot=self.bot), 'connection-a'))
        entered, release = asyncio.Event(), asyncio.Event()
        async def connection(_):
            entered.set()
            await release.wait()
            return self.connection
        self.bot.get_business_connection.side_effect = connection
        try:
            await self.emit(self.event())
            await asyncio.wait_for(entered.wait(), 2)
            self.switch(False, 10)
            self.switch(True, 11)
        finally:
            release.set()
        await self.settle()
        self.analyze.assert_not_called()
        self.assertEqual(self.replies(), [])
        self.assertIsNotNone(storage.get_message(202,1))

    async def test_input_during_pause_cannot_reply_after_fast_resume(self):
        self.assertTrue(await self.runtime._trusted_connection(SimpleNamespace(bot=self.bot), 'connection-a'))
        self.switch(False,10)
        await self.emit(self.event())
        self.switch(True,11)
        await self.settle()
        self.analyze.assert_not_called()
        self.assertEqual(self.replies(), [])
        self.assertIsNotNone(storage.get_message(202,1))
        self.now += 1
        await self.emit(self.event(2,'Новый вопрос после включения?'))
        await self.settle()
        self.assertEqual(len(self.replies()),1)

    async def test_pause_invalidates_started_ai_even_if_resumed_before_completion(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def analyze(_):
            entered.set()
            await release.wait()
            return fixture.analysis()
        self.runtime.analyze = None
        self.runtime.analyze_async = analyze
        try:
            await self.emit(self.event())
            await asyncio.wait_for(entered.wait(),2)
            self.switch(False,10)
            self.switch(True,11)
        finally:
            release.set()
        await self.settle()
        self.assertEqual(self.replies(),[])
        self.assertIsNotNone(storage.get_message(202,1))
