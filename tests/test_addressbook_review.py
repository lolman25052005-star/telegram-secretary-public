import sqlite3
import tempfile
import unittest
from pathlib import Path

from addressbook_review import apply_review, ReviewError
from contact_directory import ContactDirectory


class BookReviewTests(unittest.TestCase):
    def setUp(self):
        self.directory=tempfile.TemporaryDirectory()
        path=Path(self.directory.name)/'book.sqlite'
        self.db=sqlite3.connect(path)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
        self.db.execute("INSERT INTO settings VALUES('owner_user_id','1')")
        self.db.commit()
        self.book=ContactDirectory(lambda:sqlite3.connect(path))
        self.book.initialize(1)
        self.bound=self.book.import_contacts(1,[{'source_key':'20','name':'old','telegram_user_id':20,'username':'oldtag'}],source='telegram_contacts')['contact_ids'][0]
        self.extra=self.book.import_export(1,[{'first_name':'private'}],source_id='a'*64)['contact_ids'][0]
        self.drop=self.book.import_contacts(1,[{'source_key':'30','name':'drop','telegram_user_id':30}],source='telegram_contacts')['contact_ids'][0]
        self.k={'contact_id':self.bound,'telegram_user_id':20,'username':'oldtag','private_name':'новое имя',
                'role':'Модератор','relationship':'Сосед','merge_from':[self.extra]}
        self.plan={'owner_id':1,'version':1,'keep':[self.k],'remove':[{'contact_id':self.drop,'telegram_user_id':30,'reason':'no_tag'}]}
        self.live=[{'telegram_user_id':20,'username':'oldtag'},{'telegram_user_id':30,'username':None}]

    def run_review(self,plan=None,write=True):
        self.db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
        try:
            counts=apply_review(self.db,plan or self.plan,write=write,current_contacts=self.live)
            self.db.commit()
            return counts
        except Exception:
            self.db.rollback()
            raise

    def test_sync_and_old_export_do_not_restore_reviewed_cards(self):
        self.assertEqual(self.run_review(write=False)['changes'],3)
        self.assertEqual(self.book.list_contacts(1)['total'],3)
        self.assertEqual(self.run_review()['changes'],3)
        self.assertEqual(self.run_review()['changes'],0)
        self.book.sync_telegram_contacts(1,[{'telegram_user_id':20,'username':'newtag','phone':None,'name':'from sync'},
            {'telegram_user_id':30,'username':None,'phone':None,'name':'from telegram'}])
        self.book.import_export(1,[{'first_name':'private'}],source_id='a'*64)
        self.book.initialize(1)
        page=self.book.list_contacts(1,query='Новое')
        self.assertEqual(page['total'],1)
        item=page['items'][0]
        self.assertEqual((item['private_label'],item['username'],item['private_role'],item['private_relationship']),
                         ('новое имя','newtag','Модератор','Сосед'))
        self.assertEqual(self.book.list_contacts(1)['total'],1)
        self.assertEqual(self.book.confirmed_name(self.db,1,20),'')
        self.assertTrue(self.book.list_contacts(1,contact_id=self.drop)['items'][0]['book_excluded'])

    def test_roles_do_not_modify_rights_or_names(self):
        category=self.book.list_contacts(1)['categories'][0]['category_id']
        self.book.category_members(1,category,add_ids=[self.extra],expected_revision=self.book.list_contacts(1)['revision'])
        self.book.set_name(1,self.bound,'Вадим',expected_revision=self.book.list_contacts(1)['revision'])
        self.run_review()
        self.assertEqual(self.book.confirmed_name(self.db,1,20),'Вадим')
        self.assertEqual(self.book.academic_membership(1,20,[category])[1],())
        self.assertEqual(self.book.list_contacts(1)['categories'][0]['count'],1)
        member=self.book.list_contacts(1,category_id=category)['items'][0]
        self.assertTrue(member['book_excluded'])
        self.book.category_members(1,category,remove_ids=[member['contact_id']],expected_revision=self.book.list_contacts(1)['revision'])
        self.assertEqual(self.book.list_contacts(1,category_id=category)['total'],0)

    def test_stale_or_conflicting_plan_is_atomic(self):
        self.plan['remove'][0]['telegram_user_id']=31
        with self.assertRaises(ReviewError):self.run_review()
        self.assertEqual(self.book.list_contacts(1)['total'],3)
        self.plan['remove'][0]['telegram_user_id']=30
        self.live[1]['username']='fresh_private_tag'
        with self.assertRaises(ReviewError):self.run_review()
        self.assertEqual(self.book.list_contacts(1)['total'],3)

    def test_add_known_identity_without_rights(self):
        self.k.update(contact_id=None,telegram_user_id=42,username='fresh',merge_from=[])
        self.assertEqual(self.run_review()['created'],1)
        self.assertEqual(self.run_review()['created'],0)
        row=self.book.list_contacts(1,query='новое имя')['items'][0]
        self.assertEqual(row['telegram_user_id'],42)
        self.assertFalse(row['telegram_selected'])
        self.assertEqual(row['category_ids'],[])

