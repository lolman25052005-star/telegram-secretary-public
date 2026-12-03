"""Stable style selection and bounded source edits, synthetic local inputs."""
from contextlib import closing
import sqlite3
import unittest
import test_personalization as fixture
storage=fixture.storage

class StableStyleTests(unittest.TestCase):
    setUp=fixture.PersonalizationTests.setUp
    enable=fixture.PersonalizationTests.enable
    def learn(self):
        self.enable()
        for i in range(1,7):
            self.store.observe_owner_style(self.one,i,'Привет! Давай уточним нужные детали '+str(i))
    def test_two_outliers_do_not_replace_representative_examples(self):
        self.learn()
        self.store.observe_owner_style(self.one,7,'НЕТ!!! ОТСТАНЬ')
        self.store.observe_owner_style(self.one,8,'ну')
        examples=self.store.examples(self.one,style='friendly')
        self.assertTrue(any('уточним' in row['text'] for row in examples))
        self.assertTrue(all('уточним' in row['text'] for row in examples[:2]))
    def test_edit_keeps_versions_for_explicit_owner_rollback(self):
        self.learn()
        version=self.store.adaptation_view(self.one)['version']
        self.store.observe_owner_style(self.one,6,'Новое описание способа общения')
        self.assertGreaterEqual(len(self.store.adaptation_view(self.one)['versions']),7)
        self.store.rollback_adaptation(self.one,version,expected_revision=self.store.snapshot(self.one).revision)
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            rows=db.execute('SELECT text FROM personalization_examples').fetchall()
        self.assertTrue(any('детали 6' in row[0] for row in rows))
        self.assertTrue(any('детали' in row[0] for row in rows))
    def test_only_explicit_use_rating_adds_owner_edited_ai_example(self):
        self.enable()
        policy=self.store.snapshot(self.one)
        draft=self.store.begin_draft(self.one,'synthetic-review',expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision,
            body='Исходный ответ модели')
        draft=self.store.update_draft(draft,'Моя аккуратная правка',owner_edited=True)
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.store.rate_draft(draft,'use')
        examples=self.store.examples(self.one,style='friendly')
        self.assertEqual(len(examples),1)
        item,=examples
        self.assertEqual(item['source'],'ai')
        self.assertTrue(item['source_id'].endswith(':1:owner_edit'))
        self.assertEqual(item['text'],'Моя аккуратная правка')
        self.assertTrue(self.store.is_current(draft))
        self.store.rate_draft(draft,'not_mine')
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
    def test_use_rating_does_not_learn_when_adaptation_is_disabled(self):
        self.enable()
        policy=self.store.snapshot(self.one)
        self.store.configure_adaptation(self.one,enabled=False,expected_revision=policy.revision)
        policy=self.store.snapshot(self.one)
        draft=self.store.begin_draft(self.one,'synthetic-disabled-review',expected_revision=policy.revision,
            expected_context_epoch=policy.context_epoch,expected_global_revision=policy.global_revision,
            body='Проверенный ответ модели')
        self.store.rate_draft(draft,'use')
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.assertTrue(self.store.is_current(draft))
if __name__=='__main__':unittest.main()
