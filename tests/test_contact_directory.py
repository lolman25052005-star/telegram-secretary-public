"""Synthetic metadata only: identity, privacy boundaries, paging and atomic edits."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from contact_directory import ContactDirectory, ContactDirectoryError


class ContactDirectoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'synthetic.db'
        self.connect=lambda:sqlite3.connect(self.path,timeout=.05)
        with closing(self.connect()) as db,db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
            db.execute('''CREATE TABLE dialog_memory(owner_id INTEGER,connection_id TEXT,chat_id INTEGER,
                label TEXT,username TEXT,last_sequence INTEGER DEFAULT 0,
                PRIMARY KEY(owner_id,connection_id,chat_id))''')
        self.store=ContactDirectory(self.connect)
        self.store.initialize(101)

    def import_(self,records=None):
        records=records or [{'source_key':'synthetic:0','name':'Иван Учебный','phone':'+79990000000'}]
        return self.store.import_contacts(101,records)

    def select(self,user_id=202,*,target=None,name='Иван',username='example_user'):
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            return self.store.accept_telegram_selection(db,101,[{'user_id':user_id,'first_name':name,
                'last_name':'Пример','username':username}],target_contact_id=target)

    def live(self,chat_id=202,connection='connection-A',name='Личная метка'):
        with closing(self.connect()) as db,db:
            db.execute('INSERT INTO dialog_memory(owner_id,connection_id,chat_id,label,username) VALUES(101,?,?,?,?)',
                (connection,chat_id,name,'live_tag'))
            self.store.observe_dialog(db,101,connection,chat_id,name,'live_tag')

    def test_import_idempotent_private_metadata_without_dialogue_or_grants(self):
        one=self.import_();two=self.import_()
        self.assertTrue(one['changed']);self.assertFalse(two['changed'])
        self.assertEqual(one['contact_ids'],two['contact_ids'])
        page=self.store.list_contacts(101)
        self.assertEqual(page['total'],1);self.assertEqual(page['items'][0]['link_state'],'unlinked')
        self.assertNotIn('phone',page['items'][0]);self.assertEqual(len(page['categories']),3)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dialog_memory').fetchone()[0],0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_grants'").fetchone())

    def test_equal_labels_phones_and_tags_do_not_merge_unknown_identities(self):
        result=self.import_([{'source_key':f'row:{n}','name':'Одинаковое имя','phone':'+79990000000',
            'username':'same_label'} for n in range(3)])
        self.assertEqual(len(set(result['contact_ids'])),3)
        self.assertEqual(self.store.list_contacts(101,query='@SAME_LABEL')['total'],3)

    def test_search_pages_include_private_aliases_without_phone_search(self):
        self.import_([{'source_key':f'row:{n}','name':f'Контакт {n:03}','phone':'+79990000000'} for n in range(75)])
        first=self.store.list_contacts(101);second=self.store.list_contacts(101,offset=30)
        self.assertEqual((first['total'],first['next_offset']),(75,30))
        self.assertFalse(set(r['contact_id'] for r in first['items'])&set(r['contact_id'] for r in second['items']))
        self.assertEqual(self.store.list_contacts(101,query='КОНТАКТ 074')['total'],1)
        self.assertEqual(self.store.list_contacts(101,query='+79990000000')['total'],0)

    def test_live_and_selected_exact_ids_share_card_but_not_imported_names(self):
        self.live();page=self.store.list_contacts(101);identifier=page['items'][0]['contact_id']
        selected=self.select()
        self.assertEqual(selected,{'contact_ids':(identifier,),'merged':False})
        self.assertEqual(self.store.get(101,identifier)['link_state'],'bound')
        self.assertEqual(self.store.get(101,identifier)['name'],'Иван Пример')
        self.assertEqual(self.store.get(101,identifier)['username'],'example_user')
        self.assertEqual(self.store.list_contacts(101,query='@EXAMPLE_USER')['total'],1)
        self.assertEqual(self.store.list_contacts(101,query='@live_tag')['total'],0)
        self.assertEqual(self.store.list_contacts(101,query='Личная метка')['total'],1)

    def test_profile_id_cannot_preauthorize_until_explicit_selection(self):
        self.live(303)
        result=self.store.import_contacts(101,[{'source_key':'profile202','name':'Не проверен','telegram_user_id':202}],source='chat_profile')
        identifier=result['contact_ids'][0]
        self.assertEqual(self.store.get(101,identifier)['link_state'],'identified')
        with closing(self.connect()) as db:
            self.assertFalse(self.store.selected_in_connection(db,101,'connection-A',202))
        self.select()
        with closing(self.connect()) as db:
            self.assertTrue(self.store.selected_in_connection(db,101,'connection-A',202))
            self.assertFalse(self.store.selected_in_connection(db,101,'connection-B',202))
            self.assertFalse(self.store.selected_in_connection(db,999,'connection-A',202))
            self.assertIsNone(db.execute('SELECT 1 FROM dialog_memory WHERE chat_id=202').fetchone())

    def test_explicit_link_keeps_card_and_import_repetition_does_not_unlink(self):
        identifier=self.import_()['contact_ids'][0]
        selected=self.select(target=identifier)
        self.assertEqual(selected['contact_ids'],(identifier,))
        self.import_()
        self.assertEqual(self.store.get(101,identifier)['link_state'],'selected')
        self.assertEqual(self.store.list_contacts(101,query='Иван Учебный')['total'],1)

    def test_explicit_merge_preserves_canonical_id_and_unions_categories(self):
        imported=self.import_()['contact_ids'][0];self.live()
        page=self.store.list_contacts(101);canonical=next(x['contact_id'] for x in page['items'] if x['link_state']=='bound')
        category=page['categories'][0]['category_id']
        self.store.category_members(101,category,add_ids=[imported],expected_revision=page['revision'])
        selected=self.select(target=imported)
        self.assertEqual(selected,{'contact_ids':(canonical,),'merged':True})
        self.assertEqual(self.store.list_contacts(101)['total'],1)
        self.assertIn(category,self.store.get(101,canonical)['category_ids'])
        self.assertEqual(self.store.list_contacts(101,query='Иван Учебный')['items'][0]['contact_id'],canonical)
        self.import_();self.assertEqual(self.store.list_contacts(101)['total'],1)
        with self.assertRaisesRegex(ContactDirectoryError,'contact_unknown'):self.store.get(101,imported)

    def test_relink_to_other_id_and_duplicate_selection_are_rejected_atomically(self):
        identifier=self.select()['contact_ids'][0]
        with self.assertRaisesRegex(ContactDirectoryError,'identity_conflict'):self.select(303,target=identifier)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT telegram_user_id FROM contact_directory').fetchall(),[(202,)])
        with self.assertRaises(ContactDirectoryError),closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            self.store.accept_telegram_selection(db,101,[{'user_id':303,'first_name':'А'},
                {'user_id':303,'first_name':'Б'}])
        self.assertEqual(self.store.list_contacts(101)['total'],1)

    def test_category_delta_preserves_unseen_members_and_never_grants(self):
        ids=self.import_([{'source_key':str(n),'name':str(n)} for n in range(3)])['contact_ids']
        page=self.store.list_contacts(101);category=page['categories'][0]['category_id']
        rev=self.store.category_members(101,category,add_ids=ids[:2],expected_revision=page['revision'])
        rev=self.store.category_members(101,category,add_ids=ids[2:],remove_ids=ids[:1],expected_revision=rev)
        self.assertEqual({x['contact_id'] for x in self.store.list_contacts(101,category_id=category)['items']},set(ids[1:]))
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_grants'").fetchone())
        with self.assertRaisesRegex(ContactDirectoryError,'stale'):
            self.store.category_delete(101,category,expected_revision=rev-1)

    def test_bad_bulk_member_rolls_back_entire_membership_change(self):
        identifier=self.import_()['contact_ids'][0];page=self.store.list_contacts(101)
        category=page['categories'][0]['category_id']
        with self.assertRaisesRegex(ContactDirectoryError,'unknown'):
            self.store.category_members(101,category,add_ids=[identifier,'0'*32],expected_revision=page['revision'])
        self.assertEqual(self.store.list_contacts(101,category_id=category)['total'],0)

    def test_uncategorized_filters_before_count_and_paging_without_losing_other_memberships(self):
        ids=self.import_([{'source_key':str(n),'name':f'Контакт {n:03}'} for n in range(75)])['contact_ids']
        page=self.store.list_contacts(101)
        first,second=page['categories'][:2]
        rev=self.store.category_members(101,first['category_id'],add_ids=ids[:35],expected_revision=page['revision'])
        self.store.category_members(101,second['category_id'],add_ids=ids[30:40],expected_revision=rev)
        first_page=self.store.list_contacts(101,uncategorized=True)
        second_page=self.store.list_contacts(101,uncategorized=True,offset=30)
        self.assertEqual((first_page['total'],len(first_page['items']),first_page['next_offset']),(35,30,30))
        self.assertEqual((second_page['total'],len(second_page['items']),second_page['next_offset']),(35,5,None))
        self.assertEqual({item['contact_id'] for item in first_page['items']+second_page['items']},set(ids[40:]))
        self.assertTrue(all(not item['category_ids'] for item in first_page['items']+second_page['items']))
        self.assertEqual(self.store.list_contacts(101,uncategorized=True,query='Контакт 074')['total'],1)
        self.assertEqual(self.store.list_contacts(101,uncategorized=True,query='Контакт 000')['total'],0)
        self.assertEqual(set(self.store.get(101,ids[30])['category_ids']),{first['category_id'],second['category_id']})
        with self.assertRaises(ContactDirectoryError):
            self.store.list_contacts(101,uncategorized=True,category_id=first['category_id'])
        with self.assertRaises(ContactDirectoryError):
            self.store.list_contacts(101,uncategorized=True,contact_id=ids[0])
        with self.assertRaises(ContactDirectoryError):
            self.store.list_contacts(101,uncategorized=1)

    def test_category_create_rename_delete_and_no_default_resurrection(self):
        page=self.store.list_contacts(101)
        result=self.store.category_save(101,name='Проект',expected_revision=page['revision'])
        result=self.store.category_save(101,name='Проект 2',category_id=result['category_id'],expected_revision=result['revision'])
        rev=self.store.category_delete(101,result['category_id'],expected_revision=result['revision'])
        page=self.store.list_contacts(101);self.assertEqual(page['revision'],rev)
        for category in page['categories']:
            rev=self.store.category_delete(101,category['category_id'],expected_revision=rev)
        self.assertEqual(self.store.list_contacts(101)['categories'],[])

    def test_explicit_names_survive_restart_categories_and_stable_identity_merge(self):
        canonical=self.select()['contact_ids'][0]
        page=self.store.list_contacts(101)
        rev=self.store.set_name(101,canonical,'Иван',expected_revision=page['revision'])
        imported=self.import_([{'source_key':'alias','name':'Private label'}])['contact_ids'][0]
        rev=self.store.list_contacts(101)['revision']
        rev=self.store.set_name(101,imported,'Другое имя',expected_revision=rev)
        category=next(c['category_id'] for c in self.store.list_contacts(101)['categories'] if c['name']=='Мои студенты')
        self.store.category_members(101,category,add_ids=[imported],expected_revision=rev)
        with self.assertRaisesRegex(ContactDirectoryError,'contact_merge_conflict'):
            self.select(target=imported)
        self.assertEqual(self.store.get(101,imported)['confirmed_name'],'Другое имя')
        self.assertEqual(self.store.get(101,canonical)['confirmed_name'],'Иван')
        rev=self.store.list_contacts(101)['revision']
        self.store.set_name(101,imported,'',expected_revision=rev)
        self.select(target=imported)
        reloaded=ContactDirectory(self.connect);reloaded.initialize(101)
        person=reloaded.get(101,canonical)
        self.assertEqual(person['confirmed_name'],'Иван')
        self.assertIn(category,person['category_ids'])
        self.assertEqual(reloaded.list_contacts(101,query='Иван')['items'][0]['contact_id'],canonical)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT contact_id,name FROM contact_confirmed_names').fetchall(),[(canonical,'Иван')])
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_grants'").fetchone())

    def test_owner_change_blocks_read_write_and_selection(self):
        identifier=self.import_()['contact_ids'][0]
        with closing(self.connect()) as db,db:db.execute("UPDATE settings SET value='999'")
        for action in (lambda:self.store.get(101,identifier),lambda:self.store.list_contacts(101),lambda:self.import_(),lambda:self.select()):
            with self.assertRaisesRegex(ContactDirectoryError,'owner_denied'):action()

    def test_export_delete_clears_phone_and_unlinked_card_but_preserves_selected(self):
        result=self.store.import_export(101,[{'first_name':'А','last_name':'Один','phone_number':'+79990000000'},
            {'first_name':'Б','last_name':'Два','phone_number':'+79990000001'}],source_id='a'*64)
        selected=result['contact_ids'][0];self.select(target=selected)
        revision=self.store.list_contacts(101)['revision']
        deleted=self.store.delete_import(101,source_id='a'*64,expected_revision=revision)
        self.assertEqual(deleted['removed'],1)
        detail=self.store.get(101,selected);self.assertEqual(detail['link_state'],'selected')
        self.assertIsNone(detail['phone'])
        self.assertEqual(self.store.list_contacts(101,query='Один')['total'],0)

    def test_contact_and_bulk_limits_are_atomic(self):
        with patch('contact_directory.MAX_CONTACTS',2):
            self.import_([{'source_key':str(n),'name':str(n)} for n in range(2)])
            with self.assertRaisesRegex(ContactDirectoryError,'contact_limit'):
                self.import_([{'source_key':'third','name':'Третий'}])
        self.assertEqual(self.store.list_contacts(101)['total'],2)
        page=self.store.list_contacts(101)
        with self.assertRaises(ContactDirectoryError):
            self.store.category_members(101,page['categories'][0]['category_id'],add_ids=['0'*32]*101,
                expected_revision=page['revision'])

    def test_lock_failure_is_content_free_and_creates_no_partial_rows(self):
        self.store.list_contacts(101)
        with closing(self.connect()) as lock:
            lock.execute('BEGIN IMMEDIATE')
            with self.assertRaisesRegex(ContactDirectoryError,'^contact_busy$'):self.import_()
        self.assertEqual(self.store.list_contacts(101)['total'],0)

    def test_selection_requires_transaction_positive_humans_and_no_owner(self):
        with closing(self.connect()) as db:
            with self.assertRaisesRegex(ContactDirectoryError,'transaction_required'):
                self.store.accept_telegram_selection(db,101,[{'user_id':202,'first_name':'А'}])
        for identifier in (101,-202,0,True):
            with self.assertRaises(ContactDirectoryError):self.select(identifier)
        self.assertEqual(self.store.list_contacts(101)['total'],0)

    def test_external_display_controls_emoji_and_unusual_names_do_not_hide_book(self):
        result=self.store.import_export(101,[{'first_name':'Иван\n\u200d\u200b🙂','last_name':'Тест\x00'},
            {'first_name':'\u200d\ud800\x00','last_name':''}],source_id='b'*64)
        self.live(name='Имя\nсо строкой\u200b\u200d🙂')
        self.select(505,name='Выбранный\n\u200b🙂')
        page=self.store.list_contacts(101)
        self.assertEqual(page['total'],4)
        self.assertEqual(self.store.get(101,result['contact_ids'][0])['name'],'Иван 🙂 Тест')
        self.assertEqual(self.store.get(101,result['contact_ids'][1])['name'],'Без имени')
        self.assertEqual(len(self.store.privacy_candidates(101)),2)
        self.assertTrue(all('\n' not in item['name'] and '\u200b' not in item['name'] for item in page['items']))


if __name__=='__main__':unittest.main()
