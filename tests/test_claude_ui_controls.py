"""Independent synthetic regressions for control CAS, auth leases and UI scale."""
from contextlib import closing
from collections.abc import Mapping
import sqlite3
import unittest
from unittest.mock import patch

import test_miniapp_service as fixture
from dialog_memory import DialogKey
from miniapp_auth import MiniAppError, Sessions
from test_miniapp_auth import TOKEN, STAMP, signed


class PointLookupOnly(Mapping):
    """Observe cache hits without tying algorithmic cost to host wall time."""

    def __init__(self, values):
        self._values = dict(values)
        self.point_reads = 0

    def __getitem__(self, key):
        self.point_reads += 1
        return self._values[key]

    def __contains__(self, key):
        self.point_reads += 1
        return key in self._values

    def __len__(self):
        return len(self._values)

    def __iter__(self):
        raise AssertionError('An existing opaque-token lookup must not enumerate the index')

    keys = items = values = __iter__


class OwnerControlTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action

    async def test_c9_memory_progress_does_not_cancel_control_but_fences_memory_clear(self):
        data,_=await self.service.screen(self.identity,'dialogs')
        item=data['items'][0]
        control=item.get('control_revision',item['revision'])
        self.service.dialogs.remember(self.key,55,'human','Новое сообщение')
        await self.action('dialog.grok_stop',{'id':item['id']},control)
        data,_=await self.service.screen(self.identity,'dialogs',{'id':item['id']})
        item=data['dialog']
        self.service.dialogs.remember(self.key,56,'human','Ещё одно')
        await self.action('dialog.set_excluded',{'id':item['id'],'excluded':False},item.get('control_revision',item['revision']))
        data,_=await self.service.screen(self.identity,'dialogs',{'id':item['id']})
        item=data['dialog']
        self.service.dialogs.remember(self.key,57,'human','Не удалять')
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('dialog.memory_clear',{'id':item['id']},item['revision'],confirm=True)

    async def test_n4_mail_refresh_does_not_cancel_emergency_pause(self):
        data,version=await self.service.screen(self.identity,'settings')
        pause_revision=data.get('pause_revision',version)
        await self.service.screen(self.identity,'mail')
        await self.action('secretary.set_enabled',{'enabled':False},pause_revision)
        self.assertFalse((await self.service.screen(self.identity,'settings'))[0]['enabled'])

    async def test_c10_two_hundred_fifty_dialogs_have_searchable_pages(self):
        with closing(self.connect()) as db,db:
            db.executemany('INSERT INTO dialog_memory(owner_id,connection_id,chat_id,label,username) VALUES(101,?,?,?,?)',
                [('synthetic_connection',500+i,'Студент '+str(i),'student_'+str(i)) for i in range(250)])
        for screen in ('archive','personalization'):
            page,_=await self.service.screen(self.identity,screen)
            self.assertLessEqual(len(page['recipients']),30)
            self.assertIsNotNone(page['next_offset'])
            searched,_=await self.service.screen(self.identity,screen,{'query':'@student_249'})
            self.assertEqual([p['username'] for p in searched['recipients']],['student_249'])

    async def test_n6_reverse_index_avoids_scanning_every_opaque_record(self):
        # This is the warm, unexpired hit path; expiry/rebuild is separate from
        # the reverse-index complexity contract and has its own regressions.
        with patch('miniapp_service.time.time', return_value=self.identity.expires_at - 1):
            tokens=[self.service.opaque(self.identity,'synthetic',i) for i in range(5000)]
            ids = PointLookupOnly(self.service.ids)
            reverse = PointLookupOnly(self.service._id_reverse)
            self.service.ids = ids
            self.service._id_reverse = reverse
            # The contents are the already-built index; replacing the observing
            # wrapper must not itself request the intentional cold rebuild.
            self.service._indexed_ids = ids
            for i in range(8000):
                before = ids.point_reads + reverse.point_reads
                self.assertEqual(self.service.opaque(self.identity,'synthetic',i%5000),tokens[i%5000])
                self.assertLessEqual(ids.point_reads + reverse.point_reads - before, 6)


class OwnerSessionTests(unittest.TestCase):
    def test_n5_ninth_authorized_launch_replaces_oldest_lease(self):
        sessions=Sessions(TOKEN,999,lambda:101,clock=lambda:STAMP)
        tokens=[sessions.exchange(signed(query=str(i)))[0] for i in range(9)]
        self.assertEqual(len(sessions._sessions),8)
        with self.assertRaises(MiniAppError):sessions.get(tokens[0])
        self.assertEqual(sessions.get(tokens[-1]).user_id,101)
        with self.assertRaisesRegex(MiniAppError,'expired_session'):
            sessions.exchange(signed(query='0'))


if __name__=='__main__':unittest.main()
