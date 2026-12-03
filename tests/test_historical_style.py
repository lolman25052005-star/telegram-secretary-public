"""Synthetic history lineage, revocation and runtime delivery fences only."""
from contextlib import closing
from dataclasses import replace
import json
import unittest
from unittest.mock import patch

import storage
import historical_style as history
from archive_history import HumanChatMapping, import_telegram_desktop
from archive_profiles import record_from_message, record_assistant_reply
from dialog_memory import OwnerCommand
from dialog_request import DialogRequest
from personalization import PersonalizationError, policy_prompt_data
from personalization_runtime import PersonalizedRuntimeMixin
from privacy_vault import PrivacyVault
import test_personalization as fixture


class HistoricalStyleTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp
    enable = fixture.PersonalizationTests.enable
    draft = fixture.PersonalizationTests.draft

    def record(self, **changes):
        message = {'id': 40, 'type': 'message', 'from_id': 'user101',
                   'date_unixtime': '1700000000', 'text': 'давай сначала уточним детали задачи'}
        return replace(record_from_message(101,202,message), **changes)

    def import_record(self, record):
        self.store.initialize(101)
        from archive_profiles import _ledger_schema
        with closing(self.store.connect()) as db,db:
            _ledger_schema(db)  # Verified-empty synthetic assistant inventory.
        payload = {'type':'personal_chat','id':record.chat_id,'messages':[{
            'type':'message','id':record.message_id,'from_id':'user'+str(record.sender_id),
            'date':record.sent_at,'text':record.text}]}
        import_telegram_desktop(json.dumps(payload).encode(),owner_id=101,
            mappings=[HumanChatMapping(101,record.chat_id,self.one.connection_id,True)],
            connect=self.store.connect,owner_guard=lambda:True)

    def register(self, record=None, *, key=None, export='a'*64, fingerprint=None):
        record = record or self.record(); key = key or self.one
        imported = history.digest(json.dumps([record.sender_id,record.sent_at,'text',record.text],ensure_ascii=False))
        return self.store.register_history_source(key,record=record,export_sha256=export,
            record_fingerprint=fingerprint or history.record_hash(record),imported_fingerprint=imported,
            expected_revision=self.store.snapshot(key).revision)

    def approved(self):
        self.enable(); record=self.record(); self.import_record(record)
        source=self.register(record)
        identifier=self.store.add_example(self.one,style='friendly',category='desired',source='history',
            text=record.text,source_id=source['source_id'],expected_revision=self.store.snapshot(self.one).revision)
        policy=self.store.approve_example(self.one,identifier,expected_revision=self.store.snapshot(self.one).revision)
        return record,source,identifier,policy

    def execute(self, sql, args=()):
        with closing(self.store.connect()) as db,db:
            db.execute(sql,args)

    def assert_revoked(self, before, draft=None):
        self.assertFalse(self.store.policy_current(before))
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.assertEqual(self.store.read_only().examples(self.one,style='friendly'),())
        if draft is not None:
            self.assertFalse(self.store.is_current(draft))
            with self.assertRaises(PersonalizationError): self.store.claim_send(draft)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute('SELECT status,revision FROM historical_style_sources').fetchone(),('revoked',2))

    def test_bound_history_is_honest_and_never_increases_manual_counts(self):
        record,source,identifier,policy=self.approved()
        self.assertEqual(source['source_revision'],1)
        self.assertEqual(source['record_schema'],'ArchiveRecord-v1')
        self.assertEqual(len(policy.history_sources),1)
        examples=self.store.examples(self.one,style='friendly')
        self.assertEqual(examples[0]['source'],'history')
        self.assertEqual(policy_prompt_data(policy,examples)['desired_examples'][0]['source'],'history')
        evidence=self.store.adaptation_view(self.one)['evidence']
        self.assertEqual(evidence['manual_samples'],0)
        self.assertEqual(evidence['approved_examples'],{'owner':0,'history':1,'ai':0})
        with closing(self.store.connect()) as db:
            row=db.execute('SELECT export_sha256,record_fingerprint,imported_fingerprint,sent_at,provenance FROM historical_style_sources').fetchone()
            self.assertEqual(row[0],'a'*64);self.assertEqual(row[1],history.record_hash(record))
            self.assertEqual(row[3:],(record.sent_at,'history/owner_unknown'))

    def test_unbound_legacy_history_can_be_reviewed_but_not_approved_or_prompted(self):
        policy=self.enable()
        identifier=self.store.add_example(self.one,style='friendly',category='desired',source='history',
            source_id='old-unbound-string',text='пример без проверяемого источника',expected_revision=policy.revision)
        with self.assertRaisesRegex(PersonalizationError,'history_source_invalid'):
            self.store.approve_example(self.one,identifier,expected_revision=policy.revision)
        self.execute('UPDATE personalization_examples SET approved=1')
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.assertEqual(self.store.adaptation_view(self.one)['evidence']['approved_examples']['history'],0)

    def test_exact_chat_connection_and_excerpt_are_required(self):
        record,source,_,_=self.approved()
        for key in (self.two,self.other):
            self.assertEqual(self.store.examples(key,style='friendly'),())
            with self.assertRaises(PersonalizationError): self.register(record,key=key)
        for key,text in ((self.one,'несуществующая цитата'),(self.two,record.text)):
            with self.assertRaises(PersonalizationError):
                self.store.add_example(key,style='friendly',category='desired',source='history',
                    source_id=source['source_id'],text=text,expected_revision=self.store.snapshot(key).revision)

    def test_bad_lineage_forwarded_quoted_assistant_naive_or_nonowner_source_rejected(self):
        self.import_record(self.record())
        with self.assertRaises(PersonalizationError): self.register(fingerprint='b'*64)
        for changes in ({'forwarded':{'present':True}}, {'quote':'цитата'}, {'has_quoted_entities':True},
                        {'via_bot':True}, {'role':'assistant'}, {'sender_id':202}, {'message_id':0},
                        {'date_basis':'export_date_timezone_unspecified'}, {'sent_at':'2024-01-01T00:00:00'}):
            with self.subTest(changes=changes),self.assertRaises(PersonalizationError):
                self.register(self.record(**changes))

    def test_import_edit_retires_examples_drafts_and_cannot_resurrect_original(self):
        record,source,_,before=self.approved();draft=self.draft()
        self.execute("UPDATE imported_chat_text SET text='изменённый источник'")
        self.assert_revoked(before,draft)
        self.execute('UPDATE imported_chat_text SET text=?',(record.text,))
        with self.assertRaises(PersonalizationError): self.register(record)
        self.assertEqual(self.store.examples(self.one,style='friendly'),())

    def test_import_deletion_revokes_without_runtime_polling(self):
        _,_,_,before=self.approved();draft=self.draft()
        self.execute('DELETE FROM imported_chat_text')
        self.assert_revoked(before,draft)

    def test_live_shadow_and_delete_only_event_revoke_old_import(self):
        _,_,_,before=self.approved();draft=self.draft()
        storage.save_message('business-A',202,40,101,'SYNTHETIC',None,'новая версия',None,None)
        self.assert_revoked(before,draft)

    def test_deleted_source_without_live_row_revokes_via_existing_event_hook(self):
        _,_,_,before=self.approved();draft=self.draft()
        self.store.forget_owner_style(self.one,[40])
        self.assert_revoked(before,draft)

    def test_assistant_ledger_match_after_approval_revokes_and_retains_history_provenance(self):
        record,_,_,before=self.approved();draft=self.draft()
        record_assistant_reply(101,'business-A',202,40,record.text,record.sent_at,
            origin='assistant_auto',connect=self.store.connect,owner_guard=lambda:True)
        self.assert_revoked(before,draft)

    def test_clear_memory_is_permanent_for_old_archive_and_does_not_touch_other_chat(self):
        _,_,_,before=self.approved();draft=self.draft()
        snapshot=self.memory.snapshot(self.one)
        self.memory.mutate_dialog(self.one,OwnerCommand(9001,101,101,1000),expected_revision=snapshot.revision,
            expected_global_revision=snapshot.global_revision,clear_memory=True)
        self.assert_revoked(before,draft)
        with self.assertRaises(PersonalizationError): self.register(export='c'*64)
        self.assertFalse(self.memory.snapshot(self.two).excluded)

    def test_exclusion_and_reenable_never_revive_existing_source(self):
        _,_,_,before=self.approved();draft=self.draft()
        self.execute('UPDATE dialog_memory SET excluded=1 WHERE chat_id=202 AND connection_id=?',('business-A',))
        self.execute('UPDATE dialog_memory SET excluded=0 WHERE chat_id=202 AND connection_id=?',('business-A',))
        self.assert_revoked(before,draft)

    def test_adaptation_off_on_does_not_revive_sources(self):
        _,_,_,before=self.approved();draft=self.draft()
        self.store.configure_adaptation(self.one,enabled=False,expected_revision=before.revision)
        self.store.configure_adaptation(self.one,enabled=True,expected_revision=self.store.snapshot(self.one).revision)
        self.assert_revoked(before,draft)

    def test_delete_example_blocks_same_message_even_from_another_export(self):
        _,_,identifier,before=self.approved();draft=self.draft()
        self.store.delete_example(self.one,identifier,expected_revision=before.revision)
        self.assert_revoked(before,draft)
        with self.assertRaises(PersonalizationError): self.register(export='c'*64)

    def test_unmapped_source_exclusion_retires_archive_instead_of_guessing_identity(self):
        _,_,_,before=self.approved();draft=self.draft()
        self.execute('INSERT INTO style_adaptation_exclusions VALUES(?,?,?,?)',
                     (101,'business-A',202,'legacy-unmapped-exclusion'))
        self.assert_revoked(before,draft)
        with self.assertRaises(PersonalizationError):self.register(export='c'*64)

    def test_privacy_fence_revokes_inflight_and_registry_cannot_bypass_it(self):
        PrivacyVault().initialize(101)
        _,_,_,before=self.approved();draft=self.draft()
        self.execute('INSERT INTO privacy_recipients(owner_id,connection_id,chat_id,history_after_sequence) VALUES(?,?,?,?)',
                     (101,'business-A',202,4))
        self.assert_revoked(before,draft)
        with self.assertRaises(PersonalizationError): self.register(export='c'*64)

    def test_prompt_rechecks_between_policy_snapshot_and_example_selection(self):
        _,_,_,before=self.approved()
        runtime=PersonalizedRuntimeMixin();runtime.personalization=self.store
        original=self.store.examples
        def edit(*args,**kwargs):
            value=original(*args,**kwargs)
            self.execute('DELETE FROM imported_chat_text')
            return value
        with patch.object(self.store,'examples',side_effect=edit),self.assertRaisesRegex(PersonalizationError,'stale'):
            runtime._personal_request(DialogRequest('Что дальше?'),self.memory.snapshot(self.one),before,None)

    def test_readonly_selection_does_not_mutate_legacy_database(self):
        _,_,_,before=self.approved()
        original=storage.DB_PATH.read_bytes()
        self.assertEqual(self.store.read_only().snapshot(self.one),before)
        self.assertEqual(self.store.read_only().examples(self.one,style='friendly')[0]['source'],'history')
        self.assertEqual(storage.DB_PATH.read_bytes(),original)


if __name__=='__main__':unittest.main()
