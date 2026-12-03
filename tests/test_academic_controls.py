"""Owner API, raw/knowledge isolation and real dialogue revocation fences."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock,patch

import storage
from academic_collection import AcademicCollectionStore,AcademicError
from academic_service import AcademicServiceMixin
from academic_integration import configured_store,invalidate_pending,build_academic_context
from dialog_memory import DialogStore,DialogKey
from miniapp_auth import MiniAppError
from test_academic_collection import SOURCE,DEST,RULE,DATE,announcement


class Host(AcademicServiceMixin):
    def __init__(self,store):
        self.store=store;self.ids={};self.allowed=True
        self.application=SimpleNamespace(bot_data={'business_runtime':Mock()})
        self.cleared=[]
    def guard(self,identity):
        if not self.allowed or identity.user_id!=101:raise MiniAppError('unauthorized',401)
    def academic_store(self,identity):return self.store
    def opaque(self,identity,kind,value):
        self.guard(identity)
        for token,stored in self.ids.items():
            if stored==(identity.user_id,kind,value):return token
        token='token_'+str(len(self.ids));self.ids[token]=(identity.user_id,kind,value);return token
    def resolve(self,identity,kind,token):
        self.guard(identity)
        item=self.ids.get(token)
        if not item or item[:2]!=(identity.user_id,kind):raise MiniAppError('stale',409)
        return item[2]
    def expect(self,expected,current):
        if type(expected) is not int or expected!=current:raise MiniAppError('stale',409)
    def privacy_recipient_key(self,identity,token):return self.resolve(identity,'privacy_recipient',token)
    def privacy_data(self,identity,query):return {'recipients':[{'id':query['id']}]},0
    def academic_invalidate(self,keys):self.cleared.extend(keys)


class AcademicControlTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'academic.sqlite'
        self.store=AcademicCollectionStore(self.path,owner_id=101,owner_guard=lambda:True,private_guard=lambda p:True)
        self.store.replace_catalog([{'id':SOURCE,'title':'Источник','kind':'channel'}, {'id':DEST,'title':'Избранное','kind':'user'},
                                   {'id':-100222,'title':'Другой источник','kind':'group'}])
        self.host=Host(self.store);self.owner=SimpleNamespace(user_id=101)
        self.key=DialogKey(101,'connection_1',202)
    def token(self,kind,value):return self.host.opaque(self.owner,kind,value)
    async def add(self):
        payload={'id':self.token('academic_chat',SOURCE),'destination_id':self.token('academic_chat',DEST),
                 'enabled':True,'rule':None,'publisher_ids':[]}
        await self.host.academic_action(self.owner,'academic.source_save',payload,self.store.status()['revision'])

    async def test_catalog_opaque_no_raw_data_and_actual_enable(self):
        page,revision=self.host.academic_data(self.owner)
        self.assertNotIn(str(SOURCE),str(page))
        self.assertEqual(len(page['catalog']),3)
        await self.add();page,_=self.host.academic_data(self.owner)
        self.assertTrue(page['sources'][0]['enabled'])
        self.assertNotIn('model_calls',page)
        self.assertNotIn('body',page)

    async def test_foreign_owner_arbitrary_ids_and_personal_source_denied(self):
        with self.assertRaises(MiniAppError):self.host.academic_data(SimpleNamespace(user_id=102))
        for source in ('made_up',self.token('academic_chat',DEST)):
            with self.assertRaises(MiniAppError):
                await self.host.academic_action(self.owner,'academic.source_save',
                    {'id':source,'destination_id':self.token('academic_chat',-100222),'enabled':True,'rule':None,'publisher_ids':[]},self.store.status()['revision'])
        self.assertEqual(self.store.status()['sources'],[])

    async def test_stale_settings_unknown_actions_and_strict_payload(self):
        await self.add()
        with self.assertRaises(MiniAppError):await self.host.academic_action(self.owner,'academic.source_delete',{'id':self.token('academic_chat',SOURCE)},0)
        with self.assertRaises(MiniAppError):await self.host.academic_action(self.owner,'academic.unexpected',{},self.store.status()['revision'])
        with self.assertRaises(MiniAppError):await self.host.academic_action(self.owner,'academic.source_save',{'raw_id':SOURCE},self.store.status()['revision'])

    async def test_cross_source_publisher_token_rejected(self):
        await self.add()
        payload={'id':self.token('academic_chat',SOURCE),'destination_id':self.token('academic_chat',DEST),'enabled':True,'rule':RULE,
                 'publisher_ids':[self.token('academic_publisher',(-100222,900))]}
        with self.assertRaises(MiniAppError):await self.host.academic_action(self.owner,'academic.source_save',payload,self.store.status()['revision'])
        self.assertIsNone(self.store.sources()[0]['rule'])

    async def test_explicit_grant_not_category_and_pending_memory(self):
        self.store.configure(SOURCE,title='Источник',destination_id=DEST,enabled=True,rule=RULE,publishers=[900])
        recipient=self.token('privacy_recipient',self.key)
        self.assertEqual(self.store.policy_for(self.key)['source_ids'],[])
        await self.host.academic_action(self.owner,'academic.access_save',{'recipient':recipient,'source_ids':[self.token('academic_chat',SOURCE)],'groups':['701-151'],'courses':['3']},self.store.status()['revision'])
        self.assertEqual(self.store.policy_for(self.key)['source_ids'],[SOURCE])
        self.assertIsNotNone(self.store.pending_memory(self.key))
        self.assertEqual(self.host.cleared,[self.key])
        page,_=self.host.academic_data(self.owner,{'recipient':recipient})
        self.assertEqual(page['recipient']['groups'],['701-151'])
        self.assertNotIn('connection_1',str(page))

    async def test_revoked_grant_keeps_durable_cleanup_marker(self):
        self.store.configure(SOURCE,title='Источник',destination_id=DEST,enabled=True,rule=RULE,publishers=[900])
        self.store.grant(self.key,source_ids=[SOURCE],groups=['701-151'],courses=[],expected_revision=self.store.status()['revision'])
        first=self.store.pending_memory(self.key);self.store.ack_memory(self.key,first)
        self.store.grant(self.key,source_ids=[],groups=[],courses=[],expected_revision=self.store.status()['revision'])
        second=self.store.pending_memory(self.key)
        self.assertGreater(second,first)
        self.assertFalse(self.store.ack_memory(self.key,first))
        self.assertFalse(self.store.evidence_current(self.key,self.store.status()['epoch']))

    async def test_deleting_cancellation_does_not_reactivate_old_announcement(self):
        self.store.configure(SOURCE,title='Источник',destination_id=DEST,enabled=True,rule=RULE,publishers=[900])
        self.store.ingest(SOURCE,1,sent_at=DATE,text=announcement(),sender_id=900)
        self.store.ingest(SOURCE,2,sent_at='2026-10-11T12:00:00+03:00',text=announcement(status='отменено'),sender_id=900)
        self.store.delete(SOURCE,2,at='2026-10-11T13:00:00+03:00')
        self.assertEqual(self.store.facts([SOURCE])[1],())


class AcademicMemoryBridgeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.path=Path(self.temp.name)/'secretary.db'
        p=patch.object(storage,'DB_PATH',self.path);p.start();self.addCleanup(p.stop)
        storage.initialize_storage();storage.set_setting('owner_user_id','101')
        self.dialogs=DialogStore();self.key=DialogKey(101,'business',202)
        self.dialogs.ensure_dialog(self.key)
        self.dialogs.remember(self.key,1,'human','Старый учебный вопрос')
        self.dialogs.remember(self.key,2,'assistant','Отозванная учебная выдержка')
        snap=self.dialogs.snapshot(self.key);self.dialogs.commit_summary(snap,'Старая организационная справка')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO messages(business_connection_id,chat_id,message_id,sender_id,original_text,current_text,received_at) VALUES(?,?,?,?,?,?,?)',
                       ('business',202,3,202,'Архив сохранится','Архив сохранится',DATE))
        self.store=AcademicCollectionStore(Path(self.temp.name)/'collection.sqlite',owner_id=101,owner_guard=lambda:True,private_guard=lambda p:True)
        self.store.configure(SOURCE,title='Новости',destination_id=DEST,enabled=True,rule=RULE,publishers=[900])
        self.store.grant(self.key,source_ids=[SOURCE],groups=['701-151'],courses=['3'],expected_revision=self.store.status()['revision'])

    def test_cleanup_drops_derived_memory_fences_archive_and_preserves_raw(self):
        before=self.dialogs.snapshot(self.key)
        self.assertFalse(invalidate_pending(self.store,self.dialogs,self.key))
        after=self.dialogs.snapshot(self.key)
        self.assertEqual(after.summary,'');self.assertFalse(after.recent)
        self.assertGreater(after.revision,before.revision)
        self.assertIsNone(self.store.pending_memory(self.key))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM messages').fetchone()[0],1)
            self.assertGreater(db.execute('SELECT live_rowid FROM memory_archive_fences').fetchone()[0],0)
        self.assertTrue(invalidate_pending(self.store,self.dialogs,self.key))

    def test_cas_failure_keeps_pending_and_owner_mismatch_does_not_clean(self):
        with patch.object(self.dialogs,'invalidate_academic_memory',return_value=False):
            self.assertFalse(invalidate_pending(self.store,self.dialogs,self.key))
        self.assertIsNotNone(self.store.pending_memory(self.key))
        snap=self.dialogs.snapshot(self.key)
        self.assertFalse(self.dialogs.invalidate_academic_memory(self.key,expected_revision=snap.revision-1,
            expected_global_revision=snap.global_revision,owner_guard=lambda:True))
        with self.assertRaises(Exception):self.dialogs.invalidate_academic_memory(self.key,expected_revision=snap.revision,
            expected_global_revision=snap.global_revision,owner_guard=lambda:False)
        self.assertTrue(self.dialogs.snapshot(self.key).summary)

    def test_context_callback_checks_pending_even_for_nonacademic_question(self):
        with patch('academic_integration.configured_store',return_value=self.store):
            old=build_academic_context(self.dialogs.snapshot(self.key),'Привет',self.dialogs,lambda:True)
            self.assertFalse(old.current());self.assertEqual(old.rendered,'')
            fresh=build_academic_context(self.dialogs.snapshot(self.key),'Привет',self.dialogs,lambda:True)
            self.assertTrue(fresh.current())
            self.store.configure(SOURCE,title='Новости',destination_id=DEST,enabled=False)
            self.assertFalse(fresh.current())

    def test_source_edit_invalidates_memory_and_current_generation(self):
        invalidate_pending(self.store,self.dialogs,self.key)
        self.store.ingest(SOURCE,1,sent_at=DATE,text=announcement(),sender_id=900)
        with patch('academic_integration.configured_store',return_value=self.store):
            context=build_academic_context(self.dialogs.snapshot(self.key),'Когда экзамен по биохимии?',self.dialogs,lambda:True)
            self.assertTrue(context.current())
            self.store.ingest(SOURCE,1,sent_at=DATE,edit_at='2026-10-11T15:00:00+03:00',text='Объявление отозвано',sender_id=900)
            self.assertFalse(context.current());self.assertIsNotNone(self.store.pending_memory(self.key))

    def test_absent_feature_does_not_create_store_or_use_sessions(self):
        with patch.dict('os.environ',{},clear=True):
            self.assertIsNone(configured_store(101,lambda:True))
        with patch.dict('os.environ',{'ACADEMIC_COLLECTION_PATH':str(Path(self.temp.name)/'absent.sqlite')}):
            with self.assertRaises(AcademicError):configured_store(101,lambda:True)
            self.assertFalse((Path(self.temp.name)/'absent.sqlite').exists())

