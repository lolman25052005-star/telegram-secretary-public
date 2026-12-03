"""Owner-selected preauthorization cannot create a runtime disclosure lease."""
from contextlib import closing
import sqlite3
import unittest

import test_privacy_vault as fixture
from contact_directory import ContactDirectory
from dialog_memory import DialogKey
from privacy_vault import PrivacyError


class ContactPrivacyTests(unittest.TestCase):
    setUp=fixture.PrivacyVaultTests.setUp
    revision=fixture.PrivacyVaultTests.revision

    def directory(self):
        return ContactDirectory(lambda:sqlite3.connect(fixture.storage.DB_PATH))

    def choose(self,user_id=505):
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db,db:
            db.execute('BEGIN IMMEDIATE')
            return ContactDirectory.accept_telegram_selection(db,101,[{'user_id':user_id,'first_name':'Synthetic'}])

    def test_selected_person_preauthorized_without_memory_or_disclosure_until_real_dialogue(self):
        self.choose();key=DialogKey(101,'connection-A',505)
        fact,_=self.vault.put_fact(101,'connection-A',label='Private',text='SYNTHETIC_SECRET',level='selected',
            allowed_chat_ids=[505],expected_revision=self.revision())
        self.vault.set_recipient(key,expected_revision=self.revision(),stealth=True,allowed_fact_ids=[fact])
        with self.assertRaisesRegex(PrivacyError,'unknown_recipient'):self.vault.snapshot(key)
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM dialog_memory WHERE chat_id=505').fetchone())
            self.assertEqual(db.execute('SELECT history_after_sequence FROM privacy_recipients WHERE chat_id=505').fetchone()[0],0)
        self.store.ensure_dialog(key,'Actual trusted runtime-created dialogue')
        self.assertEqual([f.text for f in self.vault.snapshot(key).facts],['SYNTHETIC_SECRET'])

    def test_imported_id_or_category_cannot_preauthorize(self):
        directory=self.directory()
        result=directory.import_contacts(101,[{'source_key':'p505','name':'Synthetic','telegram_user_id':505}],source='chat_profile')
        page=directory.list_contacts(101)
        directory.category_members(101,page['categories'][0]['category_id'],add_ids=result['contact_ids'],expected_revision=page['revision'])
        with self.assertRaisesRegex(PrivacyError,'unknown_recipient'):
            self.vault.put_fact(101,'connection-A',label='Private',text='SYNTHETIC_SECRET',level='selected',
                allowed_chat_ids=[505],expected_revision=self.revision())
        with self.assertRaisesRegex(PrivacyError,'unknown_recipient'):
            self.vault.set_recipient(DialogKey(101,'connection-A',505),expected_revision=self.revision(),stealth=True)
        self.assertEqual(self.vault.overview(101,'connection-A')['facts'],[])

    def test_selected_person_cannot_borrow_unknown_connection(self):
        self.choose()
        with self.assertRaisesRegex(PrivacyError,'unknown_recipient'):
            self.vault.set_recipient(DialogKey(101,'connection-NOT-OWNED',505),
                expected_revision=self.revision(),stealth=True)

    def test_selected_person_grants_stay_scoped_and_explicit_after_real_dialogue(self):
        self.choose();first=DialogKey(101,'connection-A',505);second=DialogKey(101,'connection-B',505)
        self.vault.put_fact(101,'connection-A',label='Only A',text='SYNTHETIC_A',level='selected',
            allowed_chat_ids=[505],expected_revision=self.revision())
        for key in (first,second):
            self.vault.set_recipient(key,expected_revision=self.revision(),stealth=True)
            self.store.ensure_dialog(key)
        self.assertEqual(len(self.vault.snapshot(first).facts),1)
        self.assertEqual(self.vault.snapshot(second).facts,())

    def test_revocation_before_first_dialogue_blocks_previously_selected_fact(self):
        self.choose();key=DialogKey(101,'connection-A',505)
        self.vault.put_fact(101,'connection-A',label='Private',text='SYNTHETIC_SECRET',level='selected',
            allowed_chat_ids=[505],expected_revision=self.revision())
        self.vault.set_recipient(key,expected_revision=self.revision(),stealth=True,allowed_fact_ids=[])
        self.store.ensure_dialog(key)
        self.assertEqual(self.vault.snapshot(key).facts,())


if __name__=='__main__':unittest.main()
