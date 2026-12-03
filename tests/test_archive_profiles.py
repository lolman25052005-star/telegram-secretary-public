"""Synthetic history only; never access exports, network, credentials or media."""
from collections import Counter
from contextlib import closing
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import archive_profiles as profiles


def message(number=1, text='Синтетический текст', sender=202, **extra):
    return dict(id=number, type='message', date='2026-09-01T12:00:00',
                from_id='user' + str(sender), text=text, **extra)


def chat(number=202, messages=None, kind='personal_chat', **extra):
    # Identity metadata precedes messages, matching Telegram Desktop's export.
    return dict(id=number, type=kind, name='Неверное имя контакта', **extra,
                messages=messages if messages is not None else [message()])


def export(chats=None, owner=101):
    return {'personal_information': {'user_id': owner, 'first_name': 'Не источник имени'},
            'chats': {'list': chats if chats is not None else [chat()]}}


class ArchivePreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / 'synthetic.json'
        self.target = self.directory / 'private.sqlite'

    def write(self, value):
        self.source.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
        return self.source

    def records(self, value, **options):
        return list(profiles.iter_records(self.write(value), owner_id=101,
                                         confirmed_human_chat_ids={202}, **options))

    def prepare(self, value, **options):
        self.write(value)
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        result = profiles.prepare_private_stage(self.source, self.target, owner_id=101,
                confirmed_human_chat_ids={202}, destination_guard=lambda _: True, **options)
        self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        return result

    def test_streaming_full_text_entities_and_bounded_batches(self):
        # Keep the source below the isolated container's 32 MiB scratch limit.
        # First/last records retain 33,000 characters without truncation;
        # middle records make the byte limit win over the twenty-row limit.
        data = export([chat(messages=[message(i, text=['Начало ', {'text': 'я' * (33000 if i in (1, 603) else 9000)}, ' конец'])
                                      for i in range(1, 604)])])
        self.write(data)
        self.assertLess(self.source.stat().st_size, 16 * 1024 * 1024)
        iterator = profiles.iter_records(self.source, owner_id=101, confirmed_human_chat_ids={202})
        chunks = list(profiles.batches(iterator, max_rows=20, max_bytes=256 * 1024))
        self.assertEqual(sum(map(len, chunks)), 603)
        self.assertGreater(len(chunks), 30)
        for batch in chunks:
            self.assertLessEqual(len(batch), 20)
            self.assertLessEqual(sum(len(json.dumps(x.__dict__, ensure_ascii=False).encode()) for x in batch), 256 * 1024)
        self.assertEqual(chunks[0][0].text, 'Начало ' + 'я' * 33000 + ' конец')
        self.assertEqual(chunks[-1][-1].message_id, 603)

    def test_stream_reader_boundaries_and_no_trailing_payload(self):
        class TinySource(io.StringIO):
            def read(self, count=-1): return super().read(min(7, count))
        payload = '{"a": [123456789, "\\u0410", {"b": true}], "c": null}'
        reader = profiles._Reader(TinySource(payload))
        values = {}
        for key in reader.keys(): values[key] = reader.value()
        self.assertEqual(values, {'a': [123456789, 'А', {'b': True}], 'c': None})
        self.assertEqual(reader.peek(), '')
        self.write(export())
        with self.source.open('a', encoding='utf-8') as handle: handle.write(' {}')
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'export_root_invalid'):
            list(profiles.iter_records(self.source, owner_id=101, confirmed_human_chat_ids={202}))

    def test_numeric_tokens_at_every_small_read_boundary(self):
        payload = '{"a": 1.234e-27, "b": 92345, "c": -4.76e+8, "d": [true,null,false]}'
        for width in range(1, 18):
            class TinySource(io.StringIO):
                def read(self, count=-1): return super().read(min(width, count))
            reader = profiles._Reader(TinySource(payload))
            actual = {}
            for key in reader.keys(): actual[key] = reader.value()
            self.assertEqual(actual, json.loads(payload))
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'export_root_invalid'):
            self.records({'personal_information': {'user_id': 101}, 'chats': {}})

    def test_owner_human_and_sender_identity_no_display_name_inference(self):
        counts = Counter()
        records = self.records(export([chat(), chat(303), chat(202, kind='private_group'),
            chat(202, is_bot=True), chat(messages=[message(2, sender=999), message(3, sender=101)])]), stats=counts)
        self.assertEqual([(r.message_id, r.role) for r in records], [(1, 'interlocutor'), (3, 'owner_unknown')])
        self.assertEqual(counts['skipped_chats'], 3)
        self.assertEqual(counts['skipped_messages'], 1)
        self.assertNotIn('Неверное имя', repr(records))
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'export_owner_mismatch'):
            self.records(export(owner=909))
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'owner_header_required_before_chats'):
            self.records({'chats': export()['chats'], 'personal_information': {'user_id': 101}})

    def test_explicit_unverified_offline_stage_never_grants_live_memory(self):
        self.write(export([chat(303, [message(sender=303)]), chat(404, [message(sender=404)], is_bot=True),
                           chat(505, [message(sender=505)], kind='private_group')]))
        result = profiles.prepare_private_stage(self.source, self.target, owner_id=101, confirmed_human_chat_ids=(),
            destination_guard=lambda _: True, include_unverified_personal=True)
        self.assertEqual(result['counts']['staged_messages'], 1)
        with closing(sqlite3.connect(self.target)) as db:
            record = json.loads(db.execute('SELECT payload FROM archive_records').fetchone()[0])
            profile = json.loads(db.execute('SELECT payload FROM profiles').fetchone()[0])
            flag = db.execute("SELECT value FROM stage_meta WHERE key='automatic_memory_eligible'").fetchone()[0]
        self.assertEqual(record['human_status'], 'unverified_personal')
        self.assertEqual(profile['human_verification'], 'unverified_personal')
        self.assertFalse(profile['automatic_memory_eligible'])
        self.assertEqual(flag, 'false')

    def test_fail_closed_late_bot_metadata_and_duplicate_json_keys(self):
        late = chat(); late['is_bot'] = True
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'late_chat_identity_field'):
            self.prepare(export([late]))
        self.assertFalse(self.target.exists())
        raw = json.dumps(export()).replace('"id": 1,', '"id": 1, "id": 2,')
        self.source.write_text(raw, encoding='utf-8')
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'duplicate_json_key'):
            list(profiles.iter_records(self.source, owner_id=101, confirmed_human_chat_ids={202}))

    def test_limits_are_fail_closed(self):
        with patch.object(profiles, 'MAX_EXPORT_BYTES', 5):
            with self.assertRaisesRegex(profiles.ProfileArchiveError, 'export_size_limit'):
                self.records(export())
        with patch.object(profiles, 'MAX_RECORDS', 1):
            with self.assertRaisesRegex(profiles.ProfileArchiveError, 'record_count_limit'):
                self.prepare(export([chat(messages=[message(1), message(2)])]))
        self.assertFalse(self.target.exists())
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'text_limit'):
            self.records(export([chat(messages=[message(text='x' * (profiles.MAX_TEXT_CHARS + 1))])]))
        self.write(export([chat(messages=[message(text='x' * 100000)])]))
        with patch.object(profiles, 'MAX_VALUE_CHARS', 70000):
            with self.assertRaisesRegex(profiles.ProfileArchiveError, 'export_record_too_large'):
                list(profiles.iter_records(self.source, owner_id=101, confirmed_human_chat_ids={202}))

    def test_media_references_never_opened_and_captions_not_transcripts(self):
        self.write(export([chat(messages=[message(text='', media_type='voice_message', file='../../secret.ogg'),
            message(2, text='Подпись', media_type='video_message', thumbnail='https://example.invalid/private')])]))
        original_open = Path.open
        opened = []
        def guarded_open(path, *args, **kwargs):
            opened.append(path)
            if path != self.source: raise AssertionError('Media must not be opened')
            return original_open(path, *args, **kwargs)
        with patch.object(Path, 'open', guarded_open):
            rows = list(profiles.iter_records(self.source, owner_id=101, confirmed_human_chat_ids={202}))
        self.assertEqual(opened, [self.source])
        self.assertEqual([r.source for r in rows], ['voice', 'video_note'])
        self.assertTrue(all(r.transcript_state == 'missing' for r in rows))
        self.assertEqual(rows[1].text, 'Подпись')
        self.assertEqual(profiles.evidence(rows[1]), [])
        self.assertNotIn('secret.ogg', repr(rows))

    def test_reply_forward_and_quote_provenance_preserved_not_fact_or_style(self):
        data = export([chat(messages=[message(text='Меня зовут Алексей.', reply_to_message_id=8,
            reply_to_peer_id='user202', forwarded_from='Другой автор', forwarded_from_id='user404'),
            message(2, text='Я живу в городе.', quote={'text': 'чужой текст'}),
            message(3, text='Я работаю в школе.', text_entities=[{'type': 'blockquote', 'text': 'Я работаю в школе.'}])])])
        rows = self.records(data)
        self.assertEqual(rows[0].reply_to, 8)
        self.assertEqual(rows[0].reply_to_peer, 'user202')
        self.assertEqual(rows[0].forwarded['source_id'], 'user404')
        self.assertTrue(rows[0].forwarded['author_claim_unverified'])
        self.assertEqual(rows[1].quote, 'чужой текст')
        self.assertTrue(rows[2].has_quoted_entities)
        self.assertTrue(all(profiles.evidence(row) == [] for row in rows))
        deleted = self.records(export([chat(messages=[message(forwarded_from=None)])]))[0]
        self.assertTrue(deleted.forwarded['present'])
        self.assertEqual(deleted.forwarded['label'], '')
        self.assertEqual(profiles.evidence(deleted), [])

    def test_provenance_owner_unknown_manual_and_ai_are_separate(self):
        records = self.records(export([chat(messages=[message(i, 'Иван, добрый день', 101) for i in range(1, 5)]
            + [message(5, 'Меня зовут Иван', 101, via_bot='some_bot')])]), provenance={
                (202, 2): profiles.TrustedProvenance('owner_manual', 'runtime_owner_manual_event'),
                (202, 3): profiles.TrustedProvenance('assistant', 'runtime_assistant_auto'),
                (202, 4): profiles.TrustedProvenance('assistant', 'runtime_assistant_owner_approved')})
        self.assertEqual([r.role for r in records], ['owner_unknown', 'owner_manual', 'assistant', 'assistant', 'assistant'])
        self.assertEqual([r.message_id for r in records if profiles.evidence(r)], [2])
        self.assertEqual(records[-1].provenance, 'export_via_bot_unknown_provider')
        self.assertTrue(all(not e['consent_evidence'] for e in profiles.evidence(records[1])))
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'trusted_provenance_invalid'):
            self.records(export(), provenance={(202, 1): profiles.TrustedProvenance('owner_manual', 'owner_confirmed_manual')})

    def test_stage_names_only_from_messages_folders_only_explicit_desired_empty(self):
        messages = [message(1, 'Меня зовут Алексей.'), message(2, 'Я учусь в университете.'),
                    message(3, 'Договорились встретиться завтра.'), message(4, '', media_type='voice_message')]
        messages += [message(i, 'Лёша, добрый день.', 101, date_unixtime=str(1790000000 + (i-5) * 86400)) for i in range(5, 8)]
        messages += [message(8, 'Чужой, не учитывать.', 101)]
        result = self.prepare(export([chat(messages=messages)]), provenance={
            (202, i): profiles.TrustedProvenance('owner_manual', 'owner_confirmed_manual') for i in range(5, 8)},
            folder_membership={202: ['Студенты', 'Неизвестная папка']})
        self.assertEqual((result['profiles'], result['model_calls'], result['media_opened']), (1, 0, 0))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute("SELECT value FROM stage_meta WHERE key='complete'").fetchone()[0], 'true')
            observed = json.loads(db.execute('SELECT payload FROM profiles').fetchone()[0])
            evidence = [json.loads(r[0]) for r in db.execute('SELECT payload FROM profile_evidence')]
        self.assertEqual(observed['desired'], {})
        self.assertIsNone(observed['observed']['address_name'])
        self.assertEqual(observed['observed']['semantic_analysis'], 'not_run')
        self.assertEqual(observed['observed']['psychological_traits'], [])
        self.assertEqual({c['value'] for c in observed['observed']['address_candidates']}, {'Алексей', 'Лёша'})
        self.assertTrue(all(c['requires_owner_review'] and c['sources'] for c in observed['observed']['address_candidates']))
        self.assertTrue(all('confidence' not in c and c['evidence_status'] == 'candidate' for c in observed['observed']['address_candidates']))
        self.assertEqual(observed['categories'], ['Студенты других групп'])
        self.assertEqual({e['kind'] for e in evidence}, {'address_name_self_introduction', 'observed_statement',
                        'agreement_candidate', 'owner_address_occurrence', 'owner_style_example'})
        self.assertEqual(observed['observed']['lexical_statistics']['voice_missing_transcript'], 1)

    def test_unknown_names_and_folder_exclusions_never_guessed(self):
        self.prepare(export())
        with closing(sqlite3.connect(self.target)) as db:
            observed = json.loads(db.execute('SELECT payload FROM profiles').fetchone()[0])
        self.assertEqual(observed['categories'], [])
        self.assertEqual(observed['category_source'], 'unknown')
        self.assertEqual(observed['observed']['address_candidates'], [])
        self.assertEqual(profiles.categories(202, {202: ['Личные чаты']}, {202}), [])
        self.assertEqual(profiles.categories(202, {303: ['Мои студенты']}), [])

    def test_stage_dedup_conflict_atomic_no_overwrite(self):
        self.prepare(export([chat(messages=[message(), message()])]))
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM archive_records').fetchone()[0], 1)
        before = self.target.read_bytes()
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'stage_destination_invalid'):
            self.prepare(export())
        self.assertEqual(self.target.read_bytes(), before)
        self.target = self.directory / 'conflict.sqlite'
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conflicting_export_duplicate'):
            self.prepare(export([chat(messages=[message(), message(text='Другое')])]))
        self.assertFalse(self.target.exists())

    def test_private_guard_and_git_destination_refused(self):
        self.write(export())
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'private_destination_required'):
            profiles.prepare_private_stage(self.source, self.target, owner_id=101, confirmed_human_chat_ids={202},
                                           destination_guard=lambda _: False)
        self.assertFalse(self.target.exists())
        (self.directory / '.git').mkdir()
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'stage_must_be_outside_git'):
            profiles.prepare_private_stage(self.source, self.target, owner_id=101, confirmed_human_chat_ids={202},
                                           destination_guard=lambda _: True)

    def test_destination_recheck_prevents_publishing_on_guard_revocation(self):
        self.write(export())
        approvals = iter([True, False])
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'private_destination_changed'):
            profiles.prepare_private_stage(self.source, self.target, owner_id=101, confirmed_human_chat_ids={202},
                                           destination_guard=lambda _: next(approvals))
        self.assertFalse(self.target.exists())

    def test_profile_chunks_preserve_all_text_with_exact_offsets_and_bounds(self):
        text = ('Большой текст\\\"\n\t' * 6000) + 'КОНЕЦ'
        self.prepare(export([chat(messages=[message(1, text, 101), message(2, 'Контекст человека'),
            message(3, 'Синтетический ответ ИИ', 101)])]), provenance={
                (202, 3): profiles.TrustedProvenance('assistant', 'runtime_assistant_auto')})
        digest = hashlib.sha256(self.target.read_bytes()).digest()
        chunks = list(profiles.profile_chunks(self.target, owner_id=101, chat_id=202,
            read_guard=lambda: True, max_chars=4000, max_records=2))
        self.assertGreater(len(chunks), 30)
        for item in chunks:
            self.assertLessEqual(len(json.dumps(item, ensure_ascii=False)), 4000)
            self.assertLessEqual(len(item['records']), 2)
        records = [r for item in chunks for r in item['records']]
        parts = [r for r in records if r['message_id'] == 1]
        self.assertEqual(''.join(r['text'] for r in parts), text)
        for earlier, later in zip(parts, parts[1:]): self.assertEqual(earlier['text_end'], later['text_start'])
        self.assertEqual((parts[0]['text_start'], parts[-1]['text_end']), (0, len(text)))
        self.assertTrue(all(not r['owner_style_eligible'] and not r['consent_evidence'] for r in records))
        self.assertEqual(records[-1]['role'], 'assistant')
        self.assertEqual(hashlib.sha256(self.target.read_bytes()).digest(), digest)
        self.assertEqual(list(profiles.profile_chunks(self.target, owner_id=101, chat_id=303,
                         read_guard=lambda: True)), [])
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'stage_read_denied'):
            list(profiles.profile_chunks(self.target, owner_id=909, chat_id=202, read_guard=lambda: True))

    def test_profile_read_revoke_and_target_schema_never_create_consent(self):
        self.prepare(export([chat(messages=[message(i) for i in range(1, 7)])]))
        allowed = True
        chunks = profiles.profile_chunks(self.target, owner_id=101, chat_id=202,
                                         read_guard=lambda: allowed, max_records=1)
        self.assertEqual(next(chunks)['records'][0]['message_id'], 1)
        allowed = False
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'stage_read_denied'): next(chunks)
        target = profiles.profile_analysis_target()
        self.assertEqual(target['desired'], {})
        self.assertIn('provenance', target['source_required'])
        self.assertNotIn('personality', target['observed'])

    def test_compact_presentation_preserves_text_provenance_and_annotations(self):
        long_text='Текст\\\"\n'*10000
        self.prepare(export([chat(messages=[message(1,long_text,101),
            message(2,'ИИ',101,via_bot='unknown'), message(3,'Пересланное',forwarded_from=None,reply_to_message_id=1),
            message(4,'',media_type='voice_message')])]))
        chunks=list(profiles.compact_profile_chunks(self.target,owner_id=101,chat_id=202,
            read_guard=lambda:True,max_chars=6000,max_records=3))
        records=[r for chunk in chunks for r in chunk['records']]
        self.assertEqual(''.join(r[3] for r in records if r[0]==1),long_text)
        self.assertTrue(all(len(json.dumps(chunk,ensure_ascii=False))<=6000 for chunk in chunks))
        self.assertTrue(all(len(chunk['records'])<=3 for chunk in chunks))
        self.assertEqual([r[2] for r in records if r[0]==2],['V'])
        self.assertEqual(chunks[0]['author_legend']['V'],['assistant','export_via_bot_unknown_provider'])
        self.assertTrue(all(not chunk['consent_evidence'] and not chunk['automatic_memory_eligible'] for chunk in chunks))
        self.assertTrue(next(r for r in records if r[0]==3)[4]['forwarded'])
        self.assertEqual(next(r for r in records if r[0]==3)[4]['reply_to'],1)
        self.assertEqual(next(r for r in records if r[0]==4)[4]['transcript_state'],'missing')

    def test_category_exclusion_does_not_exclude_authorized_history(self):
        self.prepare(export(), folder_membership={202: ['Личные чаты']}, category_excluded_chat_ids={202})
        with closing(sqlite3.connect(self.target)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM archive_records').fetchone()[0], 1)
            observed = json.loads(db.execute('SELECT payload FROM profiles').fetchone()[0])
        self.assertEqual(observed['categories'], [])
        self.assertEqual(observed['category_source'], 'explicit_owner_category_exclusion')


class AssistantLedgerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'synthetic.sqlite'
        self.connect = lambda: sqlite3.connect(self.path)
        with closing(self.connect()) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.allowed = True

    def add(self, number=1, text='Ответ ИИ', owner=101, conn='connection', chat_id=202, **options):
        return profiles.record_assistant_reply(owner, conn, chat_id, number, text, '2026-10-06T12:00:00+00:00',
            origin='assistant_auto', connect=self.connect, owner_guard=lambda: self.allowed, **options)

    def history(self, owner=101, conn='connection', chat_id=202, **options):
        return profiles.assistant_history(owner, conn, chat_id, connect=self.connect,
                                           owner_guard=lambda: self.allowed, **options)

    def test_durable_over100_full_text_scope_and_pagination(self):
        for number in range(1, 132): self.add(number, 'Полный ответ ' + str(number) + 'я' * 33000)
        self.add(1, 'Другая связь', conn='second-connection')
        self.add(1, 'Другой человек', chat_id=303)
        rows = self.history(limit=100)
        self.assertEqual([r['message_id'] for r in rows], list(range(32, 132)))
        earlier = self.history(limit=100, before_message_id=32)
        self.assertEqual([r['message_id'] for r in earlier], list(range(1, 32)))
        self.assertEqual(earlier[0]['text'], 'Полный ответ 1' + 'я' * 33000)
        self.assertTrue(all(r['role'] == 'assistant' and not r['owner_style_eligible'] and not r['consent_evidence'] for r in rows))
        self.assertEqual(self.history(conn='absent'), [])
        self.assertEqual(self.history(chat_id=404), [])
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM conversation_ledger').fetchone()[0], 133)

    def test_acknowledged_send_idempotency_conflict_reply_provenance(self):
        self.assertTrue(self.add(reply_to=77, quote='Ссылка на реплику'))
        self.assertFalse(self.add(reply_to=77, quote='Ссылка на реплику'))
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conversation_reply_conflict'):
            self.add(text='Другое')
        row = self.history()[0]
        self.assertEqual((row['reply_to'], row['quote']), (77, 'Ссылка на реплику'))
        self.assertEqual(row['text'], 'Ответ ИИ')

    def test_owner_loss_guard_and_transaction_rollback(self):
        self.add()
        self.allowed = False
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conversation_owner_denied'): self.history()
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conversation_owner_denied'): self.add(2)
        self.allowed = True
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conversation_owner_denied'): self.history(owner=909)
        guards = iter([True, False])
        with self.assertRaisesRegex(profiles.ProfileArchiveError, 'conversation_owner_denied'):
            profiles.record_assistant_reply(101, 'connection', 202, 3, 'Не сохранять', '2026-10-06T12:00:00+00:00',
                origin='assistant_owner_approved', connect=self.connect, owner_guard=lambda: next(guards))
        self.assertEqual([r['message_id'] for r in self.history()], [1])

    def test_empty_history_does_not_create_ledger_and_invalid_bounds_refused(self):
        self.assertEqual(self.history(), [])
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='conversation_ledger'").fetchone())
        with self.assertRaises(profiles.ProfileArchiveError): self.history(limit=201)
        with self.assertRaises(profiles.ProfileArchiveError): self.add(text='')
        with self.assertRaises(profiles.ProfileArchiveError): self.add(number=True)


if __name__ == '__main__':
    unittest.main()
