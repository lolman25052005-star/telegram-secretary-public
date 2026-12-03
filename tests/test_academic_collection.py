"""Synthetic isolated collection, no Telegram sessions or paid provider calls."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from academic_collection import AcademicCollectionStore, AcademicError, parse_announcement
from academic_collector import CollectorRunner, CollectionFloodWait
from academic_retrieval import retrieve_organisational

SOURCE=-1001234567890
DEST=101
RULE={'groups':['701-151','701-152'],'courses':['3'],'subjects':['биохимия','анатомия'],'kinds':['экзамен','занятие','лекция']}
DATE='2026-10-11T10:00:00+03:00'


def announcement(*,subject='биохимия',kind='экзамен',group='701-151',day='завтра',hour='12:00',room='201',status='назначено'):
    return f'Объявление\nГруппа: {group}\nКурс: 3\nПредмет: {subject}\nСобытие: {kind}\nДата: {day}\nВремя: {hour}\nАудитория: {room}\nСтатус: {status}'


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'collection.sqlite'
        self.now=1791702000.0
        self.allowed=True
        self.store=AcademicCollectionStore(self.path,owner_id=101,owner_guard=lambda:self.allowed,
            private_guard=lambda p:True,clock=lambda:self.now)
        self.rev=self.store.configure(SOURCE,title='Учебные новости',destination_id=DEST,enabled=True,rule=RULE,publishers=[900],after_id=0)

    def ingest(self,mid=1,**kwargs):
        return self.store.ingest(SOURCE,mid,sent_at=DATE,text=kwargs.pop('text',announcement()),sender_id=kwargs.pop('sender_id',900),**kwargs)

    def query(self,text='Когда экзамен по биохимии?',**kwargs):
        return retrieve_organisational(self.store,text,source_ids=[SOURCE],allowed_groups=['701-151'],
            owner_guard=lambda:self.allowed,now=datetime(2026,10,11,10,tzinfo=timezone.utc),**kwargs)

    def test_dedup_edit_delete_and_no_resurrection(self):
        self.assertEqual(self.ingest(),'collected')
        self.assertEqual(self.ingest(),'duplicate')
        self.assertEqual(self.ingest(text=announcement(hour='13:00'),edit_at='2026-10-11T11:00:00+03:00'),'edited')
        self.assertEqual(self.query()['results'][0]['fact']['hour'],'13:00')
        self.assertEqual(self.store.delete(SOURCE,1),'deleted')
        self.assertEqual(self.ingest(),'stale')
        self.assertEqual(self.query()['status'],'no_answer')
        self.assertNotIn('model_calls',self.store.status())

    def test_raw_personal_text_never_becomes_evidence(self):
        for i,text in enumerate(('У студента диагноз и телефон','Кто знает когда экзамен?',
                                 announcement()+'\nСекрет: учебный пример',announcement().replace('биохимия','личный диагноз')),1):
            self.ingest(i,text=text)
        self.assertEqual(self.store.status()['raw_count'],4)
        self.assertEqual(self.store.status()['facts_count'],0)
        self.assertEqual(self.query()['results'],())

    def test_only_configured_publishers_not_forwarded_or_service(self):
        self.ingest(1,sender_id=999)
        self.ingest(2,forwarded=True)
        self.ingest(3,service=True)
        self.assertEqual(self.store.status()['facts_count'],0)
        self.ingest(4)
        self.assertEqual(self.store.status()['facts_count'],1)

    def test_relative_date_resolves_from_source_moscow_midnight(self):
        fact=parse_announcement(announcement(), '2026-10-11T22:30:00+00:00',RULE)
        self.assertEqual(fact['day'],'2026-10-13')
        self.assertIsNone(parse_announcement(announcement(day='99.10.2026'),DATE,RULE))
        self.assertIsNone(parse_announcement(announcement(hour='25:10'),DATE,RULE))

    def test_configuration_revokes_old_facts_and_queued_copies(self):
        self.ingest()
        epoch=self.store.status()['epoch']
        self.store.configure(SOURCE,title='Учебные новости',destination_id=DEST,enabled=False,rule=RULE,publishers=[900],expected_revision=self.rev)
        self.assertGreater(self.store.status()['epoch'],epoch)
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.query()['status'],'no_answer')
        self.assertEqual(self.ingest(2),'ignored')

    def test_conflicting_same_version_is_not_arbitrarily_published(self):
        self.ingest()
        self.assertEqual(self.ingest(text=announcement(hour='13:00')),'conflict')
        self.assertEqual(self.query()['results'],())

    def test_later_cancellation_and_conflicting_announcements(self):
        self.ingest()
        self.ingest(2,text=announcement(hour='13:00'),edit_at='2026-10-11T11:00:00+03:00')
        self.assertEqual(self.query()['status'],'conflict')
        self.ingest(3,text=announcement(status='отменено'),edit_at='2026-10-11T12:00:00+03:00')
        result=self.query()
        self.assertEqual(result['status'],'cancelled')
        self.assertEqual(result['results'][0]['message_id'],3)

    def test_other_group_privacy_and_official_document_routing(self):
        self.ingest(text=announcement(group='701-152'))
        self.assertEqual(self.query()['status'],'no_answer')
        self.assertEqual(self.query('Когда экзамен группы 701-152?')['status'],'scope_denied')
        self.assertEqual(self.query('Какую оценку получил студент за экзамен?')['status'],'denied')
        self.assertEqual(self.query('Какое положение о пересдачах?')['status'],'official_source_required')

    def test_unknown_subject_not_replaced_with_popular_exam(self):
        self.ingest()
        self.assertEqual(self.query('Когда экзамен по астрономии?')['status'],'no_answer')

    def test_typo_alias_morphology_and_character_limit(self):
        self.ingest()
        for question in ('Когда экз по биохиму?','Когда экзмен по биохимии?','Где будет экзамен по бх?'):
            with self.subTest(question=question):
                self.assertEqual(self.query(question)['results'][0]['message_id'],1)
        self.assertEqual(self.query(max_chars=1)['results'],())

    def test_loops_private_sources_and_stale_config_denied(self):
        with self.assertRaisesRegex(AcademicError,'collector_source_invalid'):
            self.store.configure(102,title='Личное',destination_id=101)
        with self.assertRaisesRegex(AcademicError,'collector_source_invalid'):
            self.store.configure(SOURCE,title='Цикл',destination_id=SOURCE)
        with self.assertRaisesRegex(AcademicError,'collector_loop_denied'):
            self.store.configure(-123,title='Цикл',destination_id=SOURCE)
        with self.assertRaisesRegex(AcademicError,'collector_stale_settings'):
            self.store.configure(SOURCE,title='Старый экран',destination_id=DEST,expected_revision=0)

    def test_durable_cursors_not_advanced_by_live_update(self):
        self.ingest(100)
        self.assertEqual(self.store.sources()[0]['cursor'],0)
        self.store.sync_status(SOURCE,cursor=20,revision=self.rev)
        self.assertEqual(self.store.sources()[0]['cursor'],20)
        with self.assertRaisesRegex(AcademicError,'collector_cursor_invalid'):
            self.store.sync_status(SOURCE,cursor=19,revision=self.rev)

    def test_owner_is_checked_on_every_call_and_existing_db(self):
        self.allowed=False
        with self.assertRaisesRegex(AcademicError,'collector_owner_denied'):self.store.status()
        self.allowed=True
        with self.assertRaisesRegex(AcademicError,'collector_owner_denied'):
            AcademicCollectionStore(self.path,owner_id=102,owner_guard=lambda:True,private_guard=lambda p:True)

    def test_unknown_delivery_never_replayed_after_restart(self):
        self.ingest()
        item=self.store.claim();self.assertTrue(self.store.delivery_current(item))
        self.assertEqual(self.store.recover_uncertain(),1)
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.status()['outbox']['uncertain'],1)
        with self.assertRaisesRegex(AcademicError,'collector_unconfirmed_delivery'):
            self.store.finish(item['operation'],status='sent')

    def test_atomic_storage_limit_keeps_cursor_and_no_partial_outbox(self):
        self.store.max_rows=1
        self.ingest()
        with self.assertRaisesRegex(AcademicError,'collector_storage_limit'):self.ingest(2)
        self.assertEqual(self.store.status()['raw_count'],1)
        self.assertEqual(self.store.status()['outbox']['queued'],1)

    def test_long_unicode_copy_fits_telegram_bound_and_media_not_downloaded(self):
        self.ingest(text='🙂'*9000)
        count=0
        while item:=self.store.claim():
            count+=1
            self.assertLessEqual(len(item['body'].encode('utf-16-le'))//2,4096)
            self.store.finish(item['operation'],status='sent',result_id=count)
        self.assertEqual(count,6)

    def test_source_delete_requires_disable_and_erases_all_derived_data(self):
        self.ingest()
        with self.assertRaisesRegex(AcademicError,'collector_disable_before_delete'):
            self.store.forget_source(SOURCE,expected_revision=self.rev)
        rev=self.store.configure(SOURCE,title='Новости',destination_id=DEST,enabled=False,expected_revision=self.rev)
        self.store.forget_source(SOURCE,expected_revision=rev)
        self.assertEqual(self.store.status()['raw_count'],0)
        self.assertEqual(self.store.status()['facts_count'],0)


class FakeTransport:
    def __init__(self):
        self.rows=[{'id':i,'date':DATE,'text':announcement(),'sender_id':900} for i in range(1,4)]
        self.sent=[];self.failure=None;self.valid_owner=101;self.pages=[]
    async def owner_id(self):return self.valid_owner
    async def validate(self,source,destination):pass
    async def history(self,source,cursor,limit):
        self.pages.append(cursor)
        return [r for r in self.rows if r['id']>cursor][:limit]
    async def messages(self,source,ids):return {i:next((r for r in self.rows if r['id']==i),None) for i in ids}
    async def send(self,destination,text,random_id):
        if self.failure:raise self.failure
        self.sent.append((destination,text,random_id));return len(self.sent)


class RunnerCase(unittest.IsolatedAsyncioTestCase):
    setUp=StoreCase.setUp
    ingest=StoreCase.ingest
    query=StoreCase.query
    async def test_sync_reconnect_cursor_dedup_and_delivery(self):
        transport=FakeTransport();runner=CollectorRunner(self.store,transport)
        await runner.sync_once();await runner.sync_once()
        self.assertEqual(self.store.sources()[0]['cursor'],3)
        self.assertEqual(len(transport.sent),3)
        self.assertEqual(self.store.status()['raw_count'],3)
        transport.rows[0]={**transport.rows[0],'text':announcement(hour='14:00'),'edit_date':'2026-10-11T13:00:00+03:00'}
        transport.rows.pop(1)
        self.now+=301  # Persisted reconciliation interval; live edits use update().
        await runner.sync_once()
        self.assertEqual(self.store.status()['metrics']['edited'],1)
        self.assertEqual(self.store.status()['metrics']['deleted'],1)

    async def test_uncertain_send_no_automatic_retry(self):
        transport=FakeTransport();transport.failure=TimeoutError()
        runner=CollectorRunner(self.store,transport)
        await runner.sync_once()
        self.assertEqual(self.store.status()['outbox']['uncertain'],1)
        transport.failure=None;await runner.sync_once()
        self.assertEqual(len(transport.sent),2)

    async def test_flood_wait_persisted_and_not_busy_retried(self):
        transport=FakeTransport();transport.failure=CollectionFloodWait(700)
        runner=CollectorRunner(self.store,transport)
        await runner.sync_once();pages=len(transport.pages);await runner.sync_once()
        self.assertEqual(len(transport.pages),pages)
        self.assertEqual(self.store.sources()[0]['last_error'],'flood_wait')

    async def test_wrong_account_and_second_worker_denied(self):
        transport=FakeTransport();transport.valid_owner=102
        with self.assertRaisesRegex(AcademicError,'collector_session_owner_mismatch'):
            await CollectorRunner(self.store,transport).sync_once()
        self.assertFalse(self.store.lease('0'*32))

    async def test_live_updates_ignore_private_and_ambiguous_deletions(self):
        transport=FakeTransport();runner=CollectorRunner(self.store,transport)
        await runner.update('new',102,transport.rows[0])
        self.assertEqual(self.store.status()['raw_count'],0)
        await runner.update('new',SOURCE,transport.rows[0])
        await runner.update('delete',None,[1])
        self.assertEqual(self.store.status()['facts_count'],1)

