"""Synthetic policy, semantic stops and delivery lifecycle; no paid or live calls."""
from dataclasses import asdict,replace
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import tempfile
import unittest

import storage
from dialog_memory import DialogKey,DialogStore,OwnerCommand
from personalization import (PersonalizationStore,PersonalizationError,SemanticDecision,
                             VerificationEvidence,policy_prompt_data,personalization_instructions,STYLES)


class PersonalizationTests(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        previous=storage.DB_PATH;self.addCleanup(setattr,storage,'DB_PATH',previous)
        storage.DB_PATH=Path(temporary.name)/'synthetic.sqlite'
        storage.initialize_storage();storage.set_setting('owner_user_id','101')
        self.one=DialogKey(101,'business-A',202);self.two=DialogKey(101,'business-A',303)
        self.other=DialogKey(101,'business-B',202)
        self.memory=DialogStore()
        for key in (self.one,self.two,self.other):self.memory.ensure_dialog(key,'NOT_AN_ADDRESS_NAME')
        self.now=2000.0
        self.store=PersonalizationStore(clock=lambda:self.now)

    def enable(self,key=None,**kwargs):
        key=key or self.one
        return self.store.configure(key,expected_revision=self.store.snapshot(key).revision,enabled=True,**kwargs)

    def draft(self,*,key=None,event='message:1',body='Синтетический ответ',metadata=None):
        key=key or self.one;p=self.store.snapshot(key)
        return self.store.begin_draft(key,event,expected_revision=p.revision,expected_context_epoch=p.context_epoch,
                                      expected_global_revision=p.global_revision,
                                      body=body,metadata=metadata)

    def test_default_is_legacy_no_implicit_global_activation(self):
        policy=self.store.snapshot(self.one)
        self.assertFalse(policy.enabled);self.assertEqual(policy.style,'auto')
        self.assertEqual(policy.address_name,'');self.assertEqual(policy_prompt_data(policy),{})
        self.assertEqual(self.store.evaluate(self.one,SemanticDecision()).effective_style,'legacy')
        global_policy=self.store.global_settings(101)
        self.assertFalse(global_policy.enabled);self.assertFalse(global_policy.global_stealth)
        self.assertEqual((global_policy.normal_wait_seconds,global_policy.stealth_wait_seconds),(300,120))

    def test_signature_preference_is_independent_and_invalidates_existing_drafts(self):
        self.enable(); draft=self.draft(); before=self.store.snapshot(self.one)
        global_before=self.store.global_settings(101)
        updated=self.store.configure_global(101,expected_revision=global_before.revision,
                                            signature_enabled=False)
        self.assertFalse(updated.signature_enabled)
        self.assertFalse(updated.enabled);self.assertFalse(updated.global_stealth)
        self.assertEqual((updated.normal_wait_seconds,updated.stealth_wait_seconds),(300,120))
        self.assertFalse(self.store.policy_current(before));self.assertFalse(self.store.is_current(draft))
        self.assertFalse(self.store.snapshot(self.one).signature_enabled)
        with self.assertRaises(PersonalizationError):
            self.store.configure_global(101,expected_revision=updated.revision,signature_enabled='false')

    def test_global_activation_covers_known_chats_and_revision_cancels_drafts(self):
        global_policy=self.store.configure_global(101,expected_revision=0,enabled=True,global_stealth=True)
        self.assertEqual(global_policy.activated_at,self.now)
        for key in (self.one,self.two,self.other):
            self.assertTrue(self.store.snapshot(key).enabled)
            self.assertTrue(self.store.snapshot(key).global_stealth)
        old=self.store.snapshot(self.one);draft=self.draft()
        self.store.configure_global(101,expected_revision=1,normal_wait_seconds=301)
        self.assertFalse(self.store.policy_current(old));self.assertFalse(self.store.is_current(draft))
        with self.assertRaises(PersonalizationError):self.store.claim_send(draft)
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.begin_draft(self.one,'different',expected_revision=old.revision,
                expected_context_epoch=old.context_epoch,expected_global_revision=old.global_revision)
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.evaluate(self.one,SemanticDecision(),expected_global_revision=old.global_revision)

    def test_per_chat_disable_overrides_global_without_affecting_other_people(self):
        self.store.configure_global(101,expected_revision=0,enabled=True)
        self.store.configure(self.one,expected_revision=0,enabled=False)
        self.assertFalse(self.store.snapshot(self.one).enabled)
        self.assertTrue(self.store.snapshot(self.two).enabled)

    def test_owner_connection_chat_isolation_and_unknown_recipient_fail_closed(self):
        self.enable(style='formal')
        self.assertEqual(self.store.snapshot(self.two).style,'auto')
        self.assertFalse(self.store.snapshot(self.other).enabled)
        for key in (DialogKey(999,'business-A',202),DialogKey(101,'business-A',404)):
            with self.assertRaises(PersonalizationError):self.store.snapshot(key)
        storage.set_setting('owner_user_id','999')
        with self.assertRaises(PersonalizationError):self.store.global_settings(101)

    def test_configuration_cas_and_independent_parameters(self):
        policy=self.enable(style='friendly',parameters={'warmth':3,'profanity':0,'address':'vy'})
        self.assertEqual(policy.parameters['warmth'],3)
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.configure(self.one,expected_revision=0,style='formal')
        for params in ({'warmth':True},{'profanity':4},{'address':'username'},{'model':'sol'}):
            with self.assertRaises(PersonalizationError):
                self.store.configure(self.one,expected_revision=policy.revision,parameters=params)

    def test_style_cannot_grant_financial_calendar_or_time_authority(self):
        policy=self.enable(style='organizer')
        for action in ('financial','confirm_time','calendar_write','accept_request','external_message','resolve_conflict'):
            with self.subTest(action=action):
                decision=self.store.evaluate(self.one,SemanticDecision(action=action))
                self.assertTrue(decision.draft_only);self.assertTrue(decision.requires_owner_decision)
                with self.assertRaisesRegex(PersonalizationError,'authority'):
                    self.store.configure(self.one,expected_revision=policy.revision,authority={action:True})
        self.assertTrue(self.store.evaluate(self.one,SemanticDecision(action='propose_walk')).draft_only)
        self.enable(style='flirt',manual_activation=True)
        self.assertFalse(self.store.evaluate(self.one,SemanticDecision(action='propose_walk')).draft_only)

    def test_manual_flirt_required_and_semantic_business_stop_survives_restart(self):
        with self.assertRaisesRegex(PersonalizationError,'manual_mode_required'):
            self.enable(style='flirt')
        p=self.enable(style='flirt',manual_activation=True)
        self.assertEqual(self.store.evaluate(self.one,SemanticDecision()).effective_style,'flirt')
        decision=self.store.evaluate(self.one,SemanticDecision(task='negotiate',business_topic=True,suggested_style='business'),expected_revision=p.revision)
        self.assertEqual(decision.policy.special_state,'stopped_context')
        self.assertEqual(decision.effective_style,'business')
        restarted=PersonalizationStore(clock=lambda:self.now)
        self.assertEqual(restarted.evaluate(self.one,SemanticDecision()).effective_style,'friendly')
        self.assertEqual(restarted.snapshot(self.one).special_state,'stopped_context')
        # Ordinary parameter edits cannot reactivate a stopped manual mode.
        p=restarted.snapshot(self.one)
        restarted.configure(self.one,expected_revision=p.revision,parameters={'warmth':3})
        self.assertEqual(restarted.snapshot(self.one).special_state,'stopped_context')

    def test_troll_stop_requested_or_serious_is_durable_and_never_automatic(self):
        for index,metadata in enumerate((SemanticDecision(stop_requested=True),SemanticDecision(serious_topic=True))):
            self.enable(style='troll',manual_activation=True)
            result=self.store.evaluate(self.one,metadata)
            self.assertEqual(result.policy.special_state,'stopped_context')
            self.assertNotEqual(result.effective_style,'troll')
        self.enable(style='auto')
        self.assertEqual(self.store.evaluate(self.one,SemanticDecision(task='complaint')).effective_style,'friendly')
        with self.assertRaisesRegex(PersonalizationError,'semantic_invalid'):
            self.store.evaluate(self.one,{**asdict(SemanticDecision()),'suggested_style':'troll'})

    def test_manual_styles_are_exclusive_and_expiry_rejects_old_policy(self):
        p=self.enable(style='flirt',manual_activation=True,expires_at=self.now+1200)
        self.assertTrue(self.store.policy_current(p))
        self.now+=1200
        self.assertFalse(self.store.policy_current(p))
        p=self.store.snapshot(self.one)
        self.assertEqual(p.special_state,'stopped_context')
        p=self.store.configure(self.one,expected_revision=p.revision,style='troll',manual_activation=True)
        self.assertEqual((p.style,p.special_state),('troll','manual'))

    def test_automatic_style_uses_semantic_data_never_literal_keyword_trigger(self):
        self.enable()
        for style in ('friendly','business','formal','organizer'):
            self.assertEqual(self.store.evaluate(self.one,SemanticDecision(suggested_style=style)).effective_style,style)
        # No raw-text classifier or external requested style parameter exists.
        with self.assertRaises(PersonalizationError):self.store.evaluate(self.one,'включи troll')
        with self.assertRaises(PersonalizationError):self.store.evaluate(self.one,{'task':'chat'})

    def test_model_claim_of_verified_document_does_not_allow_send(self):
        self.enable()
        metadata=SemanticDecision(task='complaint',verification_required=True,verification='verified')
        result=self.store.evaluate(self.one,metadata)
        self.assertTrue(result.verification_required);self.assertTrue(result.draft_only)
        draft=self.draft(metadata=metadata)
        with self.assertRaisesRegex(PersonalizationError,'verification_required'):
            self.store.claim_send(draft,owner_confirmed=True)
        evidence=VerificationEvidence('server-verified-source',self.now-1,self.now+60,True)
        self.assertFalse(self.store.evaluate(self.one,metadata,verification_evidence=evidence).draft_only)
        self.assertEqual(self.store.claim_send(draft,verification_evidence=evidence),'Синтетический ответ')

    def test_stale_or_unvalidated_document_evidence_fails_closed(self):
        self.enable()
        metadata=SemanticDecision(verification_required=True)
        for evidence in (VerificationEvidence('source',self.now-60,self.now-1,True),
                         VerificationEvidence('source',self.now-1,self.now+60,False),
                         {'validated':True}):
            self.assertTrue(self.store.evaluate(self.one,metadata,verification_evidence=evidence).draft_only)

    def test_explicit_owner_unverified_ack_never_authorizes_automatic_send_or_stale_context(self):
        self.enable()
        metadata=SemanticDecision(verification_required=True,verification='unavailable',action='confirm_time')
        lease=self.draft(metadata=metadata)
        with self.assertRaisesRegex(PersonalizationError,'confirmation_required'):
            self.store.claim_send(lease,acknowledge_unverified_source=True)
        with self.assertRaisesRegex(PersonalizationError,'verification_required'):
            self.store.claim_send(lease,owner_confirmed=True)
        self.assertTrue(self.store.is_current(lease))
        self.store.invalidate_context(self.one,'new:review-race')
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.claim_send(lease,owner_confirmed=True,acknowledge_unverified_source=True)
        self.assertTrue(self.store.evaluate(self.one,metadata).draft_only)

    def test_review_migration_preserves_legacy_draft_schema_metadata_and_positional_insert(self):
        self.enable();lease=self.draft()
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            before=db.execute('SELECT * FROM personalization_drafts WHERE draft_id=?',(lease.draft_id,)).fetchone()
            db.execute('DROP TRIGGER personalization_draft_review_version')
            db.execute('DROP TRIGGER personalization_draft_review_delete')
            db.execute('DROP TABLE personalization_draft_review')
        self.store.snapshot(self.one)  # Upgrade a synthetic old schema in place.
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            self.assertEqual(db.execute('SELECT * FROM personalization_drafts WHERE draft_id=?',(lease.draft_id,)).fetchone(),before)
            self.assertEqual(len(db.execute('PRAGMA table_info(personalization_drafts)').fetchall()),14)
            self.assertEqual([row[1] for row in db.execute('PRAGMA table_info(personalization_draft_review)')],
                             ['owner_id','connection_id','chat_id','draft_id','version','details'])
            self.assertEqual(db.execute("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name LIKE 'personalization_draft_review_%'").fetchone()[0],2)
            legacy=list(before);legacy[3]='legacy-positional-id';legacy[4]='legacy-positional-event'
            db.execute('INSERT INTO personalization_drafts VALUES('+','.join('?' for _ in legacy)+')',legacy)
        fresh=self.store.update_draft(lease,'Сохранённая правка владельца.',owner_edited=True)
        self.store.claim_send(fresh,owner_confirmed=True)
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            raw=db.execute('SELECT metadata FROM personalization_drafts WHERE draft_id=?',(lease.draft_id,)).fetchone()[0]
            # The pre-upgrade exact-field SemanticDecision parser still accepts it.
            self.assertEqual(set(json.loads(raw)),set(asdict(SemanticDecision())))
            self.assertEqual(SemanticDecision.parse(json.loads(raw)),SemanticDecision())
            details=db.execute('SELECT details FROM personalization_draft_review WHERE draft_id=?',(lease.draft_id,)).fetchone()[0]
            self.assertNotIn('Сохранённая правка владельца.',details)
            self.assertEqual(json.loads(details)['body_origin'],'owner_edit')

    def test_review_receipt_is_removed_by_version_clear_and_delete_even_for_legacy_sql(self):
        self.enable();lease=self.draft()
        fresh=self.store.update_draft(lease,'Первая правка.',owner_edited=True)
        self.store.claim_send(fresh,owner_confirmed=True)
        self.store.finish_delivery(fresh,outcome='sent')
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_draft_review').fetchone()[0],1)
            db.execute("UPDATE personalization_drafts SET body='',version=version+1 WHERE draft_id=?",(lease.draft_id,))
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_draft_review').fetchone()[0],0)
        another=self.draft(event='delete-case')
        self.store.update_draft(another,'Удаляемая правка.',owner_edited=True)
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_draft_review').fetchone()[0],1)
            db.execute('DELETE FROM personalization_drafts WHERE draft_id=?',(another.draft_id,))
            self.assertEqual(db.execute('SELECT count(*) FROM personalization_draft_review').fetchone()[0],0)

    def test_context_event_dedup_cancel_old_result_no_replay(self):
        self.enable();lease=self.draft();old=self.store.snapshot(self.one)
        changed=self.store.invalidate_context(self.one,'incoming:2')
        self.assertEqual(changed.context_epoch,1)
        self.assertEqual(self.store.invalidate_context(self.one,'incoming:2').context_epoch,1)
        self.assertFalse(self.store.is_current(lease));self.assertFalse(self.store.policy_current(old))
        self.assertIsNone(self.draft())
        with self.assertRaises(PersonalizationError):self.store.claim_send(lease)

    def test_owner_boundary_orders_equal_timestamp_by_message_id(self):
        self.enable();lease=self.draft()
        self.store.note_owner_message(self.one,'owner10',sent_at=1900,message_id=10)
        self.assertFalse(self.store.is_current(lease))
        self.assertEqual(self.store.owner_boundary(self.one),(1900.0,10))
        self.store.note_owner_message(self.one,'owner9',sent_at=1900,message_id=9)
        self.store.note_owner_message(self.one,'older',sent_at=1899,message_id=50)
        self.assertEqual(self.store.owner_boundary(self.one),(1900.0,10))
        self.store.note_owner_message(self.one,'owner11',sent_at=1900,message_id=11)
        self.assertEqual(self.store.owner_boundary(self.one),(1900.0,11))
        self.assertEqual(self.store.snapshot(self.one).context_epoch,2)
        self.assertEqual(self.store.owner_boundary(self.two),(0.0,0))

    def test_owner_boundary_before_profile_never_grants_unknown_dialogue_access(self):
        unknown=DialogKey(101,'new-connection',909)
        self.assertEqual(self.store.owner_boundary(unknown),(0.0,0))
        self.store.note_owner_message(unknown,'owner-first',sent_at=1900,message_id=10)
        self.assertEqual(self.store.owner_boundary(unknown),(1900.0,10))
        with self.assertRaisesRegex(PersonalizationError,'unknown_dialogue'):
            self.store.snapshot(unknown)
        with self.assertRaisesRegex(PersonalizationError,'owner_denied'):
            self.store.owner_boundary(DialogKey(999,'new-connection',909))

    def test_draft_update_cas_claim_once_and_uncertain_never_retry(self):
        self.enable();old=self.draft(body='')
        new=self.store.update_draft(old,'Исправленный ответ')
        with self.assertRaises(PersonalizationError):self.store.update_draft(old,'Перезапись')
        self.assertEqual(self.store.claim_send(new),'Исправленный ответ')
        self.assertFalse(self.store.is_current(new))
        self.assertTrue(self.store.finish_delivery(new,outcome='uncertain'))
        self.assertFalse(self.store.finish_delivery(new,outcome='sent'))
        self.assertIsNone(self.draft())
        with self.assertRaises(PersonalizationError):self.store.claim_send(new)

    def test_owner_confirmation_does_not_skip_context_revocation(self):
        self.enable();lease=self.draft(metadata=SemanticDecision(action='confirm_time'))
        with self.assertRaisesRegex(PersonalizationError,'confirmation_required'):self.store.claim_send(lease)
        self.store.invalidate_context(self.one,'owner:2')
        with self.assertRaisesRegex(PersonalizationError,'stale'):self.store.claim_send(lease,owner_confirmed=True)

    def test_drafts_and_get_are_scoped_and_rejection_is_final(self):
        self.enable();self.enable(key=self.two)
        lease=self.draft()
        self.assertEqual(len(self.store.list_drafts(self.one)),1)
        self.assertEqual(self.store.list_drafts(self.two),())
        with self.assertRaisesRegex(PersonalizationError,'missing'):self.store.get_draft(self.two,lease.draft_id)
        self.assertTrue(self.store.reject_draft(lease))
        self.assertEqual(self.store.get_draft(self.one,lease.draft_id)['state'],'rejected')
        self.assertIsNone(self.draft())

    def test_scope_invalidation_reaches_retired_drafts_once_and_stays_scoped(self):
        self.store.configure_global(101,expected_revision=0,enabled=True)
        one=self.draft();two=self.draft(key=self.two);other=self.draft(key=self.other)
        self.assertEqual(self.store.invalidate_scope(101,connection_id='business-A',event_key='pause:1'),2)
        self.assertFalse(self.store.is_current(one));self.assertFalse(self.store.is_current(two))
        self.assertTrue(self.store.is_current(other))
        self.assertEqual(self.store.invalidate_scope(101,connection_id='business-A',event_key='pause:1'),0)
        self.assertEqual(self.store.invalidate_scope(101,event_key='global:2'),3)
        self.assertFalse(self.store.is_current(other))

    def test_draft_ttl_does_not_extend_when_owner_edits(self):
        self.enable();lease=self.draft()
        self.now+=1199;lease=self.store.update_draft(lease,'Правка')
        self.assertTrue(self.store.is_current(lease))
        self.now+=1
        self.assertFalse(self.store.is_current(lease))
        with self.assertRaisesRegex(PersonalizationError,'stale'):self.store.claim_send(lease,owner_confirmed=True)

    def test_legacy_grok_stop_cas_cannot_stop_newer_manual_selection_or_other_chat(self):
        self.memory.clock=lambda:self.now
        policy=self.enable()
        original=self.memory.snapshot(self.one)
        self.assertTrue(self.memory.mutate_dialog(self.one,OwnerCommand(999,101,101,1),
            expected_revision=original.revision,expected_global_revision=original.global_revision,style='mock'))
        active=self.memory.snapshot(self.one)
        newer=self.store.stop_legacy_grok(self.one,expected_personal_revision=policy.revision,
            expected_global_revision=policy.global_revision,expected_dialog_revision=active.revision,
            expected_style=active.style,expected_expires_at=active.grok_expires_at)
        self.assertEqual(self.memory.snapshot(self.one).style,'normal')
        self.assertEqual(newer.special_state,'stopped_context')
        current=self.memory.snapshot(self.one)
        self.memory.mutate_dialog(self.one,OwnerCommand(999,101,101,2),expected_revision=current.revision,
            expected_global_revision=current.global_revision,style='aggressive')
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.stop_legacy_grok(self.one,expected_personal_revision=newer.revision,
                expected_global_revision=newer.global_revision,expected_dialog_revision=active.revision,
                expected_style=active.style,expected_expires_at=active.grok_expires_at)
        self.assertEqual(self.memory.snapshot(self.one).style,'aggressive')
        self.assertEqual(self.memory.snapshot(self.two).style,'normal')

    def test_name_never_comes_from_contact_or_export_label(self):
        self.enable();p=self.store.snapshot(self.one)
        self.assertEqual(policy_prompt_data(p)['address_name'],'')
        for source in ('display_name','export_label','username'):
            with self.assertRaisesRegex(PersonalizationError,'source_invalid'):
                self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',source=source)

    def test_confirmed_name_and_strong_scoped_history_only(self):
        self.enable();p=self.store.snapshot(self.one)
        storage.save_message('business-A',202,1,202,'UNTRUSTED_LABEL',None,'Меня зовут Саша',None,None)
        p=self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',status='history_inferred',
            source='message',source_id=1,evidence='Меня зовут Саша',evidence_strength='strong')
        self.assertEqual(p.address_name,'Саша')
        with self.assertRaises(PersonalizationError):
            self.store.set_profile_name(self.other,expected_revision=0,name='Саша',status='history_inferred',
                source='message',source_id=1,evidence='Меня зовут Саша',evidence_strength='strong')
        p=self.store.set_profile_name(self.one,expected_revision=p.revision,name='Александр',status='confirmed')
        self.assertEqual(p.address_name,'Александр')

    def test_mention_of_other_person_stays_candidate_not_address(self):
        self.enable();p=self.store.snapshot(self.one)
        storage.save_message('business-A',202,1,202,'LABEL',None,'Саша не пришёл сегодня',None,None)
        p=self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',status='history_inferred',
            source='message',source_id=1,evidence='Саша не пришёл сегодня')
        self.assertEqual(p.address_name,'')
        with self.assertRaisesRegex(PersonalizationError,'evidence_weak'):
            self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',status='history_inferred',
                source='message',source_id=1,evidence='Саша не пришёл сегодня',evidence_strength='strong')

    def test_deleted_name_evidence_rejects_prepared_policy_and_address(self):
        self.enable();p=self.store.snapshot(self.one)
        storage.save_message('business-A',202,1,202,'LABEL',None,'Я Саша',None,None)
        p=self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',status='history_inferred',
            source='message',source_id=1,evidence='Я Саша',evidence_strength='strong')
        draft=self.draft()
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            db.execute('UPDATE messages SET deleted=1 WHERE chat_id=202 AND message_id=1')
        self.assertFalse(self.store.policy_current(p))
        self.assertFalse(self.store.is_current(draft))
        current=self.store.snapshot(self.one)
        self.assertEqual(current.address_name,'')
        self.assertEqual(self.store.snapshot(self.one).revision,current.revision)

    def test_cherry_picked_self_introduction_quote_is_not_strong_identity(self):
        p=self.enable()
        storage.save_message('business-A',202,1,202,'LABEL',None,'Друг сказал: Я Саша',None,None)
        with self.assertRaisesRegex(PersonalizationError,'evidence_weak'):
            self.store.set_profile_name(self.one,expected_revision=p.revision,name='Саша',status='history_inferred',
                source='message',source_id=1,evidence='Я Саша',evidence_strength='strong')

    def test_examples_observed_desired_approval_and_dialogue_scope(self):
        p=self.enable()
        observed=self.store.add_example(self.one,expected_revision=p.revision,style='friendly',category='observed',source='history',source_id='message:1',text='Наблюдение')
        ai=self.store.add_example(self.one,expected_revision=p.revision,style='friendly',category='desired',source='ai',text='ИИ @example и user@example.test')
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        p=self.store.approve_example(self.one,ai,expected_revision=p.revision)
        examples=self.store.examples(self.one,style='friendly')
        self.assertEqual(len(examples),1);self.assertNotIn('@example',examples[0]['text'])
        self.assertEqual(self.store.examples(self.two,style='friendly'),())
        data=policy_prompt_data(p,examples)
        self.assertEqual(len(data['desired_examples']),1)
        with self.assertRaisesRegex(PersonalizationError,'not_approved'):
            policy_prompt_data(p,[dict(examples[0],approved=0)])

    def test_learning_record_cannot_make_ai_agreement_confirmed(self):
        p=self.enable()
        with self.assertRaisesRegex(PersonalizationError,'confirmation_required'):
            self.store.record_memory(self.one,expected_revision=p.revision,kind='agreement',text='Обещание',
                source='ai',source_id='generation:1',source_date='2026-10-06',owner_confirmed=True)
        self.store.record_memory(self.one,expected_revision=p.revision,kind='agreement',text='Предположение',
                source='ai',source_id='generation:1',source_date='2026-10-06')
        self.assertEqual(self.store.memories(self.one,kind='agreement')[0]['owner_confirmed'],0)
        self.assertEqual(self.store.memories(self.one,kind='fact'),())
        self.assertEqual(self.store.memories(self.two,kind='agreement'),())

    def test_calibration_three_to_five_rounds_no_initial_suggested_answers(self):
        self.enable()
        for round_number in range(5):
            prompt=self.store.calibration_prompt(self.one)
            self.assertEqual(prompt['round'],round_number)
            self.assertEqual(prompt['suggested_answers'],[])
            self.assertEqual(prompt['can_finish'],round_number>=3)
            p=self.store.snapshot(self.one)
            _,p=self.store.record_calibration_answer(self.one,expected_revision=p.revision,style='friendly',text=f'Мой пример {round_number}')
        self.assertFalse(self.store.calibration_prompt(self.one)['complete'])
        p=self.store.finish_calibration(self.one,expected_revision=p.revision)
        self.assertTrue(self.store.calibration_prompt(self.one)['complete'])
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        with self.assertRaisesRegex(PersonalizationError,'complete'):
            self.store.record_calibration_answer(self.one,expected_revision=p.revision,style='friendly',text='Лишний')

    def test_compact_instructions_only_selected_style(self):
        for style in STYLES|{'auto'}:
            value=personalization_instructions({'style':style})
            self.assertLessEqual(len(value),1600)
        self.assertNotIn('Флирт',personalization_instructions({'style':'business'}))
        with self.assertRaises(PersonalizationError):personalization_instructions({'style':'custom'})

    def test_calibration_can_finish_after_three_not_before_without_approving_examples(self):
        p=self.enable()
        with self.assertRaises(PersonalizationError):self.store.finish_calibration(self.one,expected_revision=p.revision)
        for index in range(3):
            _,p=self.store.record_calibration_answer(self.one,expected_revision=p.revision,style='friendly',text=f'Ответ {index}')
        p=self.store.finish_calibration(self.one,expected_revision=p.revision)
        self.assertTrue(p.calibration_complete)
        self.assertEqual(self.store.examples(self.one,style='friendly'),())


if __name__=='__main__':unittest.main()
