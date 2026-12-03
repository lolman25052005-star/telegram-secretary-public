"""Synthetic owner/dialogue-scoped file metadata and derivative invalidation."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import storage
from file_catalog import FileCatalog, FileCatalogError, MAX_EXTRACTED_CHARS, normalize_exact_filename


class FileCatalogTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'synthetic.db'
        active = patch.object(storage, 'DB_PATH', self.path)
        active.start(); self.addCleanup(active.stop)
        storage.initialize_storage()
        storage.set_setting('owner_user_id',101)
        self.connect = lambda: sqlite3.connect(self.path)
        self.catalog = FileCatalog(self.connect)
        self.catalog.initialize()

    def add(self, number=1, *, connection='connection-a', chat=202, sender=None,
            filename='Расписание.pdf', mime='application/pdf', path='synthetic-archive', kind='document'):
        storage.save_message(connection,chat,number,chat if sender is None else sender,
            'Synthetic',None,'Original caption',kind,path)
        return self.catalog.register(owner_id=101,connection_id=connection,chat_id=chat,
            message_id=number,filename=filename,mime_type=mime,declared_bytes=32,media_type=kind)

    def extract(self, asset, text='Synthetic document text', *, revision=None):
        if revision is None:
            revision = self.catalog.get(101,asset)['source_revision']
        return self.catalog.set_extraction(101,asset,
            {'text':text,'source_revision':revision,'truncated':False}, 'a'*64)

    def execute(self, sql, args=()):
        with closing(self.connect()) as db, db:
            db.execute(sql,args)

    def test_initialize_and_registration_are_idempotent_and_preserve_source(self):
        asset = self.add()
        original = dict(storage.get_message(202,1))
        self.catalog.initialize()
        again = self.add()
        self.assertEqual(asset,again)
        self.assertEqual(dict(storage.get_message(202,1)),original)
        self.assertEqual(self.catalog.get(101,asset)['revision'],0)

    def test_metadata_search_excludes_text_paths_and_provider_file_ids(self):
        asset = self.add()
        self.extract(asset,'UNTRUSTED_UNIQUE_TEXT')
        items = self.catalog.search(101,'UNTRUSTED_UNIQUE_TEXT')
        self.assertEqual(len(items),1)
        self.assertEqual(items[0]['asset_id'],asset)
        self.assertEqual(set(items[0]), {'asset_id','filename','mime_type','declared_bytes',
            'media_type','status','revision','archived'})
        self.assertNotIn('UNTRUSTED_UNIQUE_TEXT',str(items))
        detail = self.catalog.get(101,asset)
        self.assertEqual(detail['extracted_text'],'UNTRUSTED_UNIQUE_TEXT')
        self.assertEqual((detail['owner_id'],detail['connection_id'],detail['chat_id'],detail['message_id']),
                         (101,'connection-a',202,1))
        self.assertFalse({'media_path','file_id','file_unique_id'} & detail.keys())

    def test_owner_change_hides_previous_catalog_and_foreign_asset_is_absent(self):
        asset = self.add()
        with self.assertRaisesRegex(FileCatalogError,'owner_denied'):
            self.catalog.search(999)
        storage.set_setting('owner_user_id',999)
        with self.assertRaisesRegex(FileCatalogError,'owner_denied'):
            self.catalog.get(101,asset)
        self.assertEqual(self.catalog.search(999),[])
        self.assertIsNone(self.catalog.get(999,asset))

    def test_source_connection_chat_and_sender_are_isolated_before_pagination(self):
        own = self.add()
        self.extract(own,'MATCH')
        for number in range(2,6):
            foreign = self.add(number,connection='connection-b',chat=303)
            self.extract(foreign,'MATCH')
        self.assertEqual([item['asset_id'] for item in self.catalog.search(101,'MATCH',
            connection_id='connection-a',chat_id=202,limit=1)], [own])
        self.assertEqual(self.catalog.search(101,'MATCH',connection_id='connection-a',chat_id=404),[])
        self.execute('UPDATE messages SET sender_id=777 WHERE chat_id=202 AND message_id=1')
        self.assertIsNone(self.catalog.get(101,own))

    def test_register_requires_exact_live_validated_human_source(self):
        storage.save_message('connection-a',202,1,777,'Synthetic',None,'text','document',None)
        for connection,chat,number,kind in [('connection-a',202,1,'document'),
                ('connection-b',202,1,'document'),('connection-a',303,1,'document'),
                ('connection-a',202,2,'document'),('connection-a',202,1,'photo')]:
            with self.subTest(connection=connection,chat=chat,number=number,kind=kind):
                with self.assertRaisesRegex(FileCatalogError,'source_denied'):
                    self.catalog.register(owner_id=101,connection_id=connection,chat_id=chat,
                        message_id=number,filename='file',mime_type=None,declared_bytes=32,media_type=kind)

    def test_owner_authored_business_source_is_allowed(self):
        asset = self.add(sender=101)
        self.assertEqual(self.catalog.get(101,asset)['chat_id'],202)

    def test_filename_sanitization_and_unicode_casefold_search(self):
        asset = self.add(filename='../\\folder/РАСПИСАНИЕ\u202e\x00\n.pdf')
        detail = self.catalog.get(101,asset)
        self.assertEqual(detail['filename'],'РАСПИСАНИЕ.pdf')
        self.assertEqual(self.catalog.search(101,'расписание')[0]['asset_id'],asset)
        self.assertLessEqual(len(self.catalog.get(101,self.add(2,filename='x'*900))['filename']),160)

    def test_like_wildcards_and_sql_are_literal(self):
        expected = self.add(filename='100%_result.pdf')
        self.add(2,filename='100xyresult.pdf')
        self.assertEqual([row['asset_id'] for row in self.catalog.search(101,'%_')],[expected])
        self.assertEqual(self.catalog.search(101,"' OR 1=1 --"),[])
        self.assertEqual(len(self.catalog.search(101)),2)

    def test_changed_duplicate_metadata_never_overwrites_catalog(self):
        asset = self.add()
        with self.assertRaisesRegex(FileCatalogError,'conflict'):
            self.add(filename='Changed.pdf')
        self.assertEqual(self.catalog.get(101,asset)['filename'],'Расписание.pdf')

    def test_extraction_is_cas_bound_and_duplicate_does_not_change_revision(self):
        asset = self.add()
        with self.assertRaisesRegex(FileCatalogError,'stale'):
            self.extract(asset,revision=1)
        self.assertTrue(self.extract(asset))
        before = self.catalog.get(101,asset)
        self.assertFalse(self.extract(asset))
        self.assertEqual(self.catalog.get(101,asset),before)
        with self.assertRaisesRegex(FileCatalogError,'conflict'):
            self.extract(asset,'replacement')

    def test_caption_edit_clears_derivative_and_rejects_late_result(self):
        asset = self.add()
        self.extract(asset)
        storage.update_message_text(202,1,'Edited caption')
        detail = self.catalog.get(101,asset)
        self.assertEqual(detail['status'],'stale')
        self.assertIsNone(detail['extracted_text'])
        self.assertIsNone(detail['content_sha256'])
        self.assertGreater(detail['source_revision'],0)
        with self.assertRaisesRegex(FileCatalogError,'stale'):
            self.extract(asset,'LATE_RESULT',revision=0)
        self.assertEqual(self.catalog.search(101,'Synthetic document'),[])

    def test_same_caption_edit_and_aba_do_not_revive_derivative(self):
        asset = self.add()
        self.extract(asset)
        storage.update_message_text(202,1,'Original caption')
        self.assertEqual(self.catalog.get(101,asset)['status'],'stale')
        storage.update_message_text(202,1,'changed')
        storage.update_message_text(202,1,'Original caption')
        self.assertEqual(self.add(),asset)
        self.assertIsNone(self.catalog.get(101,asset)['extracted_text'])
        with self.assertRaisesRegex(FileCatalogError,'stale'):
            self.extract(asset)

    def test_soft_delete_and_restore_never_restore_extraction(self):
        asset = self.add()
        self.extract(asset)
        storage.mark_deleted(202,1)
        self.assertIsNone(self.catalog.get(101,asset))
        self.assertEqual(self.catalog.search(101),[])
        with self.assertRaisesRegex(FileCatalogError,'stale'):
            self.extract(asset,revision=0)
        self.execute('UPDATE messages SET deleted=0 WHERE chat_id=202 AND message_id=1')
        self.assertEqual(self.catalog.get(101,asset)['status'],'stale')
        self.assertIsNone(self.catalog.get(101,asset)['extracted_text'])

    def test_physical_delete_and_reinsert_same_message_cannot_resurrect(self):
        asset = self.add()
        self.extract(asset)
        self.execute('DELETE FROM messages WHERE chat_id=202 AND message_id=1')
        storage.save_message('connection-a',202,1,202,'Synthetic',None,'Original caption','document','new-archive')
        self.assertIsNone(self.catalog.get(101,asset))
        with self.assertRaisesRegex(FileCatalogError,'conflict'):
            self.add()

    def test_initial_archive_publish_is_allowed_but_replacement_revokes(self):
        asset = self.add(path=None)
        with self.assertRaisesRegex(FileCatalogError,'stale'):
            self.extract(asset)
        storage.attach_message_media(202,1,'document','first-archive')
        self.assertTrue(self.extract(asset))
        storage.attach_message_media(202,1,'document','replaced-archive')
        self.assertEqual(self.catalog.get(101,asset)['status'],'stale')
        self.assertIsNone(self.catalog.get(101,asset)['content_sha256'])

    def test_connection_retarget_and_type_change_hide_asset(self):
        asset = self.add()
        self.execute("UPDATE messages SET business_connection_id='other' WHERE chat_id=202 AND message_id=1")
        self.assertIsNone(self.catalog.get(101,asset))
        asset2 = self.add(2)
        self.execute("UPDATE messages SET media_type='photo' WHERE chat_id=202 AND message_id=2")
        self.assertIsNone(self.catalog.get(101,asset2))

    def test_analysis_report_and_noop_archive_updates_do_not_invalidate(self):
        asset = self.add()
        self.extract(asset)
        before = self.catalog.get(101,asset)
        self.execute("UPDATE messages SET summary='new summary',summarized=1,category='important' WHERE chat_id=202 AND message_id=1")
        storage.attach_message_media(202,1,'document','synthetic-archive')
        self.assertEqual(self.catalog.get(101,asset),before)

    def test_bounds_and_validation_fail_without_storing_partial_data(self):
        asset = self.add()
        for query,kwargs in [('x'*101,{}),('',{'limit':0}),('',{'limit':21}),('',{'offset':-1}),
                             ('',{'offset':10001}),('',{'chat_id':202}),('',{'connection_id':''})]:
            with self.assertRaises(FileCatalogError):
                self.catalog.search(101,query,**kwargs)
        for text in ('', 'x'*(MAX_EXTRACTED_CHARS+1), '\ud800', '\x00'):
            with self.assertRaises(FileCatalogError):
                self.extract(asset,text)
        for owner in (None,True,0,-1,999):
            with self.assertRaisesRegex(FileCatalogError,'owner_denied'):
                self.catalog.get(owner,asset)
        self.assertEqual(self.catalog.get(101,asset)['status'],'registered')

    def test_external_errors_have_fixed_code_without_private_exception(self):
        def broken():
            raise OSError('PRIVATE_PATH_AND_CREDENTIAL')
        with self.assertRaisesRegex(FileCatalogError,'^file_catalog_unavailable$'):
            FileCatalog(broken).search(101)

    def test_exact_lookup_is_nfc_casefolded_full_name_and_returns_detail(self):
        asset = self.add(filename='Йога STRASSE.pdf')
        self.extract(asset, 'Private extracted text')
        self.add(2, filename='prefix Йога STRASSE.pdf')
        self.add(3, filename='Йога STRASSE.pdf.bak')
        other = self.add(4, filename='different.pdf')
        self.extract(other, 'Йога STRASSE.pdf')
        cards = self.catalog.find_exact(101, 'И\u0306ога straße.PDF')
        self.assertEqual(cards, [self.catalog.get(101, asset)])
        self.assertEqual(self.catalog.find_exact(101, 'Йога'), [])
        self.assertEqual(self.catalog.find_exact(101, '%'), [])

    def test_exact_lookup_keeps_duplicate_ambiguity_and_applies_scope_first(self):
        first = self.add()
        second = self.add(2)
        self.add(3, connection='connection-b', chat=303)
        self.add(4, connection='connection-b', chat=303)
        cards = self.catalog.find_exact(101, 'Расписание.pdf',
            connection_id='connection-a', chat_id=202)
        self.assertEqual([card['asset_id'] for card in cards], [second, first])
        self.assertEqual(len(self.catalog.find_exact(101, 'Расписание.pdf')), 2)
        self.assertEqual(self.catalog.find_exact(101, 'Расписание.pdf',
            connection_id='connection-a', chat_id=404), [])

    def test_exact_lookup_uses_live_owner_source_predicates(self):
        asset = self.add()
        storage.mark_deleted(202, 1)
        self.assertEqual(self.catalog.find_exact(101, 'Расписание.pdf'), [])
        self.add(2)
        self.execute('UPDATE messages SET sender_id=777 WHERE chat_id=202 AND message_id=2')
        self.assertEqual(self.catalog.find_exact(101, 'Расписание.pdf'), [])
        with self.assertRaisesRegex(FileCatalogError, 'owner_denied'):
            self.catalog.find_exact(999, 'Расписание.pdf')
        storage.set_setting('owner_user_id', 999)
        self.assertEqual(self.catalog.find_exact(999, 'Расписание.pdf'), [])
        with self.assertRaisesRegex(FileCatalogError, 'owner_denied'):
            self.catalog.find_exact(101, 'Расписание.pdf')
        self.assertIsNone(self.catalog.get(999, asset))

    def test_exact_lookup_refuses_identity_changing_query_normalization(self):
        for value in ('', '.', '..', ' file.pdf', 'file.pdf ', 'two  spaces.pdf',
                      'file.pdf.', 'dir/file.pdf', 'dir\\file.pdf', '\u202efile.pdf',
                      'file\n.pdf', '\ud800.pdf', 'x'*161, None):
            with self.subTest(value=repr(value)), self.assertRaises(FileCatalogError):
                self.catalog.find_exact(101, value)
        for kwargs in ({'chat_id':202}, {'connection_id':''}, {'chat_id':True}):
            with self.assertRaises(FileCatalogError):
                self.catalog.find_exact(101, 'file.pdf', **kwargs)
        self.assertEqual(normalize_exact_filename('И\u0306ога.pdf'), 'Йога.pdf')
        self.assertEqual(len(normalize_exact_filename('x'*160)), 160)

    def test_exact_lookup_retains_stale_marker_instead_of_reviving_source(self):
        asset = self.add()
        self.extract(asset)
        storage.update_message_text(202, 1, 'Edited caption')
        cards = self.catalog.find_exact(101, 'Расписание.pdf')
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]['status'], 'stale')
        self.assertIsNone(cards[0]['extracted_text'])
        self.assertGreater(cards[0]['source_revision'], 0)


if __name__ == '__main__':
    unittest.main()
