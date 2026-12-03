"""Owner speech provenance, category isolation and visible formatting behavior."""
import json
from contextlib import closing
import sqlite3
import unittest

import test_personalization as fixture
from contact_directory import ContactDirectory
from dialog_memory import OwnerCommand
from personalization import policy_prompt_data
from reply_style import format_owner_reply


class OwnerStyleTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp
    enable = fixture.PersonalizationTests.enable

    def audience(self, *chats):
        directory = ContactDirectory()
        book = directory.list_contacts(101)
        category = next(c for c in book['categories'] if c['name'] == 'Мои студенты')
        ids = [c['contact_id'] for c in book['items'] if c['telegram_user_id'] in chats]
        directory.category_members(101, category['category_id'], add_ids=ids,
                                   expected_revision=book['revision'])
        return directory, category['category_id']

    def test_category_is_in_prompt_and_manual_style_wins(self):
        self.enable()
        directory, category = self.audience(202)
        policy = self.store.snapshot(self.one)
        data = policy_prompt_data(policy)
        self.assertEqual(data['contact_categories'], ['Мои студенты'])
        self.assertEqual(data['style'], 'business')
        self.assertNotIn('Мои студенты', json.dumps(policy_prompt_data(self.store.snapshot(self.two)), ensure_ascii=False))
        self.enable(style='formal')
        self.assertEqual(policy_prompt_data(self.store.snapshot(self.one))['style'], 'formal')
        policy = self.store.snapshot(self.one)
        directory.category_delete(101, category, expected_revision=directory.list_contacts(101)['revision'])
        self.assertFalse(self.store.policy_current(policy))

    def test_learning_retains_only_bounded_numeric_traits_and_replaces_edits(self):
        self.enable()
        for number in range(1, 207):
            self.store.observe_owner_style(self.one, number, 'синтетический приватный текст')
        policy = self.store.snapshot(self.one)
        self.assertEqual(policy.speech_measurements['samples'], 200)
        self.assertEqual(policy.speech_measurements['lowercase_start_percent'], 100)
        self.assertNotIn('приватный', json.dumps(policy_prompt_data(policy), ensure_ascii=False))
        self.store.observe_owner_style(self.one, 206, 'Исправление')
        self.assertEqual(self.store.snapshot(self.one).speech_measurements['samples'], 200)
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            columns = [r[1] for r in db.execute('PRAGMA table_info(owner_speech_observations)')]
        self.assertNotIn('text', columns)
        self.assertNotIn('quote', columns)

    def test_category_fallback_uses_only_numeric_traits_in_same_connection(self):
        self.enable(); self.enable(self.two); self.enable(self.other)
        self.audience(202, 303)
        for number in range(1, 7):
            self.store.observe_owner_style(self.one, number, 'короткая реплика')
        traits = self.store.snapshot(self.two).speech_measurements
        self.assertEqual(traits['scope'], 'category')
        self.assertEqual(traits['samples'], 6)
        self.assertEqual(self.store.snapshot(self.other).speech_measurements, {})

    def test_deletion_and_memory_clear_forget_observations(self):
        self.enable()
        for number in range(1, 7):
            self.store.observe_owner_style(self.one, number, 'да помогу')
        self.store.forget_owner_style(self.one, (6,))
        self.assertEqual(self.store.snapshot(self.one).speech_measurements['samples'], 5)
        snap = self.memory.snapshot(self.one)
        self.memory.mutate_dialog(self.one, OwnerCommand(999, 101, 101, 1000),
            expected_revision=snap.revision, expected_global_revision=snap.global_revision, clear_memory=True)
        self.assertEqual(self.store.snapshot(self.one).speech_measurements, {})

    def test_explicit_format_keeps_data_and_code(self):
        self.assertEqual(format_owner_reply('да, помогу 🙂.'), 'да, помогу')
        self.assertEqual(format_owner_reply('срок 12.10.2026, время 18.30.'), 'срок 12.10.2026, время 18.30')
        for text in ('https://example.org/file.pdf', 'https://example.org/🙂.pdf',
                     '`print("🙂.")`', 'см. п. 2 и т.д.', '```python\nx = "🙂."\n```', '1.'):
            self.assertEqual(format_owner_reply(text), text)
        self.assertEqual(format_owner_reply('да 👩‍💻'), 'да')

    def test_short_chat_lines_and_plain_prose_after_a_link(self):
        source = 'Спасибо. Уже вижу.\nВот https://example.org/index.pdf, посмотри.\nУдобно?'
        expected = 'Спасибо. Уже вижу\nВот https://example.org/index.pdf, посмотри\nУдобно?'
        self.assertEqual(format_owner_reply(source), expected)
        self.assertEqual(format_owner_reply('В `text.end` есть пример.'), 'В `text.end` есть пример')
        for literal in ('Через https://example.org/path.', 'Адрес host.example.org.',
                        'Инструкция в file.pdf.', 'Автор А. И.', 'Подожди...',
                        '> Цитата из документа.', '1. Первый пункт.', 'Текст ' * 50 + 'готов.'):
            with self.subTest(literal=literal):
                self.assertEqual(format_owner_reply(literal), literal)

    def test_draft_preview_normalizes_generated_text_only(self):
        policy = self.enable()
        lease = self.store.begin_draft(self.one, 'short-draft',
            expected_revision=policy.revision, expected_context_epoch=policy.context_epoch,
            body='Спасибо.\nРазберусь.')
        self.assertEqual(self.store.get_draft(self.one, lease.draft_id)['body'], 'Спасибо\nРазберусь')
        lease = self.store.update_draft(lease, 'Понял.')
        self.assertEqual(self.store.get_draft(self.one, lease.draft_id)['body'], 'Понял')
        manual = 'Хорошо.\nСпасибо 🙂.'
        lease = self.store.update_draft(lease, manual, owner_edited=True)
        self.assertEqual(self.store.get_draft(self.one, lease.draft_id)['body'], manual)
        self.assertEqual(self.store.claim_send(lease, owner_confirmed=True), manual)

    def test_live_examples_stay_in_their_dialogue_and_are_removed_with_source(self):
        self.enable();self.enable(self.two)
        for number in range(1,7):
            self.store.observe_owner_style(self.one, number, 'да, помогу с вопросом')
        examples = self.store.examples(self.one, style='friendly')
        self.assertEqual(len(examples),2)
        self.assertTrue(all(x['approved'] and x['source']=='owner' for x in examples))
        self.assertEqual(self.store.examples(self.two, style='friendly'),())
        for example in examples:
            number=int(example['source_id'].split(':')[1])
            self.store.forget_owner_style(self.one,(number,))
        self.assertEqual(self.store.examples(self.one, style='friendly'),())

    def test_confirmed_assistant_ledger_wins_over_an_unmarked_owner_echo(self):
        from archive_profiles import record_assistant_reply
        self.enable()
        record_assistant_reply(101,'business-A',202,77,'синтетический ответ ИИ',
            '2026-10-10T10:00:00+00:00',origin='assistant_auto',
            connect=lambda:sqlite3.connect(fixture.storage.DB_PATH),owner_guard=lambda:True)
        self.store.observe_owner_style(self.one,77,'синтетический ответ ИИ')
        self.assertEqual(self.store.examples(self.one,style='friendly'),())
        self.assertEqual(self.store.snapshot(self.one).speech_measurements,{})

