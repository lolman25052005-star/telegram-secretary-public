"""Private full-text exports with fake transport and temporary databases only."""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from owner_chat_exports import ExportError, OwnerExportStore
from owner_export_collector import OwnerExportRunner
from owner_export_delivery import deliver_ready_exports, request_report_exports
from owner_export_service import OwnerExportServiceMixin
from miniapp_auth import MiniAppError


NOW = 2_000_000_000.0
CHAT = 777
OTHER = -1001234567890


def message(number, text=None):
    return {'id':number,'date':datetime.fromtimestamp(NOW-10000+number,timezone.utc).isoformat(),
            'edit_date':None,'sender_id':123,'reply_to':None,'text':text or f'Исходное сообщение {number}',
            'media':None,'deleted':False}


class FakeTransport:
    def __init__(self, messages):
        self.values = {m['id']:dict(m) for m in messages}
        self.requested = []
        self.owner = 101

    async def owner_id(self):
        return self.owner

    async def discover(self):
        return [{'id':CHAT,'title':'Личный диалог','kind':'user'},
                {'id':OTHER,'title':'Учебная группа','kind':'group'}]

    async def validate_source(self, chat_id):
        if chat_id not in (CHAT,OTHER):
            raise AssertionError('arbitrary source')

    async def latest_at(self, chat_id, cutoff):
        return max(self.values,default=0)

    async def history_to(self, chat_id, cursor, target, limit):
        self.requested.append((chat_id,cursor,target,limit))
        return [m for mid,m in sorted(self.values.items()) if cursor < mid <= target][:limit]

    async def messages(self, chat_id, ids):
        return {mid:self.values.get(mid) for mid in ids}


class Fixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)/'private-export.sqlite'
        self.allowed = True
        self.now = NOW
        self.store = OwnerExportStore(self.path,owner_id=101,owner_guard=lambda:self.allowed,
                                     private_guard=lambda _:True,clock=lambda:self.now)
        self.store.catalog([{'id':CHAT,'title':'Личный диалог','kind':'user'},
                            {'id':OTHER,'title':'Учебная группа','kind':'group'}])
        self.store.select(CHAT,enabled=True,scheduled=True,expected=0)

    def request(self, key='first'):
        return self.store.request(CHAT,cutoff=NOW,key=key)

    def parts(self, job):
        with self.store.db() as db:
            return [dict(r) for r in db.execute('SELECT * FROM export_parts WHERE job_id=? ORDER BY part',(job,))]


class StoreTests(Fixture,unittest.TestCase):
    def test_academic_rotation_retains_old_copy_until_verified_delivery(self):
        self.store.select(OTHER,enabled=True,scheduled=True,expected=1)
        def make(key, last):
            job=self.store.request(OTHER,cutoff=NOW,key=key)
            self.store.target(job,last)
            self.store.page(job,[message(last)])
            self.store.seal(job)
            self.assertEqual(self.store.claim_part()['job_id'],job)
            return job
        with patch.dict('os.environ',STUDY_EXPORT_ROTATE_CHAT_IDS=str(OTHER)):
            old=make('old',1)
            self.store.finish_part(old,1,result_id=101)
            old_bytes=self.parts(old)[0]['body']
            self.assertTrue(old_bytes)
            partial=make('partial',2)
            self.store.finish_part(partial,1)
            self.assertEqual(self.parts(old)[0]['body'],old_bytes)
            broken=make('broken',3)
            with self.store.db(write=True) as db:
                db.execute("UPDATE export_parts SET digest='incorrect' WHERE job_id=?",(broken,))
            self.store.finish_part(broken,1,result_id=102)
            self.assertEqual(self.parts(old)[0]['body'],old_bytes)
            new=make('new',4)
            self.store.finish_part(new,1,result_id=103)
            self.assertFalse(self.parts(old)[0]['body'])
            self.assertTrue(self.parts(new)[0]['body'])
            self.assertEqual(self.store.storage_inventory()['source_messages'],4)
            self.assertEqual(self.store.storage_inventory()['copy_bytes'],len(self.parts(new)[0]['body']))

    def test_snapshot_inventory_release_requires_old_inactive_exact_copy_and_keeps_source(self):
        job = self.request()
        self.store.target(job,1)
        self.store.page(job,[message(1)])
        self.store.seal(job)
        fresh = self.store.storage_inventory()
        self.assertGreater(fresh['source_bytes'],0)
        size = fresh['items'][0]['bytes']
        self.assertEqual(size,fresh['copy_bytes'])
        self.assertGreater(size,0)
        self.assertIsNone(fresh['items'][0]['selection'])
        self.store.claim_part()
        self.store.finish_part(job,1)  # uncertain delivery
        self.assertIsNone(self.store.storage_inventory()['items'][0]['selection'])
        self.now += 86401
        selected = self.store.storage_inventory()['items'][0]['selection']
        self.assertEqual(selected.bytes,size)
        self.store.release_copy(selected)
        after = self.store.storage_inventory()
        self.assertEqual(after['items'][0]['status'],'uncertain')
        self.assertIsNone(after['items'][0]['selection'])
        self.assertEqual(after['copy_bytes'],0)
        self.assertEqual(after['source_bytes'],fresh['source_bytes'])
        self.assertEqual(after['source_messages'],1)
        self.assertTrue(self.parts(job)[0]['digest'])
        self.assertIsNone(self.store.claim_part())
        with self.assertRaisesRegex(ExportError, 'export_stale'):
            self.store.release_copy(selected)

    def test_inventory_paginates_and_never_reads_other_owner(self):
        for i in range(21):
            self.request(str(i))
            self.now += 1
        first = self.store.storage_inventory()
        self.assertEqual(len(first['items']),20)
        second = self.store.storage_inventory(first['next_offset'])
        self.assertEqual(len(second['items']),1)
        self.assertLess(second['items'][0]['created_at'],first['items'][-1]['created_at'])
        self.assertIsNone(second['next_offset'])
        self.allowed = False
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            self.store.storage_inventory()

    def test_selection_requires_current_catalog_and_revision(self):
        with self.assertRaisesRegex(ExportError,'export_catalog_stale'):
            self.store.select(12345,enabled=True,scheduled=False,expected=1)
        with self.assertRaisesRegex(ExportError,'export_stale'):
            self.store.select(OTHER,enabled=True,scheduled=False,expected=0)
        self.now += 901
        with self.assertRaisesRegex(ExportError,'export_catalog_stale'):
            self.store.select(OTHER,enabled=True,scheduled=False,expected=1)

    def test_no_username_or_boolean_ids_and_no_implicit_selection(self):
        for bad in ('@someone',True,0):
            with self.assertRaises(ExportError):
                self.store.request(bad,cutoff=NOW,key='bad')
        with self.assertRaisesRegex(ExportError,'export_not_selected'):
            self.store.request(OTHER,cutoff=NOW,key='other')

    def test_owner_and_private_directory_enforced_on_reopen(self):
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            OwnerExportStore(self.path,owner_id=202,owner_guard=lambda:True,private_guard=lambda _:True)
        with self.assertRaisesRegex(ExportError,'export_private_directory_required'):
            OwnerExportStore(self.path,owner_id=101,owner_guard=lambda:True,private_guard=lambda _:False)
        self.allowed = False
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            self.store.status()

    def test_page_is_atomic_on_bad_order_and_limits(self):
        job = self.request()
        self.store.target(job,3)
        with self.assertRaisesRegex(ExportError,'export_history_order'):
            self.store.page(job,[message(2),message(1)])
        self.assertEqual(self.store.status()['rows'],0)
        self.assertEqual(self.store.pending()[0]['cursor'],0)
        self.store.max_rows = 1
        with self.assertRaisesRegex(ExportError,'export_storage_limit'):
            self.store.page(job,[message(1),message(2)])
        self.assertEqual(self.store.status()['rows'],0)

    def test_cutoff_and_target_violation_cannot_be_silently_skipped(self):
        job = self.request(); self.store.target(job,2)
        newer = message(1)
        newer['date'] = datetime.fromtimestamp(NOW+1,timezone.utc).isoformat()
        with self.assertRaisesRegex(ExportError,'export_cutoff_violation'):
            self.store.page(job,[newer])
        with self.assertRaisesRegex(ExportError,'export_history_order'):
            self.store.page(job,[message(3)])
        self.assertEqual(self.store.status()['rows'],0)

    def test_request_is_idempotent_and_scheduled_uses_only_selected(self):
        job = self.request()
        self.assertEqual(self.request(),job)
        jobs = request_report_exports(101,lambda:True,cutoff=NOW,store=self.store)
        self.assertEqual(len(jobs),1)
        self.assertEqual(request_report_exports(101,lambda:True,cutoff=NOW,store=self.store),jobs)
        self.assertEqual({j['chat_id'] for j in self.store.status()['jobs']},{CHAT})

    def test_revocation_blocks_result_and_delivery_without_erasing_history(self):
        job = self.request(); self.store.target(job,1); self.store.page(job,[message(1)])
        self.store.seal(job)
        self.store.select(CHAT,enabled=False,scheduled=False,expected=1)
        self.assertIsNone(self.store.claim_part())
        self.assertEqual(self.store.status()['rows'],1)
        self.assertEqual(self.store.status()['jobs'][0]['status'],'cancelled')

    def test_live_update_never_advances_unread_cursor(self):
        job = self.request(); self.store.target(job,1); self.store.page(job,[message(1)])
        self.store.refresh(CHAT,3,message(3))
        self.assertEqual(self.store.pending()[0]['cursor'],1)
        self.assertEqual(self.store.status()['rows'],1)
        self.store.refresh(CHAT,1,None)
        self.store.seal(job)
        body = bytes(self.parts(job)[0]['body']).decode()
        self.assertIn('"deleted": true',body)
        self.assertNotIn('Исходное сообщение 1',body)

    def test_worker_lease_prevents_competing_import(self):
        self.assertTrue(self.store.lease('first'))
        self.assertFalse(self.store.lease('second'))
        self.now += 121
        self.assertTrue(self.store.lease('second'))


class RunnerTests(Fixture,unittest.IsolatedAsyncioTestCase):
    async def test_full_history_resumes_pages_and_does_not_claim_early_completion(self):
        transport = FakeTransport([message(n) for n in range(1,251)])
        job = self.request()
        runner = OwnerExportRunner(self.store,transport,page_budget=1,clock=lambda:self.now)
        await runner.sync_once()
        self.assertEqual(self.store.pending()[0]['cursor'],100)
        self.assertEqual(self.store.status()['jobs'][0]['status'],'collecting')
        self.assertEqual(self.parts(job),[])
        await runner.sync_once()
        self.assertEqual(self.store.pending()[0]['cursor'],200)
        await runner.sync_once()
        self.assertEqual(self.store.status()['jobs'][0]['status'],'ready')
        text = b''.join(bytes(p['body']) for p in self.parts(job)).decode()
        rows = [json.loads(line) for line in text.splitlines() if line.startswith('{')]
        self.assertEqual([r['id'] for r in rows],list(range(1,251)))
        self.assertEqual([r[1] for r in transport.requested],[0,100,200])

    async def test_new_snapshot_fetches_incrementally_but_contains_full_history(self):
        transport = FakeTransport([message(1),message(2)])
        runner = OwnerExportRunner(self.store,transport,clock=lambda:self.now)
        self.request(); await runner.sync_once()
        transport.values[3] = message(3)
        job = self.request('second'); await runner.sync_once()
        self.assertEqual(transport.requested[-1][1],2)
        text = bytes(self.parts(job)[0]['body']).decode()
        rows = [json.loads(line) for line in text.splitlines() if line.startswith('{')]
        self.assertEqual([r['id'] for r in rows],[1,2,3])

    async def test_restarted_import_resumes_without_duplicate_rows(self):
        transport = FakeTransport([message(n) for n in range(1,121)])
        job = self.request()
        await OwnerExportRunner(self.store,transport,page_budget=1,clock=lambda:self.now).sync_once()
        self.now += 121
        restarted = OwnerExportStore(self.path,owner_id=101,owner_guard=lambda:self.allowed,
                                    private_guard=lambda _:True,clock=lambda:self.now)
        await OwnerExportRunner(restarted,transport,page_budget=1,clock=lambda:self.now).sync_once()
        self.assertEqual(restarted.status()['rows'],120)
        self.assertEqual(restarted.status()['jobs'][0]['status'],'ready')
        self.assertEqual(transport.requested[-1][1],100)

    async def test_network_failure_keeps_import_cursor_and_explicit_retry_resumes(self):
        transport = FakeTransport([message(n) for n in range(1,121)])
        job = self.request()
        runner = OwnerExportRunner(self.store,transport,page_budget=1,clock=lambda:self.now)
        await runner.sync_once()
        history = transport.history_to
        transport.history_to = AsyncMock(side_effect=ConnectionError('private server text'))
        await runner.sync_once()
        self.assertEqual(self.store.status()['jobs'][0]['status'],'blocked')
        self.assertEqual(self.parts(job),[])
        transport.history_to = history
        second = self.request('explicit-retry')
        await runner.sync_once()
        self.assertEqual(self.store.status()['rows'],120)
        self.assertTrue(self.parts(second))

    async def test_wrong_session_owner_cannot_discover_or_read(self):
        transport = FakeTransport([message(1)]); transport.owner = 202
        transport.discover = AsyncMock(side_effect=AssertionError('must not discover'))
        self.request()
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            await OwnerExportRunner(self.store,transport,clock=lambda:self.now).sync_once()
        transport.discover.assert_not_awaited()

    async def test_malformed_history_blocks_without_partial_artifact(self):
        transport = FakeTransport([message(1),message(2)])
        transport.history_to = AsyncMock(return_value=[message(2),message(1)])
        job = self.request()
        await OwnerExportRunner(self.store,transport,clock=lambda:self.now).sync_once()
        self.assertEqual(self.store.status()['rows'],0)
        self.assertEqual(self.store.status()['jobs'][0]['error'],'invalid_history')
        self.assertEqual(self.parts(job),[])


class DeliveryTests(Fixture,unittest.IsolatedAsyncioTestCase):
    async def ready(self, *, many=False):
        if many:
            self.store.part_bytes = 2500
        transport = FakeTransport([message(n,'Текст '*100) for n in range(1,5)] if many else [message(1)])
        job = self.request()
        await OwnerExportRunner(self.store,transport,clock=lambda:self.now).sync_once()
        return job

    async def test_only_owner_receives_and_confirmed_part_is_not_replayed(self):
        job = await self.ready()
        captured = []
        async def send(**kwargs):
            captured.append((kwargs['chat_id'],kwargs['document'].read()))
            return SimpleNamespace(message_id=123)
        bot = SimpleNamespace(send_document=send)
        self.assertEqual(await deliver_ready_exports(bot,101,lambda:True,store=self.store),1)
        self.assertEqual(captured[0][0],101)
        self.assertIn('Исходное сообщение'.encode(),captured[0][1])
        self.assertEqual(await deliver_ready_exports(bot,101,lambda:True,store=self.store),0)
        self.assertEqual(self.store.status()['jobs'][0]['status'],'sent')
        self.assertEqual(bytes(self.parts(job)[0]['body']),b'')
        self.assertEqual(self.store.status()['rows'],1)

    async def test_uncertain_second_part_keeps_remaining_parts_without_retry(self):
        job = await self.ready(many=True)
        self.assertGreater(len(self.parts(job)),2)
        bot = SimpleNamespace(send_document=AsyncMock(side_effect=[SimpleNamespace(message_id=123),TimeoutError()]))
        with self.assertRaises(TimeoutError):
            await deliver_ready_exports(bot,101,lambda:True,store=self.store)
        self.assertEqual([p['status'] for p in self.parts(job)][:3],['sent','uncertain','ready'])
        self.assertEqual(await deliver_ready_exports(bot,101,lambda:True,store=self.store),0)
        self.assertEqual(bot.send_document.await_count,2)
        self.assertEqual(self.store.status()['rows'],4)

    async def test_claimed_before_crash_cannot_be_resent_automatically(self):
        await self.ready()
        self.assertIsNotNone(self.store.claim_part())
        bot = SimpleNamespace(send_document=AsyncMock())
        self.assertEqual(await deliver_ready_exports(bot,101,lambda:True,store=self.store),0)
        bot.send_document.assert_not_awaited()

    async def test_wrong_owner_or_lost_owner_never_sends(self):
        await self.ready()
        bot = SimpleNamespace(send_document=AsyncMock())
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            await deliver_ready_exports(bot,202,lambda:True,store=self.store)
        with self.assertRaisesRegex(ExportError,'export_owner_denied'):
            await deliver_ready_exports(bot,101,lambda:False,store=self.store)
        bot.send_document.assert_not_awaited()


class ServiceTests(Fixture,unittest.IsolatedAsyncioTestCase):
    def service(self):
        fixture = self
        class Host(OwnerExportServiceMixin):
            def guard(self,identity):
                if identity.user_id != 101 or not fixture.allowed:
                    raise MiniAppError('unauthorized',401)
                return True
            def export_store(self,identity):
                self.guard(identity); return fixture.store
            def opaque(self,identity,kind,value):
                return f'{kind}:{value}'
            def resolve(self,identity,kind,token):
                self.guard(identity)
                if token != f'{kind}:{CHAT}':
                    raise MiniAppError('invalid_request')
                return CHAT
            def expect(self,left,right):
                if left != right: raise MiniAppError('stale',409)
        return Host()

    async def test_status_metadata_and_export_action_are_owner_only(self):
        identity = SimpleNamespace(user_id=101)
        service = self.service()
        data, revision = service.export_data(identity)
        self.assertTrue(data['available'])
        self.assertNotIn('chat_id',str(data))
        await service.export_action(identity,'exports.request',{'id':f'owner_export_chat:{CHAT}'},revision,'a'*32)
        self.assertEqual(len(self.store.status()['jobs']),1)
        with self.assertRaises(MiniAppError):
            service.export_data(SimpleNamespace(user_id=202))
        with self.assertRaises(MiniAppError):
            await service.export_action(identity,'exports.request',{'id':str(CHAT)},revision,'b'*32)


if __name__ == '__main__':
    unittest.main()
