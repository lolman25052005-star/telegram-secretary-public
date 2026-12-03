"""Synthetic desktop exports only; no user data, media reads or network."""
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
from archive_history import (ArchiveRejected, HumanChatMapping, archived_context,
                             import_telegram_desktop)


def message(number=1, text='Синтетический архивный текст', sender=202, **extra):
    return dict(id=number, type='message', date='2026-09-01T12:00:00',
                from_id='user' + str(sender), text=text, **extra)


def chat(number=202, messages=None, kind='personal_chat', **extra):
    return dict(id=number, type=kind, name='Синтетический чат',
                messages=messages if messages is not None else [message()], **extra)


class ArchiveHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'synthetic.db'
        changed = patch.object(storage, 'DB_PATH', self.path)
        changed.start()
        self.addCleanup(changed.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id', 101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.mapping = HumanChatMapping(101, 202, 'trusted-connection', True)
        self.allowed = True

    def load(self, value, mappings=None):
        return import_telegram_desktop(json.dumps(value, ensure_ascii=False).encode(), owner_id=101,
            mappings=(self.mapping,) if mappings is None else mappings,
            connect=self.connect, owner_guard=lambda: self.allowed)

    def context(self, query='', mapping=None, **options):
        return archived_context(mapping=mapping or self.mapping, query=query,
            connect=self.connect, owner_guard=lambda: self.allowed, **options)

    def test_upper_bound_applies_to_imports_live_messages_and_confirmed_replies_before_ranking(self):
        from archive_profiles import record_assistant_reply
        self.load(chat(messages=[message(i, text=f'imported-{i}') for i in (1, 4)]))
        for i in (2, 5):
            storage.save_message('trusted-connection', 202, i, 202, 'sender', None, f'live-{i}', None, None)
        for i in (3, 6):
            record_assistant_reply(101, 'trusted-connection', 202, i, f'ledger-{i}',
                '2026-10-06T12:00:00+03:00', origin='assistant_auto', connect=self.connect,
                owner_guard=lambda: self.allowed)
        later = ('imported-4', 'live-5', 'ledger-6')
        for query in ('', 'imported live ledger', 'несовпадение'):
            kept = self.context(query=query, before_message_id=4)
            self.assertTrue(all(item in kept for item in ('imported-1','live-2','ledger-3')))
            self.assertFalse(any(item in kept for item in later))
        self.assertTrue(all(item in self.context() for item in later))
        self.assertEqual(self.context(before_message_id=1), '')
        for invalid in (True, 0, 2**63):
            with self.assertRaises(ArchiveRejected):
                self.context(before_message_id=invalid)

    def test_all_text_entities_preserved_dedup_and_conflicts_never_overwrite(self):
        value = chat(messages=[message(text=['Первое ', {'type': 'bold', 'text': 'важное'}, '\nОкончание'])])
        self.assertEqual(self.load(value)['imported'], 1)
        self.assertEqual(self.load(value)['duplicates'], 1)
        value['messages'][0]['text'] = 'MALICIOUS REPLACEMENT'
        self.assertEqual(self.load(value)['conflicts'], 1)
        self.assertIn('Первое важное\nОкончание', self.context())
        self.assertNotIn('MALICIOUS', self.context())

    def test_unmapped_groups_bots_and_foreign_senders_are_skipped(self):
        export = {'chats': {'list': [chat(), chat(303), chat(404, kind='private_group'),
                                     chat(202, is_bot=True), chat(messages=[message(2, sender=999)])]}}
        result = self.load(export)
        self.assertEqual(result['imported'], 1)
        self.assertEqual(result['skipped_chats'], 3)
        self.assertEqual(result['skipped_messages'], 4)
        with self.assertRaises(ArchiveRejected):
            self.load(chat(), (HumanChatMapping(101, 202, 'trusted-connection'),))

    def test_identity_isolation_and_no_heuristic_names(self):
        self.load(chat())
        self.assertEqual(self.context(mapping=HumanChatMapping(101, 202, 'other-connection', True)), '')
        self.assertEqual(self.context(mapping=HumanChatMapping(101, 303, 'trusted-connection', True)), '')
        with self.assertRaises(ArchiveRejected):
            self.context(mapping=HumanChatMapping(999, 202, 'trusted-connection', True))

    def test_no_media_paths_are_opened_or_called_transcripts(self):
        value = chat(messages=[message(text='', media_type='voice_message',
            file='../../outside/private.ogg'), message(2, text='Подпись', media_type='video_message',
            thumbnail='https://example.invalid/tracking')])
        with patch('builtins.open', side_effect=AssertionError('No media files')):
            result = self.load(value)
            context = self.context()
        self.assertEqual(result['media_without_transcript'], 1)
        self.assertIn('video_note_caption', context)
        self.assertNotIn('расшифровка', context)

    def test_more_than_recent100_preserved_context_is_bounded(self):
        value = chat(messages=[message(number, text='Тема ' + str(number) + ' ' + 'текст' * 1000)
                               for number in range(1, 202)])
        result = self.load(value)
        self.assertEqual(result['imported'], 201)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM imported_chat_text').fetchone()[0], 201)
            self.assertEqual(len(db.execute('SELECT text FROM imported_chat_text WHERE message_id=1').fetchone()[0]), len(value['messages'][0]['text']))
        self.assertLessEqual(len(self.context()), 1800)

    def test_record_and_input_limits_atomic_no_partial_import(self):
        with patch('archive_history.MAX_IMPORT_RECORDS', 1):
            with self.assertRaises(ArchiveRejected):
                self.load(chat(messages=[message(1), message(2)]))
        with patch('archive_history.MAX_IMPORT_BYTES', 10):
            with self.assertRaises(ArchiveRejected):
                self.load(chat())
        self.assertEqual(self.context(), '')

    def test_owner_loss_refuses_and_live_rows_win(self):
        self.load(chat())
        storage.save_message('trusted-connection', 202, 1, 202, 'sender', None, 'LIVE CURRENT TEXT', None, None)
        self.assertIn('LIVE CURRENT TEXT', self.context())
        self.assertNotIn('Синтетический архивный', self.context())
        self.allowed = False
        with self.assertRaises(ArchiveRejected):
            self.context()
        with self.assertRaises(ArchiveRejected):
            self.load(chat())

    def test_malformed_json_no_untrusted_exception_body(self):
        with self.assertRaisesRegex(ArchiveRejected, '^archive_invalid_json$'):
            import_telegram_desktop(b'PRIVATE invalid', owner_id=101, mappings=(self.mapping,),
                connect=self.connect, owner_guard=lambda: True)

    def test_old_keyword_match_is_retrieved_beyond_recent_window(self):
        self.load(chat(messages=[message(1, text='Особый КАРДИОЛОГИЧЕСКИЙ конспект')]
            + [message(number, text='Современный посторонний текст') for number in range(2, 701)]))
        self.assertIn('КАРДИОЛОГИЧЕСКИЙ', self.context(query='кардиологический конспект'))

    def test_relevant_excerpt_can_come_after_first12000_characters(self):
        self.load(chat(messages=[message(text='Далёкий текст. ' * 1200 + 'Остеосинтез назначен на четверг')]))
        result = self.context(query='остеосинтез')
        self.assertIn('Остеосинтез назначен на четверг', result)
        self.assertLessEqual(len(result), 1800)

    def test_imported_version_cannot_resurrect_live_deleted_message(self):
        self.load(chat())
        storage.save_message('trusted-connection', 202, 1, 202, 'sender', None, 'Deleted text', None, None)
        storage.mark_deleted(202, 1)
        self.assertEqual(self.context(), '')

    def test_revoked_guard_rolls_back_entire_import(self):
        calls = [0]
        def guard():
            calls[0] += 1
            return calls[0] < 4
        with self.assertRaises(ArchiveRejected):
            import_telegram_desktop(json.dumps(chat()).encode(), owner_id=101,
                mappings=(self.mapping,), connect=self.connect, owner_guard=guard)
        self.assertEqual(self.context(), '')

    def test_confirmed_assistant_origin_overrides_owner_echo_and_stays_isolated(self):
        from archive_profiles import record_assistant_reply
        record_assistant_reply(101,'trusted-connection',202,8,'ASSISTANT_PAST_REPLY',
            '2026-10-06T12:00:00+03:00',origin='assistant_auto',connect=self.connect,
            owner_guard=lambda:self.allowed)
        self.load(chat(messages=[message(8,text='STALE_OWNER_LABEL',sender=101)]))
        result=self.context()
        self.assertIn('ASSISTANT_PAST_REPLY',result)
        self.assertIn('ИИ-помощник; не согласие владельца',result)
        self.assertNotIn('STALE_OWNER_LABEL',result)
        self.assertNotIn('; Владелец;',result)
        self.assertEqual(self.context(mapping=HumanChatMapping(101,303,'trusted-connection',True)),'')
        self.assertEqual(self.context(mapping=HumanChatMapping(101,202,'other-connection',True)),'')
        storage.save_message('trusted-connection',202,8,101,'owner',None,'EDITED_ASSISTANT_TEXT',None,None)
        self.assertIn('EDITED_ASSISTANT_TEXT',self.context())
        self.assertIn('ИИ-помощник',self.context())
        storage.mark_deleted(202,8)
        self.assertEqual(self.context(),'')
