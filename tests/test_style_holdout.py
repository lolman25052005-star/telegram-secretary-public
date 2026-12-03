"""Formal routing and text preservation for thirty held-out synthetic situations."""
import unittest
import test_style_adaptation as adaptation_fixture
from style_holdout_cases import cases
from personalization import SemanticDecision, personalization_instructions, policy_prompt_data
from reply_style import format_owner_reply, DESIRED_STYLE_TRAITS


class StyleHoldoutTests(unittest.TestCase):
    setUp = adaptation_fixture.StyleAdaptationTests.setUp
    enable = adaptation_fixture.StyleAdaptationTests.enable
    category = adaptation_fixture.StyleAdaptationTests.category

    def test_thirty_independent_style_situations(self):
        self.assertEqual(len(cases()),30)
        self.assertEqual(set(row['style'] for row in cases()),set(DESIRED_STYLE_TRAITS))
        for index,case in enumerate(cases()):
            with self.subTest(case=case['id']):
                if case['category_style']:
                    self.category('Синтетическая проверка '+str(index),case['category_style'],index+1)
                special=case['style'] in {'flirt','troll'}
                self.enable(style=case['selected_style'],manual_activation=special,
                            expires_at=self.now+1200 if special else None)
                decision=self.store.evaluate(self.one,SemanticDecision(suggested_style=case['semantic_style'],
                    business_topic=case['business_topic'],serious_topic=case['serious_topic'],
                    stop_requested=case['stop_requested']))
                self.assertEqual(decision.effective_style,case['expected_style'])
                self.assertEqual(format_owner_reply(case['body']),case['expected_body'])
                self.assertFalse(decision.requires_owner_decision)
                policy=self.store.snapshot(self.one)
                self.assertLessEqual(len(personalization_instructions(policy_prompt_data(policy))),1600)
                self.assertEqual(self.store.examples(self.two,style=case['style']),())

    def test_individual_obligation_cannot_be_granted_by_any_category(self):
        for style in ('friendly','business','formal','organizer'):
            with self.subTest(style=style):
                self.category('Ограничение '+style,style,100)
                self.enable(style='auto')
                decision=self.store.evaluate(self.one,SemanticDecision(action='financial'))
                self.assertTrue(decision.requires_owner_decision)
