"""Synthetic category/adaptation acceptance. No real conversations or paid calls."""
from contextlib import closing
import sqlite3
import unittest

import test_personalization as fixture
from contact_directory import ContactDirectory, ContactDirectoryError
from personalization import PersonalizationError, SemanticDecision, policy_prompt_data


class StyleAdaptationTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp
    enable = fixture.PersonalizationTests.enable
    draft = fixture.PersonalizationTests.draft

    def learn(self, first=1, last=6):
        for message in range(first,last+1):
            self.store.observe_owner_style(self.one,message,'короткий синтетический ответ '+str(message))

    def category(self, name, style, priority=0):
        directory=ContactDirectory()
        page=directory.list_contacts(101)
        result=directory.category_save(101,name=name,style=style,priority=priority,expected_revision=page['revision'])
        page=directory.list_contacts(101)
        person=next(row for row in page['items'] if row['telegram_user_id']==202)
        directory.category_members(101,result['category_id'],add_ids=[person['contact_id']],expected_revision=page['revision'])
        return directory,result['category_id']

    def test_priority_is_stable_and_individual_wins(self):
        self.enable()
        self.category('Синтетическая низкая','friendly',10)
        directory,identifier=self.category('Синтетическая высокая','business',30)
        policy=self.store.snapshot(self.one)
        self.assertEqual(policy_prompt_data(policy)['style'],'business')
        self.assertEqual(self.store.evaluate(self.one,SemanticDecision(suggested_style='friendly')).effective_style,'business')
        directory.category_save(101,name='Другое название',category_id=identifier,
            expected_revision=directory.list_contacts(101)['revision'])
        self.assertEqual(self.store.snapshot(self.one).category_style,'business')
        self.enable(style='formal')
        self.assertEqual(policy_prompt_data(self.store.snapshot(self.one))['style'],'formal')

    def test_equal_priority_sorted_by_stable_id_not_name(self):
        self.enable()
        self.category('Я первая по имени','formal',50)
        directory,_=self.category('А последняя по имени','organizer',50)
        page=directory.list_contacts(101)
        ordered=[row for row in page['categories'] if row['priority']==50]
        winner=min(ordered,key=lambda row:row['category_id'])
        for _ in range(3):
            self.assertEqual(self.store.snapshot(self.one).category_rule_id,winner['category_id'])
            self.assertEqual(policy_prompt_data(self.store.snapshot(self.one))['style'],winner['style'])

    def test_category_mutation_cancels_ready_reply_and_stale_cas(self):
        self.enable();self.draft()
        old=self.store.snapshot(self.one)
        directory,identifier=self.category('Проверка отмены','business',20)
        self.assertFalse(self.store.policy_current(old))
        self.assertEqual(self.store.pending_drafts(101)['pending_count'],0)
        page=directory.list_contacts(101)
        with self.assertRaises(ContactDirectoryError):
            directory.category_save(101,name='Нет',style='flirt',expected_revision=page['revision'])
        with self.assertRaises(ContactDirectoryError):
            directory.category_save(101,name='Нет',style='troll',expected_revision=page['revision'])
        self.assertEqual(self.store.snapshot(self.two).category_style,'auto')

    def test_off_persists_and_does_not_collect_but_edit_revokes_old_source(self):
        self.enable();self.learn()
        before=self.store.adaptation_view(self.one)
        self.store.configure_adaptation(self.one,enabled=False,expected_revision=self.store.snapshot(self.one).revision)
        self.learn(7,8)
        self.assertEqual(self.store.adaptation_view(self.one)['version'],before['version'])
        self.assertFalse(self.store.adaptation_view(self.one)['enabled'])
        self.store.observe_owner_style(self.one,6,'изменённый источник')
        with self.assertRaises(PersonalizationError):
            self.store.rollback_adaptation(self.one,before['version'],expected_revision=self.store.snapshot(self.one).revision)
        self.assertFalse(any(x['source_id']=='manual_owner_event:6' for x in self.store.examples(self.one,style='friendly',approved_only=False)))

    def test_rollback_is_local_bounded_and_invalidates_generation(self):
        self.enable();self.learn()
        old=self.store.snapshot(self.one)
        previous=self.store.adaptation_view(self.one)['version']
        self.learn(7,9)
        self.store.rollback_adaptation(self.one,previous,expected_revision=self.store.snapshot(self.one).revision)
        self.assertFalse(self.store.policy_current(old))
        self.assertEqual(self.store.snapshot(self.one).speech_measurements['samples'],6)
        self.assertEqual(self.store.examples(self.two,style='friendly'),())
        self.learn(10,50)
        self.assertEqual(len(self.store.adaptation_view(self.one)['versions']),20)

    def test_deleted_example_cannot_return_through_replay_or_rollback(self):
        self.enable();self.learn()
        item=self.store.examples(self.one,style='friendly')[0]
        previous=self.store.adaptation_view(self.one)['version']
        self.store.delete_example(self.one,item['example_id'],expected_revision=self.store.snapshot(self.one).revision)
        number=int(item['source_id'].split(':')[1])
        self.store.observe_owner_style(self.one,number,'короткий синтетический ответ '+str(number))
        self.assertFalse(any(x['source_id']==item['source_id'] for x in self.store.examples(self.one,style='friendly')))
        with self.assertRaises(PersonalizationError):
            self.store.rollback_adaptation(self.one,previous,expected_revision=self.store.snapshot(self.one).revision)

    def test_five_manual_samples_required_and_untrusted_origins_never_learn(self):
        self.enable();self.learn(1,4)
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        for index,origin in enumerate(('assistant','forward','owner_unknown','external'),10):
            self.store.observe_owner_style(self.one,index,'не использовать как автора',provenance=origin)
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.learn(5,5)
        self.assertEqual(len(self.store.examples(self.one,style='friendly')),2)

    def test_duplicate_latest_event_does_not_advance_version(self):
        self.enable();self.learn()
        state=self.store.adaptation_view(self.one)
        self.store.observe_owner_style(self.one,6,'короткий синтетический ответ 6')
        self.assertEqual(self.store.adaptation_view(self.one),state)

    def test_clear_memory_retires_rollback_snapshots(self):
        from dialog_memory import OwnerCommand
        self.enable();self.learn()
        version=self.store.adaptation_view(self.one)['version']
        snapshot=self.memory.snapshot(self.one)
        self.memory.mutate_dialog(self.one,OwnerCommand(9001,101,101,1000),expected_revision=snapshot.revision,
            expected_global_revision=snapshot.global_revision,clear_memory=True)
        self.assertEqual(self.store.adaptation_view(self.one)['versions'],[])
        with self.assertRaises(PersonalizationError):
            self.store.rollback_adaptation(self.one,version,expected_revision=self.store.snapshot(self.one).revision)

    def test_version_schema_does_not_change_legacy_sample_columns(self):
        self.enable();self.learn()
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertEqual(len(db.execute('PRAGMA table_info(personalization_examples)').fetchall()),11)
            self.assertEqual(len(db.execute('PRAGMA table_info(owner_speech_observations)').fetchall()),9)
            self.assertEqual(db.execute('SELECT count(*) FROM style_adaptation_versions').fetchone()[0],6)

    def test_readiness_distinguishes_manual_threshold_review_and_ai_origin(self):
        self.enable()
        self.assertEqual(self.store.adaptation_view(self.one)['evidence']['status'],'empty')
        self.learn(1,4)
        evidence=self.store.adaptation_view(self.one)['evidence']
        self.assertEqual(evidence['status'],'collecting')
        self.assertEqual(evidence['manual_samples'],4)
        self.assertEqual(evidence['approved_examples']['owner'],0)
        self.learn(5,5)
        evidence=self.store.adaptation_view(self.one)['evidence']
        self.assertEqual(evidence['status'],'available')
        self.assertEqual(evidence['manual_styles_ready'],['friendly'])
        self.assertGreater(evidence['approved_examples']['owner'],0)
        self.assertEqual(self.store.adaptation_view(self.two)['evidence']['status'],'empty')
        self.enable(self.two)
        policy=self.store.snapshot(self.two)
        identifier=self.store.add_example(self.two,style='friendly',category='desired',source='ai',
            text='Синтетический вариант для проверки',expected_revision=policy.revision)
        evidence=self.store.adaptation_view(self.two)['evidence']
        self.assertEqual(evidence['status'],'review_required')
        self.assertEqual(evidence['pending_review'],1)
        policy=self.store.approve_example(self.two,identifier,expected_revision=policy.revision)
        evidence=self.store.adaptation_view(self.two)['evidence']
        self.assertEqual(evidence['approved_examples'],{'owner':0,'history':0,'ai':1})
        self.assertEqual(evidence['manual_samples'],0)
        prompt=policy_prompt_data(policy,self.store.examples(self.two,style='friendly'))
        self.assertEqual(prompt['desired_examples'][0]['source'],'ai')
        self.assertEqual(prompt['owner_speech'],{})

    def test_calibration_finish_does_not_claim_approved_or_trained_style(self):
        policy=self.enable()
        for _ in range(3):
            _,policy=self.store.record_calibration_answer(self.one,expected_revision=policy.revision,
                style='friendly',text='Мой синтетический вариант')
        self.store.finish_calibration(self.one,expected_revision=policy.revision)
        evidence=self.store.adaptation_view(self.one)['evidence']
        self.assertEqual(evidence['status'],'review_required')
        self.assertEqual(evidence['pending_review'],3)
        self.assertEqual(evidence['manual_samples'],0)
        self.assertFalse(any(evidence['approved_examples'].values()))
