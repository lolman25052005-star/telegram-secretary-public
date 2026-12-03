"""Synthetic SQLite/identity/concurrency cases; no provider or Telegram calls."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from miniapp_auth import MiniAppError, VerifiedMiniAppIdentity
from owner_assistant_chat import (AssistantChatStore, ChatLease, MAX_PAIRS,
    MAX_HISTORY_CHARS, LEASE_SECONDS, context_messages)


class AssistantChatStoreTests(unittest.TestCase):
    def setUp(self):
        folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
        self.path=Path(folder.name)/'synthetic.sqlite'
        self.now=2_000_000_000.0;self.owner=101
        clock=patch('owner_assistant_chat.time.time',side_effect=lambda:self.now)
        clock.start();self.addCleanup(clock.stop)
        for target in ('socket.create_connection','socket.socket.connect','socket.getaddrinfo'):
            guard=patch(target,side_effect=AssertionError('Offline synthetic test'))
            guard.start();self.addCleanup(guard.stop)
        self.identity=VerifiedMiniAppIdentity(101,999,'A'*43,self.now+900)
        self.store=AssistantChatStore(self.path,lambda:self.owner)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.store.initialize()

    def snapshot(self):
        return self.store.snapshot(self.identity)

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT owner_id,sequence,question,answer FROM owner_assistant_chat_pairs ORDER BY owner_id,sequence').fetchall()

    def metadata(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT * FROM owner_assistant_chat ORDER BY owner_id').fetchall()

    def exchange(self,question='Synthetic question',answer='Synthetic answer'):
        revision=self.snapshot()['revision']
        lease=self.store.begin(self.identity,revision,'request_'+str(revision).zfill(24))
        _,used=context_messages(lease.pairs)
        self.store.finish(self.identity,lease,question,answer,used)
        return lease

    def assert_code(self,code,fn,*args,**kwargs):
        with self.assertRaises(MiniAppError) as error:fn(*args,**kwargs)
        self.assertEqual(error.exception.code,code)
        return error.exception

    def test_empty_snapshot_is_read_only_and_disabled_view_can_still_show_history(self):
        first=self.snapshot()
        self.assertEqual((first['revision'],first['messages'],first['busy']),(0,[],False))
        self.assertEqual(self.metadata(),[])
        self.exchange()
        disabled=self.store.snapshot(self.identity,available=False)
        self.assertFalse(disabled['available'])
        self.assertEqual(len(disabled['messages']),2)
        self.assertEqual(disabled['history_limit_pairs'],MAX_PAIRS)

    def test_unverified_foreign_expired_and_malformed_identities_cannot_read_or_mutate(self):
        self.exchange();lease=self.store.begin(self.identity,2,'pending_'+'a'*24)
        before=(self.rows(),self.metadata())
        denied=(None,object(),replace(self.identity,user_id=202),replace(self.identity,user_id=True),
            replace(self.identity,bot_id=True),replace(self.identity,session_id='unverified'),
            replace(self.identity,expires_at=self.now),replace(self.identity,expires_at=float('nan')))
        for identity in denied:
            methods=((self.store.snapshot,()),(self.store.begin,(3,'other_'+'b'*24)),
                (self.store.finish,(lease,'Question','Answer',1)),(self.store.clear,(3,)),
                (self.store.abort,(lease,)))
            for method,args in methods:
                with self.subTest(method=method.__name__,identity_type=type(identity).__name__):
                    error=self.assert_code('unauthorized',method,identity,*args)
                    self.assertEqual(error.status,401)
        self.assertEqual((self.rows(),self.metadata()),before)

    def test_db_owner_is_an_independent_fence_even_when_callback_has_old_owner(self):
        lease=self.store.begin(self.identity,0,'pending_'+'a'*24)
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
        for method,args in ((self.store.snapshot,()),(self.store.begin,(1,'new_'+'b'*24)),
                (self.store.finish,(lease,'Question','Answer',0)),(self.store.clear,(1,)),
                (self.store.abort,(lease,))):
            self.assert_code('unauthorized',method,self.identity,*args)
        self.assertEqual(self.rows(),[])

    def test_owners_have_distinct_rows_after_verified_owner_switch(self):
        self.exchange('OWNER_ONE_QUESTION','OWNER_ONE_ANSWER')
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("UPDATE settings SET value='202'")
        self.owner=202
        second=replace(self.identity,user_id=202,session_id='B'*43)
        self.assertEqual(self.store.snapshot(second)['messages'],[])
        lease=self.store.begin(second,0,'second_'+'a'*24)
        self.store.finish(second,lease,'OWNER_TWO_QUESTION','OWNER_TWO_ANSWER',0)
        self.assertNotIn('OWNER_ONE',repr(self.store.snapshot(second)))
        self.assert_code('unauthorized',self.store.snapshot,self.identity)
        self.assertEqual({row[0] for row in self.rows()},{101,202})

    def test_retention_is_twenty_complete_pairs_and_reports_context_before_new_pair(self):
        for index in range(MAX_PAIRS+5):self.exchange(f'Question {index}',f'Answer {index}')
        snapshot=self.snapshot()
        self.assertEqual(len(snapshot['messages']),40)
        self.assertEqual(snapshot['messages'][0],{'role':'user','text':'Question 5'})
        self.assertEqual(snapshot['messages'][-1],{'role':'assistant','text':'Answer 24','speech_id':'49'})
        self.assertEqual((snapshot['context_pairs_used'],snapshot['context_pairs_total']),(20,20))
        self.assertEqual(len(self.rows()),20)

    def test_speech_resolves_only_retained_server_answer_and_clear_revokes(self):
        self.exchange('Private question', 'Exact server answer')
        answer_id = self.snapshot()['messages'][-1]['speech_id']
        self.assertEqual(self.store.speech_answer(self.identity, answer_id), 'Exact server answer')
        for invalid in (None, 1, True, '01', '0', '-1', '1 OR 1=1', '9007199254740992'):
            self.assert_code('invalid_request', self.store.speech_answer, self.identity, invalid)
        self.assert_code('stale', self.store.speech_answer, self.identity, '999')
        self.assert_code('unauthorized', self.store.speech_answer, replace(self.identity,user_id=202), answer_id)
        self.store.clear(self.identity, self.snapshot()['revision'])
        self.assert_code('stale', self.store.speech_answer, self.identity, answer_id)
        self.exchange('Next question', 'Different answer')
        self.assertNotEqual(self.snapshot()['messages'][-1]['speech_id'], answer_id)

    def test_speech_does_not_resolve_an_answer_removed_by_retention(self):
        self.exchange()
        old_id = self.snapshot()['messages'][-1]['speech_id']
        for number in range(MAX_PAIRS): self.exchange(f'Q{number}',f'A{number}')
        self.assert_code('stale', self.store.speech_answer, self.identity, old_id)

    def test_clear_uses_cas_and_invalidates_pending_finish_and_abort_without_replay(self):
        self.exchange();lease=self.store.begin(self.identity,2,'pending_'+'a'*24)
        self.assert_code('stale',self.store.clear,self.identity,2)
        self.assertTrue(self.snapshot()['busy']);self.assertEqual(len(self.rows()),1)
        self.store.clear(self.identity,3)
        cleared=self.snapshot()
        self.assertEqual((cleared['revision'],cleared['messages'],cleared['busy']),(4,[],False))
        self.assertEqual((cleared['context_pairs_used'],cleared['context_pairs_total']),(0,0))
        self.assert_code('stale',self.store.finish,self.identity,lease,'Old question','Old answer',1)
        self.store.abort(self.identity,lease)
        self.assertEqual(self.snapshot(),cleared)
        self.exchange('New question','New answer')
        self.assertEqual([row[2:] for row in self.rows()],[('New question','New answer')])

    def test_revision_booleans_and_stale_revisions_do_not_clear_or_claim(self):
        self.exchange()
        before=(self.rows(),self.metadata())
        for revision in (True,False,'2',2.0,0,1,3,None):
            self.assert_code('stale',self.store.begin,self.identity,revision,'pending_'+'a'*24)
            self.assert_code('stale',self.store.clear,self.identity,revision)
        self.assertEqual((self.rows(),self.metadata()),before)

    def test_expiry_at_exact_deadline_cannot_finish_and_old_abort_cannot_cancel_new_lease(self):
        old=self.store.begin(self.identity,0,'pending_'+'a'*24)
        self.now+=LEASE_SECONDS
        self.assertFalse(self.snapshot()['busy'])
        self.assert_code('stale',self.store.finish,self.identity,old,'Old','Late answer',0)
        newer=self.store.begin(self.identity,old.revision,'new_'+'b'*24)
        self.store.abort(self.identity,old)
        self.assertTrue(self.snapshot()['busy'])
        self.assert_code('stale',self.store.finish,self.identity,old,'Old','Late answer',0)
        self.store.finish(self.identity,newer,'Current','Current answer',0)
        self.assertEqual([row[2:] for row in self.rows()],[('Current','Current answer')])

    def test_expired_identity_is_not_revived_by_a_longer_model_operation(self):
        identity=replace(self.identity,expires_at=self.now+1)
        lease=self.store.begin(identity,0,'pending_'+'a'*24)
        self.now+=1
        self.assert_code('unauthorized',self.store.finish,identity,lease,'Question','Answer',0)
        self.assertEqual(self.rows(),[])

    def test_two_store_instances_cannot_both_claim_same_revision_or_finish_same_lease(self):
        second=AssistantChatStore(self.path,lambda:self.owner)
        barrier=threading.Barrier(2)
        def claim(store,suffix):
            barrier.wait(timeout=5)
            try:return store.begin(self.identity,0,'request_'+suffix*24)
            except MiniAppError as error:return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(claim,self.store,'a'),pool.submit(claim,second,'b')]
            results=[future.result(timeout=10) for future in futures]
        leases=[value for value in results if isinstance(value,ChatLease)]
        self.assertEqual(len(leases),1);self.assertIn('stale',results)
        lease=leases[0]
        self.assert_code('busy',second.begin,self.identity,lease.revision,'other_'+'c'*24)
        barrier=threading.Barrier(2)
        def finish(store):
            barrier.wait(timeout=5)
            try:store.finish(self.identity,lease,'Question','Answer',0);return 'saved'
            except MiniAppError as error:return error.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures=[pool.submit(finish,self.store),pool.submit(finish,second)]
            results=[future.result(timeout=10) for future in futures]
        self.assertCountEqual(results,['saved','stale']);self.assertEqual(len(self.rows()),1)

    def test_lease_snapshot_remains_immutable_and_abort_never_adds_a_partial_pair(self):
        self.exchange('Previous','Complete answer')
        lease=self.store.begin(self.identity,2,'pending_'+'a'*24)
        self.assertEqual(lease.pairs,(('Previous','Complete answer'),))
        self.store.abort(self.identity,lease)
        self.assertFalse(self.snapshot()['busy'])
        self.assertEqual([row[2:] for row in self.rows()],[('Previous','Complete answer')])
        self.exchange('Next','Next complete answer')
        self.assertEqual(lease.pairs,(('Previous','Complete answer'),))

    def test_snapshot_rejects_history_cleared_between_meta_and_pair_reads(self):
        self.exchange('Before clear','Before answer')
        with closing(sqlite3.connect(self.path)) as db:db.execute('PRAGMA journal_mode=WAL')
        second=AssistantChatStore(self.path,lambda:self.owner)
        original=self.store._records
        def read_after_clear(db,owner):
            second.clear(self.identity,2)
            return original(db,owner)
        with patch.object(self.store,'_records',side_effect=read_after_clear):
            self.assert_code('stale',self.store.snapshot,self.identity)
        self.assertEqual(self.snapshot()['messages'],[])
        self.assertEqual(self.snapshot()['revision'],3)

    def test_snapshot_result_cannot_mutate_persisted_or_later_views(self):
        self.exchange('Stored question','Stored answer')
        view=self.snapshot()
        view['messages'][0]['text']='Forged browser history'
        view['messages'].append({'role':'assistant','text':'Forged answer'})
        latest=self.snapshot()
        self.assertEqual(len(latest['messages']),2)
        self.assertEqual(latest['messages'][0]['text'],'Stored question')

    def test_db_owner_revoked_during_snapshot_cannot_return_old_owner_messages(self):
        self.exchange('PRIVATE_OWNER_QUOTE','PRIVATE_OWNER_REPLY')
        with closing(sqlite3.connect(self.path)) as db:db.execute('PRAGMA journal_mode=WAL')
        original=self.store._records
        def read_after_owner_change(db,owner):
            with closing(sqlite3.connect(self.path)) as changed,changed:
                changed.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
            return original(db,owner)
        with patch.object(self.store,'_records',side_effect=read_after_owner_change):
            self.assert_code('unauthorized',self.store.snapshot,self.identity)

    def test_guard_failure_after_pair_insert_rolls_back_pair_and_metadata(self):
        lease=self.store.begin(self.identity,0,'pending_'+'a'*24)
        before=(self.rows(),self.metadata());original=self.store._guard;calls=[0]
        def revoke(db,identity):
            calls[0]+=1
            if calls[0]==2:raise MiniAppError('unauthorized',401)
            return original(db,identity)
        with patch.object(self.store,'_guard',side_effect=revoke):
            self.assert_code('unauthorized',self.store.finish,self.identity,lease,'Question','Answer',0)
        self.assertEqual((self.rows(),self.metadata()),before)

    def test_invalid_utf8_type_and_length_never_commit_and_boundaries_roundtrip_exactly(self):
        lease=self.store.begin(self.identity,0,'pending_'+'a'*24)
        before=(self.rows(),self.metadata())
        for invalid in ('','x'*3501,'\ud800',None,b'bytes',True):
            for question,answer in ((invalid,'Answer'),('Question',invalid)):
                self.assert_code('invalid_request',self.store.finish,self.identity,lease,question,answer,0)
        self.assertEqual((self.rows(),self.metadata()),before)
        question='🧠'*3500;answer='Я'*3497+'\n\t '
        self.store.finish(self.identity,lease,question,answer,0)
        self.assertEqual(self.rows()[0][2:],(question,answer))

    def test_request_id_boundaries_and_invalid_types_never_claim_a_lease(self):
        for invalid in (None,True,42,'','a'*19,'a'*81,'a'*20+'\n','я'*20,'a'*20+'\x00'):
            self.assert_code('invalid_request',self.store.begin,self.identity,0,invalid)
        self.assertEqual(self.metadata(),[])
        first=self.store.begin(self.identity,0,'a'*20)
        self.store.abort(self.identity,first)
        second=self.store.begin(self.identity,2,'A_-'+'z'*77)
        self.assertEqual(len(second.request_id),80)

    def test_invalid_used_context_counts_and_forged_request_token_cannot_commit(self):
        self.exchange()
        lease=self.store.begin(self.identity,2,'pending_'+'a'*24)
        before=(self.rows(),self.metadata())
        for used in (True,False,None,'1',1.0,-1,2):
            self.assert_code('invalid_request',self.store.finish,self.identity,lease,'Question','Answer',used)
        self.assert_code('invalid_request',self.store.finish,self.identity,None,'Question','Answer',0)
        wrong=replace(lease,request_id='different_'+'b'*24)
        self.assert_code('stale',self.store.finish,self.identity,wrong,'Question','Answer',1)
        self.assertEqual((self.rows(),self.metadata()),before)

    def test_failure_of_final_fresh_snapshot_check_never_returns_private_data(self):
        self.exchange('Private question','Private answer')
        original=sqlite3.connect;calls=[0]
        def unavailable(*args,**kwargs):
            calls[0]+=1
            if calls[0]==2:raise sqlite3.OperationalError('synthetic fresh-view failure')
            return original(*args,**kwargs)
        with patch('owner_assistant_chat.sqlite3.connect',side_effect=unavailable):
            with self.assertRaises((sqlite3.Error,MiniAppError)):
                self.snapshot()
        self.assertEqual(len(self.rows()),1)

    def test_corrupt_stored_row_fails_closed_without_claiming_a_new_request(self):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO owner_assistant_chat_pairs VALUES(101,1,?,?)',(b'not-text','Answer'))
        before=self.metadata()
        self.assert_code('unavailable',self.store.snapshot,self.identity)
        self.assert_code('unavailable',self.store.begin,self.identity,0,'pending_'+'a'*24)
        self.assertEqual(self.metadata(),before)

    def test_snapshot_database_failure_does_not_return_a_successful_empty_conversation(self):
        self.exchange()
        before=(self.rows(),self.metadata())
        with patch.object(self.store,'_records',side_effect=sqlite3.OperationalError('synthetic unavailable')):
            with self.assertRaises((sqlite3.Error,MiniAppError)):
                self.snapshot()
        self.assertEqual((self.rows(),self.metadata()),before)


class ContextTailTests(unittest.TestCase):
    def test_exact12000_boundary_preserves_complete_exchanges_roles_and_unicode(self):
        pairs=(('Oldest ignored','Old answer'),('Я'*3000,'🧠'*3000),('q'*3000,'a'*3000))
        messages,count=context_messages(pairs)
        self.assertEqual(count,2)
        self.assertEqual([m['role'] for m in messages],['user','assistant','user','assistant'])
        self.assertEqual(sum(len(m['content'][0]['text']) for m in messages),MAX_HISTORY_CHARS)
        self.assertEqual(messages[1]['content'],[{'type':'output_text','text':'🧠'*3000}])

    def test_tail_never_jumps_over_a_large_newer_exchange_to_restore_older_context(self):
        pairs=(('Short obsolete promise','Old answer'),('q'*3500,'a'*3500),('Newest question','z'*3500))
        # Enlarge only the newest complete pair so the preceding 7000-char pair
        # cannot fit; the older short exchange must not be substituted.
        pairs=pairs[:-1]+(('n'*3000,'z'*3500),)
        messages,count=context_messages(pairs)
        self.assertEqual(count,1)
        self.assertEqual([m['content'][0]['text'] for m in messages],list(pairs[-1]))
        self.assertNotIn('obsolete',repr(messages))

    def test_empty_history_has_zero_messages_and_zero_used_pairs(self):
        self.assertEqual(context_messages(()),([],0))
