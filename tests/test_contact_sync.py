"""Synthetic contacts only; exact IDs/full phones, no name inference/network."""
from contextlib import closing
import importlib.util
import sqlite3
import unittest
from unittest.mock import patch

import storage
from contact_directory import ContactDirectoryError
from owner_chat_exports import ExportError,OwnerExportStore
from owner_contact_sync import save_contact_snapshot,read_contact_snapshot,apply_contact_snapshot
from owner_export_collector import OwnerExportRunner
import test_contact_directory as fixture


def contact(uid=202,phone='79990000000',name='Current Telegram label',username='current_tag'):
    return dict(telegram_user_id=uid,name=name,username=username,phone=phone)


class ContactSyncTests(unittest.TestCase):
    setUp=fixture.ContactDirectoryTests.setUp
    import_=fixture.ContactDirectoryTests.import_
    live=fixture.ContactDirectoryTests.live
    select=fixture.ContactDirectoryTests.select

    def test_fresh_exact_phone_links_existing_import_without_grant_or_new_dialogue(self):
        unlinked=self.import_()['contact_ids'][0]
        counts=self.store.sync_telegram_contacts(101,[contact()])
        self.assertEqual(counts['linked'],1)
        card=self.store.get(101,unlinked)
        self.assertEqual(card['telegram_user_id'],202)
        self.assertFalse(card['telegram_selected'])
        self.assertEqual(card['link_state'],'identified')
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dialog_memory').fetchone()[0],0)
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='privacy_grants'").fetchone())

    def test_existing_stable_card_merges_unlinked_and_preserves_categories_name_sources(self):
        unlinked=self.import_()['contact_ids'][0]; self.live()
        canonical=next(c['contact_id'] for c in self.store.list_contacts(101)['items'] if c['telegram_user_id']==202)
        page=self.store.list_contacts(101); cat=page['categories'][0]['category_id']
        rev=self.store.category_members(101,cat,add_ids=[unlinked],expected_revision=page['revision'])
        self.store.set_name(101,unlinked,'Approved name',expected_revision=rev)
        counts=self.store.sync_telegram_contacts(101,[contact()])
        self.assertEqual(counts['merged'],1)
        card=self.store.get(101,canonical)
        self.assertIn(cat,card['category_ids']);self.assertEqual(card['confirmed_name'],'Approved name')
        self.assertFalse(card['telegram_selected'])
        self.assertEqual(self.store.list_contacts(101)['total'],1)
        self.assertEqual(self.store.list_contacts(101,query='Иван Учебный')['items'][0]['contact_id'],canonical)
        self.import_();self.assertEqual(self.store.list_contacts(101)['total'],1)

    def test_exact_id_refreshes_metadata_with_new_contact_automatically_and_is_idempotent(self):
        first=self.store.sync_telegram_contacts(101,[contact()])
        first_id=self.store.list_contacts(101)['items'][0]['contact_id']
        again=self.store.sync_telegram_contacts(101,[contact()])
        self.assertEqual(again['updated'],0);self.assertEqual(again['revision'],first['revision'])
        counts=self.store.sync_telegram_contacts(101,[contact(name='Updated',username=None),contact(303,'79990000001')])
        self.assertEqual(counts['updated'],2)
        self.assertEqual(self.store.get(101,first_id)['private_label'],'Updated')
        self.assertIsNone(self.store.get(101,first_id)['username'])
        self.assertEqual(self.store.list_contacts(101)['total'],2)

    def test_equal_names_usernames_local_suffixes_and_ambiguous_phones_never_merge(self):
        ids=self.import_([dict(source_key=str(n),name='Current Telegram label',phone=phone,username='current_tag')
            for n,phone in enumerate(('+79990000000','+79990000000','9990000001'))])['contact_ids']
        counts=self.store.sync_telegram_contacts(101,[contact(),contact(303,'79990000001')])
        self.assertEqual(counts['ambiguous'],1)
        self.assertEqual(counts['linked']+counts['merged'],0)
        self.assertTrue(all(self.store.get(101,i)['telegram_user_id'] is None for i in ids))

    def test_two_current_accounts_with_same_phone_or_different_bound_id_never_rebind(self):
        unlinked=self.import_()['contact_ids'][0]
        counts=self.store.sync_telegram_contacts(101,[contact(),contact(303)])
        self.assertEqual(counts['linked'],0)
        self.assertIsNone(self.store.get(101,unlinked)['telegram_user_id'])
        counts=self.store.sync_telegram_contacts(101,[contact(404)])
        self.assertEqual(counts['linked']+counts['merged'],0)
        self.assertEqual({c['telegram_user_id'] for c in self.store.list_contacts(101)['items']},{None,202,303,404})

    def test_conflicting_confirmed_names_preserve_both_report_and_do_not_abort_other_updates(self):
        unlinked=self.import_()['contact_ids'][0];canonical=self.select()['contact_ids'][0]
        rev=self.store.list_contacts(101)['revision']
        rev=self.store.set_name(101,unlinked,'First explicit name',expected_revision=rev)
        self.store.set_name(101,canonical,'Other explicit name',expected_revision=rev)
        counts=self.store.sync_telegram_contacts(101,[contact(),contact(303,'79990000001')])
        self.assertEqual(counts['conflicts'],1)
        self.assertEqual(self.store.list_contacts(101)['total'],3)
        self.assertEqual(self.store.get(101,unlinked)['confirmed_name'],'First explicit name')
        self.assertEqual(self.store.get(101,canonical)['confirmed_name'],'Other explicit name')
        self.assertEqual(self.store.get(101,unlinked)['merge_conflict'],'confirmed_name')
        rev=self.store.list_contacts(101)['revision']
        self.store.set_name(101,unlinked,'',expected_revision=rev)
        counts=self.store.sync_telegram_contacts(101,[contact(),contact(303,'79990000001')])
        self.assertEqual(counts['merged'],1)
        self.assertEqual(self.store.get(101,canonical)['merge_conflict'],'')

    def test_partial_invalid_snapshot_rolls_back_and_owner_change_denies(self):
        with self.assertRaises(ContactDirectoryError):
            self.store.sync_telegram_contacts(101,[contact(),contact(uid=True)])
        self.assertEqual(self.store.list_contacts(101)['total'],0)
        with closing(self.connect()) as db,db:db.execute("UPDATE settings SET value='999'")
        with self.assertRaisesRegex(ContactDirectoryError,'owner_denied'):
            self.store.sync_telegram_contacts(101,[contact()])

    def test_snapshot_replacement_during_apply_rolls_back_identity_link(self):
        unlinked=self.import_()['contact_ids'][0]
        values=iter((True,False))
        with self.assertRaisesRegex(ContactDirectoryError,'contact_sync_stale'):
            self.store.sync_telegram_contacts(101,[contact()],source_guard=lambda:next(values))
        self.assertIsNone(self.store.get(101,unlinked)['telegram_user_id'])

    def test_private_snapshot_is_fresh_owner_bound_and_applied_once(self):
        bridge=OwnerExportStore(self.path.parent/'bridge.sqlite',owner_id=101,
            owner_guard=lambda:True,private_guard=lambda _:True)
        save_contact_snapshot(bridge,[contact()],now=1000)
        with patch.object(storage,'DB_PATH',self.path):
            result=apply_contact_snapshot(101,lambda:True,store=bridge,directory=self.store,now=1050)
            self.assertEqual(result['updated'],1)
            self.assertIsNone(apply_contact_snapshot(101,lambda:True,store=bridge,directory=self.store,now=1050))
            with self.assertRaisesRegex(ExportError,'stale'):
                apply_contact_snapshot(101,lambda:True,store=bridge,directory=self.store,now=2000)
            with self.assertRaisesRegex(ExportError,'owner_denied'):
                apply_contact_snapshot(999,lambda:True,store=bridge,directory=self.store,now=1050)


class ContactCollectorTests(unittest.IsolatedAsyncioTestCase):
    async def test_account_change_during_contact_fetch_does_not_publish_or_continue_exports(self):
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock
        with tempfile.TemporaryDirectory() as folder:
            transport=type('Transport',(),{})()
            transport.owner_id=AsyncMock(side_effect=[101,999])
            transport.contact_metadata=AsyncMock(return_value=[contact()])
            transport.discover=AsyncMock(return_value=[])
            bridge=OwnerExportStore(Path(folder)/'bridge.sqlite',owner_id=101,
                owner_guard=lambda:True,private_guard=lambda _:True,clock=lambda:1000)
            runner=OwnerExportRunner(bridge,transport,clock=lambda:1000)
            with self.assertRaisesRegex(ExportError,'owner_denied'):
                await runner.sync_once()
            self.assertIsNone(read_contact_snapshot(bridge,now=1000))
            transport.discover.assert_not_awaited()

    @unittest.skipIf(importlib.util.find_spec('telethon') is None,'Optional collector dependency is not installed')
    async def test_transport_uses_read_only_contacts_rpc_and_filters_bots_deleted_and_foreign_users(self):
        from telethon import types,functions
        from owner_export_collector import OwnerExportTransport
        requests=[]
        class Client:
            async def __call__(self,request):
                requests.append(request)
                return types.contacts.Contacts(contacts=[types.Contact(user_id=i,mutual=False) for i in (202,303,404)],
                    saved_count=3,users=[types.User(id=202,first_name='Synthetic',phone='79990000000'),
                        types.User(id=303,first_name='Bot',bot=True),types.User(id=404,deleted=True),
                        types.User(id=505,first_name='Not a saved contact')])
        result=await OwnerExportTransport(Client()).contact_metadata()
        self.assertEqual(len(requests),1)
        self.assertIsInstance(requests[0],functions.contacts.GetContactsRequest)
        self.assertEqual(requests[0].hash,0)
        self.assertEqual([row['telegram_user_id'] for row in result],[202])

    async def test_same_read_only_transport_syncs_only_on_interval_without_message_fetch(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            now=[1000];calls=[]
            class Transport:
                async def owner_id(self):return 101
                async def discover(self):return []
                async def contact_metadata(self):
                    calls.append('contacts');return [contact()]
            bridge=OwnerExportStore(Path(folder)/'bridge.sqlite',owner_id=101,
                owner_guard=lambda:True,private_guard=lambda _:True,clock=lambda:now[0])
            runner=OwnerExportRunner(bridge,Transport(),clock=lambda:now[0])
            await runner.sync_once();await runner.sync_once()
            self.assertEqual(calls,['contacts'])
            self.assertEqual(read_contact_snapshot(bridge,now=1000)[0]['contacts'],[contact()])
            now[0]+=301
            await runner.sync_once()
            self.assertEqual(calls,['contacts','contacts'])
