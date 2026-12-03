"""Synthetic owner-selected private attachment, target binding and no replays."""
from contextlib import closing
import unittest
from unittest.mock import AsyncMock, patch

import storage
import test_file_service as fixture
from dialog_memory import DialogKey
from file_request_review import FileRequestReviews
from miniapp_auth import MiniAppError


class FileRequestReviewTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.FileServiceTests.setUp
    connection = fixture.FileServiceTests.connection
    request_id = fixture.FileServiceTests.request_id
    action = fixture.FileServiceTests.action
    add = fixture.FileServiceTests.add
    detail = fixture.FileServiceTests.detail
    recipient = fixture.FileServiceTests.recipient

    def request(self):
        text='Пришли мне файл Synthetic.txt из Gmail'
        storage.save_message(self.key.connection_id,self.key.chat_id,100,self.key.chat_id,
            'Synthetic',None,text,None,None)
        snap=self.service.dialogs.export_snapshot(self.key)
        review=FileRequestReviews(self.connect).create(self.key,100,'Synthetic.txt','gmail',
            control_revision=snap.control_revision)
        return self.service.opaque(self.identity,'file_request',review)

    async def prepared(self):
        other=DialogKey(self.owner,self.key.connection_id,303)
        self.service.dialogs.ensure_dialog(other,'Synthetic source')
        opaque,archive,_=self.add(key=other)
        review=self.request()
        _,version=await self.detail(opaque)
        return {'id':opaque,'recipient_id':self.recipient(),'review_id':review},version,archive

    async def test_pending_owner_card_and_explicit_selection_send_exact_file_once(self):
        payload,version,archive=await self.prepared()
        result,_=await self.service.screen(self.identity,'files',{'request':payload['review_id']})
        self.assertEqual(result['request']['filename'],'Synthetic.txt')
        self.assertEqual(result['request']['recipient_id'],self.recipient())
        self.application.bot.send_document.assert_not_awaited()
        sent=await self.action('file.send',payload,version)
        self.assertEqual(sent['delivery_state'],'sent')
        self.assertEqual(self.application.bot.send_document.await_args.kwargs['document'],archive.read_bytes())
        self.assertEqual(self.application.bot.send_document.await_args.kwargs['chat_id'],self.key.chat_id)
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('file.send',payload,version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_different_recipient_rejected_before_private_bytes(self):
        payload,version,_=await self.prepared()
        payload['recipient_id']=self.recipient(DialogKey(self.owner,self.key.connection_id,303))
        with patch('file_service.archived_bytes',new=AsyncMock()) as reader:
            with self.assertRaisesRegex(MiniAppError,'stale'):
                await self.action('file.send',payload,version)
            reader.assert_not_awaited()
        self.application.bot.send_document.assert_not_awaited()

    async def test_deleted_request_rejected_before_private_bytes(self):
        payload,version,_=await self.prepared()
        storage.mark_deleted(self.key.chat_id,100)
        with patch('file_service.archived_bytes',new=AsyncMock()) as reader:
            with self.assertRaisesRegex(MiniAppError,'stale'):
                await self.action('file.send',payload,version)
            reader.assert_not_awaited()

    async def test_revocation_at_final_send_boundary_is_not_sent(self):
        payload,version,_=await self.prepared()
        import asyncio
        original=asyncio.wait_for
        async def changed(coroutine,timeout):
            if timeout==35: storage.mark_deleted(self.key.chat_id,100)
            return await original(coroutine,timeout)
        with patch('file_service.asyncio.wait_for',side_effect=changed):
            with self.assertRaisesRegex(MiniAppError,'stale'):
                await self.action('file.send',payload,version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_uncertain_file_delivery_never_reopens_owner_request(self):
        payload,version,_=await self.prepared()
        self.application.bot.send_document.side_effect=TimeoutError('synthetic')
        result=await self.action('file.send',payload,version)
        self.assertEqual(result['delivery_state'],'unknown')
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('file.send',payload,version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_rejection_and_foreign_owner_do_not_send(self):
        payload,version,_=await self.prepared()
        await self.action('file.request_reject',{'review_id':payload['review_id']},0)
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('file.send',payload,version)
        with self.assertRaisesRegex(MiniAppError,'unauthorized'):
            FileRequestReviews(self.connect).pending(999)
        self.application.bot.send_document.assert_not_awaited()


if __name__ == '__main__': unittest.main()
