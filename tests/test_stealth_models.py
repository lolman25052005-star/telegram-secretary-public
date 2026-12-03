"""Owner-scoped model choice keeps memory/authority and rejects stale delivery."""
import unittest
from dataclasses import replace

import test_personalization as fixture
from personalization import PersonalizationError, SemanticDecision


class StealthModelStoreTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp

    def test_new_default_is_auto_and_global_choice_inherits_without_sharing_context(self):
        old = self.store.snapshot(self.one)
        self.assertEqual(old.stealth_model, 'auto')
        self.store.configure_global(101, expected_revision=0, enabled=True, stealth_model='luna')
        for key in (self.one,self.two,self.other):
            policy = self.store.snapshot(key)
            self.assertEqual(policy.stealth_model, 'luna')
            self.assertIsNone(policy.stealth_model_override)
        self.assertFalse(self.store.policy_current(old))

    def test_person_choice_isolated_and_inherit_restores_latest_global(self):
        old = self.store.snapshot(self.one)
        chosen = self.store.configure(self.one,expected_revision=old.revision,stealth_model='luna')
        self.assertEqual((chosen.stealth_model,chosen.stealth_model_override),('luna','luna'))
        self.assertEqual(self.store.snapshot(self.two).stealth_model,'auto')
        self.store.configure_global(101,expected_revision=0,stealth_model='auto')
        self.assertEqual(self.store.snapshot(self.one).stealth_model,'luna')
        chosen = self.store.configure(self.one,expected_revision=chosen.revision,stealth_model='inherit')
        self.assertEqual(chosen.stealth_model,'auto')
        self.assertIsNone(chosen.stealth_model_override)
        self.assertFalse(chosen.enabled)

    def test_bad_model_types_and_other_providers_cannot_change_choice(self):
        for value in ('grok','inherit','other',True,[],{}):
            with self.subTest(value=value),self.assertRaises(PersonalizationError):
                self.store.configure_global(101,expected_revision=0,stealth_model=value)
        self.assertEqual(self.store.global_settings(101).revision,0)
        for value in ('grok',True,[],{}):
            with self.subTest(value=value),self.assertRaises(PersonalizationError):
                self.store.configure(self.one,expected_revision=0,stealth_model=value)
        self.assertEqual(self.store.snapshot(self.one).revision,0)

    def test_academic_work_and_materials_require_owner_despite_model_false_flag(self):
        self.store.configure_global(101,expected_revision=0,enabled=True)
        for action in ('academic_task','share_material'):
            decision=self.store.evaluate(self.one,SemanticDecision(action=action,task='information'))
            self.assertTrue(decision.draft_only)
            self.assertTrue(decision.requires_owner_decision)
        organization=self.store.evaluate(self.one,SemanticDecision(action='ordinary_reply',task='organize'))
        self.assertFalse(organization.draft_only)

    def test_learner_permissions_cannot_be_granted_by_general_style_settings(self):
        for action in ('academic_task','share_material'):
            with self.assertRaisesRegex(PersonalizationError,'requires_owner'):
                self.store.configure(self.one,expected_revision=0,authority={action:True})


if __name__ == '__main__':
    unittest.main()
