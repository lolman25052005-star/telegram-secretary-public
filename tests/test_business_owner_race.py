"""Read-only-source regression: temporary SQLite and controlled async Telegram stub."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import Chat, Message, User

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import storage
from business_runtime import BusinessRuntime, ReplyPolicy
from voice_pipeline import VoicePolicy


class ConnectionOwnerChangeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storage, 'DB_PATH', Path(self.temp.name) / 'synthetic.db')
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        self.entered, self.release = asyncio.Event(), asyncio.Event()
        async def connection(_connection_id):
            self.entered.set()
            await self.release.wait()
            return SimpleNamespace(id='synthetic-connection', is_enabled=True,
                                   user=SimpleNamespace(id=101),
                                   rights=SimpleNamespace(can_reply=True))
        self.context = SimpleNamespace(bot=SimpleNamespace(get_business_connection=connection))
        self.edited = AsyncMock()
        self.runtime = BusinessRuntime(analyze=Mock(side_effect=AssertionError('No AI allowed')),
            archive=AsyncMock(), notify=AsyncMock(), edited=self.edited, deleted=AsyncMock(),
            policy=ReplyPolicy(), voice_policy=VoicePolicy(enabled=False))
        self.addAsyncCleanup(self.runtime.close)

    async def test_unchanged_owner_connection_is_allowed(self):
        self.release.set()
        self.assertTrue(await self.runtime._trusted_connection(self.context, 'synthetic-connection'))

    async def test_owner_change_during_connection_lookup_must_revoke_result(self):
        task = asyncio.create_task(self.runtime._trusted_connection(self.context, 'synthetic-connection'))
        await self.entered.wait()
        storage.set_setting('owner_user_id', 303)
        self.release.set()
        self.assertFalse(await task)

    async def test_removed_owner_during_reply_rights_lookup_must_revoke_result(self):
        task = asyncio.create_task(self.runtime._trusted_connection(
            self.context, 'synthetic-connection', require_reply=True))
        await self.entered.wait()
        storage.set_setting('owner_user_id', '')
        self.release.set()
        self.assertFalse(await task)

    async def test_stale_lookup_must_not_dispatch_edited_archive_callback(self):
        state = self.runtime._state(('synthetic-connection', 202))
        task = asyncio.create_task(self.runtime._ingest(
            'edit', SimpleNamespace(), SimpleNamespace(), self.context, state, 0, 1))
        await self.entered.wait()
        storage.set_setting('owner_user_id', 303)
        self.release.set()
        await task
        self.edited.assert_not_awaited()

    async def test_stable_lookup_dispatches_edited_archive_callback(self):
        self.release.set()
        state = self.runtime._state(('synthetic-connection', 202))
        update = SimpleNamespace()
        await self.runtime._ingest('edit', SimpleNamespace(), update, self.context, state, 0, 1)
        self.edited.assert_awaited_once()
        self.assertEqual(self.edited.await_args.args, (update, self.context))
        self.assertEqual(self.edited.await_args.kwargs['expected_owner'], 101)
        guard = self.edited.await_args.kwargs['owner_guard']
        self.assertTrue(guard())
        storage.set_setting('owner_user_id', 303)
        self.assertFalse(guard())

    async def test_stale_new_message_is_not_archived_or_analyzed(self):
        state = self.runtime._state(('synthetic-connection', 202))
        event = Message(1, datetime.now(timezone.utc), Chat(202, 'private'),
                        from_user=User(202, 'Synthetic sender', is_bot=False),
                        text='Synthetic meeting question?', business_connection_id=state.key[0])
        task = asyncio.create_task(self.runtime._ingest(
            'message', event, SimpleNamespace(), self.context, state, 0, 1))
        await self.entered.wait()
        storage.set_setting('owner_user_id', 303)
        self.release.set()
        await task
        self.assertIsNone(storage.get_message(202, 1))
        self.runtime.analyze.assert_not_called()
        self.runtime.archive.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
