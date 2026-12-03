"""Synthetic authorized numeric history, including privacy-managed dialogues."""
from contextlib import closing
from dataclasses import replace
import json
import unittest

from archive_profiles import _ledger_schema,record_from_message
from dialog_request import DialogRequest
from personalization import PersonalizationError,policy_prompt_data,personalization_instructions,STYLES
from personalization_runtime import PersonalizedRuntimeMixin
from privacy_vault import PrivacyVault
import historical_style
import storage
import test_personalization as fixture


class HistoricalTraitsTests(unittest.TestCase):
    setUp=fixture.PersonalizationTests.setUp
    enable=fixture.PersonalizationTests.enable
    draft=fixture.PersonalizationTests.draft

    def setup_numeric(self):
        self.enable()
        vault=PrivacyVault();vault.initialize(101)
        with closing(self.store.connect()) as db,db:
            _ledger_schema(db)
            db.execute('INSERT OR REPLACE INTO privacy_policy VALUES(101,3)')
            db.execute('INSERT OR REPLACE INTO privacy_recipients VALUES(?,?,?,?,?,?,?,?)',
                       (101,'business-A',202,2,0,'none','',70))
        return tuple(record_from_message(101,202,{'id':i,'type':'message','from_id':'user101',
            'date_unixtime':str(1700000000+i),'text':('уникальная личная строка %s?'%i if i%2 else 'ещё синтетическая строка')})
            for i in range(40,50))

    def promote(self,records=None,*,expected_fence=None):
        records=records or self.setup_numeric()
        result=self.store.register_history_traits(self.one,records=records,
            record_fingerprints=tuple(historical_style.record_hash(r) for r in records),export_sha256='e'*64,
            expected_fence=expected_fence or self.store.history_numeric_fence(self.one),
            expected_revision=self.store.snapshot(self.one).revision)
        return records,result,self.store.snapshot(self.one)

    def execute(self,sql,args=()):
        with closing(self.store.connect()) as db,db: db.execute(sql,args)

    def assert_retired(self,policy,draft=None):
        self.assertFalse(self.store.policy_current(policy))
        self.assertEqual(self.store.snapshot(self.one).historical_measurements,{})
        if draft:
            self.assertFalse(self.store.is_current(draft))
            with self.assertRaises(PersonalizationError):self.store.claim_send(draft)

    def test_managed_privacy_accepts_only_numbers_without_import_or_raw_examples(self):
        records,result,policy=self.promote()
        self.assertEqual(result['samples'],10)
        data=policy_prompt_data(policy)
        self.assertEqual(data['desired_examples'],[])
        self.assertEqual(data['history_speech']['owner_unknown_samples'],10)
        self.assertEqual(data['history_speech']['question_percent'],50)
        self.assertEqual(data['history_speech']['owner_manual_history_samples'],0)
        self.assertEqual(self.store.adaptation_view(self.one)['evidence']['manual_samples'],0)
        evidence=self.store.adaptation_view(self.one)['evidence']
        self.assertEqual(evidence['historical_numeric_samples'],10)
        self.assertEqual(evidence['approved_examples'],{'owner':0,'history':0,'ai':0})
        self.assertEqual(evidence['status'],'available')
        runtime=PersonalizedRuntimeMixin();runtime.personalization=self.store
        privacy=PrivacyVault().snapshot(self.one)
        self.assertTrue(privacy.managed)
        request=runtime._personal_request(DialogRequest('Что дальше?'),self.memory.snapshot(self.one),policy,privacy)
        wire=json.loads(request.personalization)
        self.assertEqual(wire['history_speech'],data['history_speech'])
        self.assertEqual(wire['desired_examples'],[])
        for record in records:self.assertNotIn(record.text,request.payload())
        with closing(self.store.connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_chat_text'").fetchone())
            columns=[r[1] for r in db.execute('PRAGMA table_info(historical_numeric_sources)')]
            self.assertNotIn('text',columns);self.assertNotIn('sender_name',columns)
        for style in STYLES|{'auto'}:
            self.assertLessEqual(len(personalization_instructions({'style':style,'history_speech':data['history_speech']})),1600)

    def test_same_owner_other_chat_or_connection_never_inherits_numeric_profile(self):
        _,_,policy=self.promote()
        for key in (self.two,self.other):
            self.enable(key)
            self.assertEqual(self.store.snapshot(key).historical_measurements,{})

    def test_minimum_sample_and_wrong_record_scope_are_rejected(self):
        records=self.setup_numeric()
        for bad in (records[:9], records+(records[0],), tuple(replace(r,chat_id=303) for r in records)):
            with self.assertRaises(PersonalizationError):self.promote(bad)

    def test_identical_active_selection_is_idempotent_without_revision_or_draft_change(self):
        records,result,policy=self.promote();draft=self.draft()
        before=self.store.snapshot(self.one)
        _,repeated,after=self.promote(tuple(reversed(records)))
        self.assertFalse(repeated['changed'])
        self.assertEqual(repeated['profile_id'],result['profile_id'])
        self.assertEqual(after,before)
        self.assertTrue(self.store.is_current(draft))
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM historical_numeric_profiles').fetchone()[0],1)

    def test_blank_records_are_not_samples(self):
        records=self.setup_numeric()
        with self.assertRaises(PersonalizationError):self.promote((replace(records[0],text=' \n\t'),*records[1:]))
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM historical_numeric_profiles').fetchone()[0],0)

    def test_scope_revision_changed_after_preparation_blocks_promotion(self):
        records=self.setup_numeric();fence=self.store.history_numeric_fence(self.one)
        self.execute('UPDATE privacy_policy SET revision=revision+1 WHERE owner_id=101')
        with self.assertRaises(PersonalizationError):self.promote(records,expected_fence=fence)

    def test_privacy_change_retires_numeric_profile_but_does_not_rewrite_grants(self):
        _,_,policy=self.promote();draft=self.draft()
        self.execute('UPDATE privacy_recipients SET history_after_sequence=71 WHERE owner_id=101')
        self.assert_retired(policy,draft)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT history_after_sequence FROM privacy_recipients').fetchone()[0],71)

    def test_clear_or_exclusion_never_treats_old_archive_as_new_sequences(self):
        _,_,policy=self.promote();draft=self.draft()
        self.execute('INSERT INTO memory_archive_fences VALUES(?,?,?,?,?)',(101,'business-A',202,0,0))
        self.assert_retired(policy,draft)
        with self.assertRaises(PersonalizationError):self.store.history_numeric_fence(self.one)

    def test_chat_exclusion_off_on_is_durable(self):
        _,_,policy=self.promote();draft=self.draft()
        self.execute("UPDATE dialog_memory SET excluded=1 WHERE connection_id='business-A' AND chat_id=202")
        self.execute("UPDATE dialog_memory SET excluded=0 WHERE connection_id='business-A' AND chat_id=202")
        self.assert_retired(policy,draft)

    def test_source_edit_or_delete_event_retires_numeric_profile_without_raw_backing(self):
        _,_,policy=self.promote();draft=self.draft()
        self.store.forget_owner_style(self.one,[40])
        self.assert_retired(policy,draft)

    def test_new_live_shadow_and_late_assistant_key_revoke(self):
        _,_,policy=self.promote();draft=self.draft()
        self.execute("INSERT INTO conversation_ledger VALUES(?,?,?,?,?,?,?,?,?)",
            (101,'business-A',202,40,'assistant_auto','не возвращается','2023-11-14T22:13:20+00:00',None,''))
        self.assert_retired(policy,draft)

    def test_known_live_shadow_rejects_before_any_numeric_write(self):
        records=self.setup_numeric()
        storage.save_message('business-A',202,40,101,'SYNTHETIC',None,'новое содержание',None,None)
        with self.assertRaises(PersonalizationError):self.promote(records)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM historical_numeric_profiles').fetchone()[0],0)

    def test_live_identity_move_into_and_back_out_of_scope_durably_retires_numeric_profile(self):
        _,_,policy=self.promote();draft=self.draft()
        storage.save_message('business-A',303,40,101,'SYNTHETIC',None,'синтетическая версия',None,None)
        self.execute("UPDATE messages SET chat_id=202 WHERE business_connection_id='business-A' AND chat_id=303 AND message_id=40")
        self.execute("UPDATE messages SET chat_id=303 WHERE business_connection_id='business-A' AND chat_id=202 AND message_id=40")
        self.assert_retired(policy,draft)

    def test_disabling_adaptation_retains_monotonic_revision_and_cancels_draft(self):
        _,_,policy=self.promote();draft=self.draft()
        self.store.configure_adaptation(self.one,enabled=False,expected_revision=policy.revision)
        after=self.store.snapshot(self.one)
        self.assertGreater(after.revision,policy.revision);self.assertGreater(after.context_epoch,policy.context_epoch)
        self.assert_retired(policy,draft)

    def test_private_text_cannot_be_injected_into_numeric_wire(self):
        _,result,_=self.promote()
        with closing(self.store.connect()) as db,db:
            row=db.execute('SELECT traits FROM historical_numeric_profiles').fetchone()
            data=json.loads(row[0]);data['private_note']='never enter prompt'
            db.execute('UPDATE historical_numeric_profiles SET traits=?',(json.dumps(data),))
        with self.assertRaises(PersonalizationError):self.store.snapshot(self.one)

    def test_scoped_revoke_retires_exact_profile_and_draft_without_touching_other_chat(self):
        _,result,policy=self.promote();draft=self.draft()
        other=self.store.snapshot(self.two)
        for identifier,revision in (('wrong-id',1),(result['profile_id'],2)):
            with self.assertRaises(PersonalizationError):
                self.store.revoke_history_traits(self.one,identifier,expected_source_revision=revision,
                    expected_revision=self.store.snapshot(self.one).revision)
        self.assertTrue(self.store.is_current(draft))
        after=self.store.revoke_history_traits(self.one,result['profile_id'],expected_source_revision=1,
            expected_revision=self.store.snapshot(self.one).revision)
        self.assertEqual(after.historical_measurements,{})
        self.assertEqual(self.store.snapshot(self.two),other)
        self.assert_retired(policy,draft)

    def test_revoke_refuses_superseded_profile_instead_of_cancelling_new_selection(self):
        records,first,_=self.promote()
        changed=tuple(replace(r,text=r.text+'!') for r in records)
        _,second,policy=self.promote(changed)
        self.assertNotEqual(first['profile_id'],second['profile_id'])
        with self.assertRaises(PersonalizationError):
            self.store.revoke_history_traits(self.one,first['profile_id'],expected_source_revision=1,
                expected_revision=policy.revision)
        self.assertEqual(self.store.snapshot(self.one),policy)


if __name__=='__main__':unittest.main()
