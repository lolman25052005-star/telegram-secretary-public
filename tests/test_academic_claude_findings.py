"""Synthetic independent reproductions of Claude's academic findings."""
import asyncio
from contextlib import closing
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import tempfile
import sqlite3
import unittest
from unittest.mock import Mock, patch

from academic_collection import AcademicCollectionStore, AcademicError, MSK
from academic_collector import CollectorRunner, CollectionFloodWait
import academic_integration as bridge
from academic_retrieval import retrieve_organisational
from dialog_memory import DialogKey

SOURCE = -1001888111001
SECOND = -1001888111002
NOW = datetime(2026, 10, 11, 12, tzinfo=MSK)
RULE = {'groups':['701-151','701-152'], 'courses':['3'],
        'subjects':['биохимия','анатомия','патанатомия','фармакология','нормальная физиология','философия'],
        'kinds':['экзамен','лекция','консультация','дедлайн']}


def body(subject='биохимия', kind='экзамен', day='15.10.2026', hour='14:30', status='назначено'):
    return (f'Объявление\nГруппа: 701-151\nКурс: 3\nПредмет: {subject}\nСобытие: {kind}'
            f'\nДата: {day}\nВремя: {hour}\nАудитория: 202\nСтатус: {status}')


class AcademicFindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.now = 1791709200.0
        self.store = AcademicCollectionStore(Path(self.tmp.name)/'academic.sqlite',owner_id=101,
            owner_guard=lambda:True,private_guard=lambda p:True,clock=lambda:self.now)
        self.store.configure(SOURCE,title='Synthetic',destination_id=101,enabled=True,rule=RULE,publishers=[900],after_id=0)

    def add(self,mid=1,text=None,sent='2026-10-05T10:00:00+03:00',edit=None):
        return self.store.ingest(SOURCE,mid,sent_at=sent,edit_at=edit,text=text or body(),sender_id=900)

    def search(self,q):
        return retrieve_organisational(self.store,q,source_ids=[SOURCE],allowed_groups=['701-151'],
            allowed_courses=['3'],now=NOW,owner_guard=lambda:True)

    def test_B4_natural_questions_preserve_subject_event_match(self):
        self.add()
        for q in ('Когда сдаём биохимию?', 'Экзамен по биохимии ещё в силе?',
                  'Какого числа экзамен по биохимии?', 'Где пройдёт экзамен по биохимии?',
                  'Напомни, когда экзамен по биохимии', 'Экзамен по биохимии перенесли?',
                  'Ребят, а когда экзамен по биохимии?'):
            with self.subTest(q=q):
                self.assertIn(1,[r['message_id'] for r in self.search(q)['results']])

    def test_B4_named_month_and_N16_time_are_not_invalid_dates(self):
        self.add(text=body(kind='консультация',day='12.10.2026'))
        for q in ('Когда консультация по биохимии 12 октября?', 'Консультация по биохимии в 14.30?'):
            with self.subTest(q=q):
                self.assertEqual(self.search(q)['status'],'evidence')

    def test_N16_anatomy_does_not_fuzzily_select_pathological_anatomy(self):
        self.add(text=body(subject='патанатомия'))
        self.assertEqual(self.search('Когда экзамен по анатомии?')['results'],())

    def test_B4_multiword_subject_inflection_and_cancellation_words(self):
        self.add(1,text=body(subject='нормальная физиология'))
        self.add(2,text=body(subject='философия',kind='лекция',status='отменено'))
        self.add(3,text=body(subject='фармакология',kind='дедлайн'))
        for q,mid,state in (
                ('Когда экзамен по нормальной физиологии?',1,'evidence'),
                ('Лекцию по философии отменили?',2,'cancelled'),
                ('Какой последний день сдачи по фармакологии?',3,'evidence')):
            with self.subTest(q=q):
                result=self.search(q)
                self.assertEqual(result['status'],state)
                self.assertIn(mid,[r['message_id'] for r in result['results']])

    def test_B5_raw_message_does_not_cancel_granted_current_evidence(self):
        key=DialogKey(101,'synthetic',202)
        self.store.grant(key,source_ids=[SOURCE],groups=['701-151'],courses=['3'],expected_revision=self.store.status()['revision'])
        self.store.ack_memory(key,self.store.pending_memory(key))
        self.add()
        def fixed_date_search(*args, **kwargs):
            return retrieve_organisational(*args, **kwargs, now=NOW)
        # The source fixture is dated October 15; its freshness must use the
        # same clock as the direct-search tests instead of the test runner date.
        with patch.object(bridge,'configured_store',return_value=self.store), patch.object(bridge,'retrieve',return_value=()), \
                patch.object(bridge,'retrieve_organisational',side_effect=fixed_date_search):
            context=bridge.build_academic_context(SimpleNamespace(key=key),'Когда экзамен по биохимии?',Mock(),lambda:True)
            self.assertTrue(context.rendered)
            self.store.ingest(SOURCE,99,sent_at=NOW.isoformat(),text='Как ваши дела?',sender_id=999)
            self.assertTrue(context.current())

    def test_C7_different_dates_are_conflict_not_old_schedule(self):
        self.add(1,text=body(day='15.10.2026'))
        self.add(2,text=body(day='20.10.2026'),sent='2026-10-10T10:00:00+03:00')
        result=self.search('Когда экзамен по биохимии?')
        self.assertEqual(result['status'],'conflict')

    def test_C7_editing_older_announcement_does_not_revive_later_cancellation(self):
        self.add(1)
        self.add(2,text=body(status='отменено'),sent='2026-10-10T10:00:00+03:00')
        self.add(1,text=body(hour='15:00'),edit='2026-10-11T10:00:00+03:00')
        result=self.search('Когда экзамен по биохимии?')
        self.assertEqual(result['status'],'cancelled')
        self.assertEqual(result['results'][0]['message_id'],2)

    def test_B5_ungranted_ordinary_reply_survives_unrelated_group_message(self):
        key=DialogKey(101,'synthetic',202)
        with patch.object(bridge,'configured_store',return_value=self.store), patch.object(bridge,'retrieve',return_value=()):
            context=bridge.build_academic_context(SimpleNamespace(key=key),'Привет! Как дела?',Mock(),lambda:True)
            self.assertEqual(context.rendered,'')
            self.store.ingest(SOURCE,1,sent_at=NOW.isoformat(),text='Обычное сообщение',sender_id=999)
            self.assertTrue(context.current())

    def test_H2_no_grant_means_no_historical_lookup(self):
        key=DialogKey(101,'synthetic',202)
        for store in (None,self.store):
            with self.subTest(configured=store is not None), patch.object(bridge,'configured_store',return_value=store), \
                    patch.object(bridge,'retrieve',return_value=()) as historical:
                context=bridge.build_academic_context(SimpleNamespace(key=key),'Когда экзамен?',Mock(),lambda:True)
                self.assertEqual(context.rendered,'')
                historical.assert_not_called()

    def test_H1_personal_business_recipient_cannot_be_destination(self):
        with self.assertRaises(AcademicError):
            self.store.configure(SECOND,title='Other',destination_id=202,enabled=True)
        # Saved Messages remains legitimate; collection does not impersonate a
        # manual owner message to any external private recipient.
        self.store.configure(SECOND,title='Other',destination_id=101,enabled=False)

    def test_N19_status_does_not_claim_unmeasured_model_call_count(self):
        self.assertNotIn('model_calls',self.store.status())

    def test_H2_historical_grant_is_exact_and_revoke_regrant_never_revives_old_context(self):
        key=DialogKey(101,'synthetic',202)
        def grant(names):
            self.store.grant(key,source_ids=[],groups=[],courses=[],historical_sources=names,
                expected_revision=self.store.status()['revision'])
            self.store.ack_memory(key,self.store.pending_memory(key))
        grant(['council'])
        evidence=({'source':'council','message_id':1,'source_hash':'a'*64,'rendered':'Согласованная историческая справка'},)
        with patch.object(bridge,'configured_store',return_value=self.store),patch.object(bridge,'retrieve',return_value=evidence) as historical:
            context=bridge.build_academic_context(SimpleNamespace(key=key),'Когда экзамен?',Mock(),lambda:True)
            self.assertTrue(context.current())
            self.assertEqual(historical.call_args.kwargs['sources'],('council',))
            grant([]);grant(['council'])
            self.assertFalse(context.current())

    def test_H1_legacy_private_destination_outbox_is_never_claimed(self):
        self.add()
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute('UPDATE collection_sources SET destination_id=202')
            db.execute('UPDATE collection_outbox SET destination_id=202')
        self.assertIsNone(self.store.claim())

    def test_C18_revocation_during_floodwait_never_requeues(self):
        self.add();item=self.store.claim()
        self.store.configure(SOURCE,title='Off',destination_id=101,enabled=False)
        self.assertFalse(self.store.defer(item,60))
        self.now+=61
        self.assertIsNone(self.store.claim())


class Transport:
    def __init__(self, count=1):
        self.rows=[{'id':i,'date':NOW.isoformat(),'text':body(),'sender_id':900} for i in range(1,count+1)]
        self.sent=[];self.failure=None;self.message_requests=0
    async def owner_id(self):return 101
    async def validate(self,*args):return True
    async def latest_id(self,source):return max([r['id'] for r in self.rows],default=0)
    async def history(self,source,cursor,limit):return [r for r in self.rows if r['id']>cursor][:limit]
    async def messages(self,source,ids):
        self.message_requests+=1
        return {i:next((r for r in self.rows if r['id']==i),None) for i in ids}
    async def send(self,destination,text,random_id):
        if self.failure:raise self.failure
        self.sent.append((destination,text,random_id));return len(self.sent)


class CollectorFindingTests(unittest.IsolatedAsyncioTestCase):
    setUp=AcademicFindingTests.setUp

    async def test_B6_default_activation_skips_history_then_copies_new_message(self):
        self.store.configure(SECOND,title='Fresh',destination_id=101,enabled=True)
        self.store.configure(SOURCE,title='Original off',destination_id=101,enabled=False)
        transport=Transport(1000);runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        self.assertEqual(transport.sent,[])
        self.assertEqual(self.store.status()['raw_count'],0)
        transport.rows.append({'id':1001,'date':NOW.isoformat(),'text':'New live text','sender_id':900})
        await runner.sync_once()
        self.assertEqual(len(transport.sent),1)
        self.assertIn('New live text',transport.sent[0][1])

    async def test_C18_floodwait_requeues_until_backoff_then_one_copy(self):
        transport=Transport();transport.failure=CollectionFloodWait(60)
        runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        self.assertEqual(self.store.status()['outbox'].get('queued'),1)
        transport.failure=None
        await runner.sync_once();self.assertEqual(transport.sent,[])
        self.now+=61
        await runner.sync_once();await runner.sync_once()
        self.assertEqual(len(transport.sent),1)

    async def test_H11_quiet_sync_does_not_reconcile_each_thirty_seconds(self):
        transport=Transport();runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        calls=transport.message_requests
        for _ in range(3):
            self.now+=30
            await runner.sync_once()
        self.assertEqual(transport.message_requests,calls)

    async def test_B6_explicit_backfill_archives_without_copying_then_live_copies_once(self):
        self.store.configure(SOURCE,title='Off',destination_id=101,enabled=False)
        self.store.configure(SECOND,title='History',destination_id=101,enabled=True,import_history=True)
        transport=Transport(3);runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        self.assertEqual(self.store.status()['raw_count'],3)
        self.assertEqual(transport.sent,[])
        transport.rows[0]={**transport.rows[0],'text':'Old history edited','edit_date':'2026-10-12T12:00:00+03:00'}
        await runner.update('edit',SECOND,transport.rows[0])
        await runner.update('delete',SECOND,[2])
        await runner.sync_once()
        self.assertEqual(transport.sent,[])
        transport.rows.append({'id':4,'date':NOW.isoformat(),'text':'New after start','sender_id':900})
        await runner.sync_once();await runner.sync_once()
        self.assertEqual(len(transport.sent),1)

    async def test_H11_reconciliation_does_not_inflate_duplicate_metric(self):
        transport=Transport();runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        self.now+=301
        await runner.sync_once()
        self.assertEqual(transport.message_requests,2)
        self.assertEqual(self.store.status()['metrics'].get('duplicates',0),0)


if __name__=='__main__':unittest.main()
