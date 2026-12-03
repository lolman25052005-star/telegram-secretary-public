"""Synthetic owner names and read-only metadata projections."""
from contextlib import closing
import sqlite3
import unittest
import test_miniapp_service as fixture
from contact_directory import ContactDirectory,ContactDirectoryError
from privacy_vault import PrivacyVault

class ContactNameTests(unittest.IsolatedAsyncioTestCase):
 setUp=fixture.MiniAppServiceTests.setUp
 request_id=fixture.MiniAppServiceTests.request_id
 action=fixture.MiniAppServiceTests.action
 def dump(self):
  with closing(self.connect()) as db:return tuple(db.iterdump())
 async def test_n3_first_contacts_and_privacy_get_never_mutate_database(self):
  before=self.dump()
  await self.service.screen(self.identity,'contacts')
  await self.service.screen(self.identity,'privacy')
  self.assertEqual(before,self.dump())
 async def test_h7_invisible_metadata_is_sanitized_before_all_projections(self):
  self.service.dialogs.ensure_dialog(self.key,'Иван\u202e\u200b\x00','test_user')
  snap=self.service.dialogs.snapshot(self.key)
  self.assertEqual(snap.label,'Иван')
  page,_=await self.service.screen(self.identity,'contacts')
  self.assertEqual(page['items'][0]['name'],'Иван')
 async def test_owner_name_is_explicit_scoped_searchable_clearable_and_fences_old_reply(self):
  page,rev=await self.service.screen(self.identity,'contacts');person=page['items'][0]
  before=self.service.dialogs.snapshot(self.key)
  self.assertEqual(getattr(before,'confirmed_name',''),'')
  grants=PrivacyVault().snapshot(self.key)
  await self.action('contact.name_save',{'id':person['id'],'name':'  Ива́н  '},rev)
  after=self.service.dialogs.snapshot(self.key)
  self.assertEqual(after.confirmed_name,'Ива́н')
  self.assertGreater(after.control_revision,before.control_revision)
  self.assertFalse(self.service.dialogs.is_current(before))
  self.assertEqual(PrivacyVault().snapshot(self.key),grants)
  page,rev=await self.service.screen(self.identity,'contacts',{'query':'ива́н'})
  self.assertEqual(page['items'][0]['id'],person['id'])
  self.service.dialogs.ensure_dialog(self.key,'New private alias','another_tag')
  self.assertEqual(self.service.dialogs.snapshot(self.key).confirmed_name,'Ива́н')
  page,rev=await self.service.screen(self.identity,'contacts')
  await self.action('contact.name_save',{'id':person['id'],'name':''},rev)
  self.assertEqual(self.service.dialogs.snapshot(self.key).confirmed_name,'')

 async def test_metadata_update_does_not_stale_category_form_or_bump_data_controls(self):
  page,revision=await self.service.screen(self.identity,'contacts');before=self.service.dialogs.snapshot(self.key)
  self.service.dialogs.ensure_dialog(self.key,'New label','new_tag')
  page2,revision2=await self.service.screen(self.identity,'contacts')
  self.assertEqual(revision2,revision);self.assertEqual(page2['items'][0]['username'],'new_tag')
  after=self.service.dialogs.snapshot(self.key)
  self.assertEqual((after.revision,after.control_revision),(before.revision,before.control_revision))
  await self.action('contact.category_save',{'name':'Synthetic category'},revision)
 async def test_invalid_names_and_wrong_scope_never_mutate_or_grant(self):
  page,revision=await self.service.screen(self.identity,'contacts');person=page['items'][0]
  directory=ContactDirectory(self.connect);identifier=directory.list_contacts(101)['items'][0]['contact_id']
  before=self.dump()
  for value in ['a'*81,'Иван\u202e','\x00',True,None]:
   with self.assertRaises(ContactDirectoryError):directory.set_name(101,identifier,value,expected_revision=revision)
  with self.assertRaises(ContactDirectoryError):directory.set_name(999,identifier,'Иван',expected_revision=revision)
  with self.assertRaises(ContactDirectoryError):directory.set_name(101,'0'*32,'Иван',expected_revision=revision)
  self.assertEqual(before,self.dump())
 async def test_name_search_finds_dialog_and_contact_without_source_label_becoming_name(self):
  page,revision=await self.service.screen(self.identity,'contacts');person=page['items'][0]
  await self.action('contact.name_save',{'id':person['id'],'name':'Анастасия'},revision)
  found,_=await self.service.screen(self.identity,'dialogs',{'search':'анастас'})
  self.assertEqual(len(found['items']),1);self.assertEqual(found['items'][0]['name'],'Анастасия')
  before=self.service.dialogs.snapshot(self.key)
  self.service.dialogs.ensure_dialog(self.key,'Private label changed','new_tag')
  self.assertEqual(self.service.dialogs.snapshot(self.key).confirmed_name,'Анастасия')
  found,_=await self.service.screen(self.identity,'dialogs',{'search':'@NEW_TAG'})
  self.assertEqual(len(found['items']),1)
 async def test_name_change_cancels_only_same_person_drafts_and_all_connection_snapshots(self):
  from dialog_memory import DialogKey
  from personalization import PersonalizationStore
  other=DialogKey(101,self.key.connection_id,303);same=DialogKey(101,'another_connection',self.key.chat_id)
  self.service.dialogs.ensure_dialog(other,'Other');self.service.dialogs.ensure_dialog(same,'Same person')
  policies=PersonalizationStore(self.connect)
  for key in (self.key,other,same):policies.configure(key,expected_revision=0,enabled=True)
  before=policies.snapshot(self.key);other_before=policies.snapshot(other);same_before=policies.snapshot(same)
  old_snapshots=[self.service.dialogs.snapshot(key) for key in (self.key,same,other)]
  page,revision=await self.service.screen(self.identity,'contacts')
  person=next(item for item in page['items'] if len(item['privacy_recipients'])==2)
  await self.action('contact.name_save',{'id':person['id'],'name':'Иван'},revision)
  self.assertGreater(policies.snapshot(self.key).context_epoch,before.context_epoch)
  self.assertGreater(policies.snapshot(same).context_epoch,same_before.context_epoch)
  self.assertEqual(policies.snapshot(other),other_before)
  self.assertFalse(self.service.dialogs.is_current(old_snapshots[0]));self.assertFalse(self.service.dialogs.is_current(old_snapshots[1]));self.assertTrue(self.service.dialogs.is_current(old_snapshots[2]))

 async def test_empty_privacy_snapshot_does_not_initialize_a_schema(self):
  before=self.dump();self.assertEqual(PrivacyVault().snapshot(self.key).facts,());self.assertEqual(before,self.dump())
 async def test_optional_contact_metadata_limit_does_not_block_new_verified_dialog(self):
  from unittest.mock import patch
  from dialog_memory import DialogKey
  with patch('contact_directory.MAX_CONTACTS',1):
   self.assertTrue(self.service.dialogs.ensure_dialog(DialogKey(101,self.key.connection_id,999),'Second person'))

 async def test_all_personal_and_contact_gets_preserve_persistent_state(self):
  token=self.service.opaque(self.identity,'dialog',self.key);before=self.dump()
  for screen in ('contacts','privacy','personalization','drafts','timing'):
   await self.service.screen(self.identity,screen,{})
  for screen in ('personalization','timing'):
   await self.service.screen(self.identity,screen,{'id':token})
  self.assertEqual(before,self.dump())
