"""Authenticated mini-app contacts and explicit privacy-selection workflows."""
from contextlib import closing
from dataclasses import replace
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_miniapp_service as fixture
from contact_directory import ContactDirectory
from dialog_memory import DialogKey
from miniapp_auth import MiniAppError
from privacy_vault import PrivacyVault, PrivacyError


class ContactWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    setUp=fixture.MiniAppServiceTests.setUp
    request_id=fixture.MiniAppServiceTests.request_id
    action=fixture.MiniAppServiceTests.action
    change_owner=fixture.MiniAppServiceTests.change_owner

    def directory(self):return ContactDirectory(self.connect)

    def choose(self,user_id=505,name='Новый человек',target=None):
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            return ContactDirectory.accept_telegram_selection(db,101,[{'user_id':user_id,
                'first_name':name,'username':'selected_person'}],target_contact_id=target)

    async def contacts(self,query=None):return await self.service.screen(self.identity,'contacts',query)

    async def test_full_phonebook_search_paging_private_fields_and_no_permission_tokens(self):
        self.directory().import_contacts(101,[{'source_key':str(n),'name':f'Личный контакт {n:03}',
            'phone':'+79990000000'} for n in range(75)])
        first,_=await self.contacts();second,_=await self.contacts({'offset':'30'})
        self.assertEqual(first['total'],76);self.assertEqual(first['limit'],30)
        self.assertFalse({x['id'] for x in first['items']}&{x['id'] for x in second['items']})
        found,_=await self.contacts({'query':'контакт 074'})
        item=found['items'][0];self.assertEqual(item['link_state'],'unlinked')
        self.assertNotIn('phone',item);self.assertNotIn('telegram_user_id',item)
        self.assertEqual(item['privacy_recipient_ids'],[]);self.assertNotIn('dialog_id',item)
        self.assertEqual((await self.contacts({'id':item['id']}))[0]['items'],found['items'])

    async def test_category_delta_and_confirmed_delete_do_not_touch_grants(self):
        page,rev=await self.contacts();person=page['items'][0]
        await self.action('contact.category_save',{'name':'Мой проект'},rev)
        page,rev=await self.contacts();category=next(x for x in page['categories'] if x['name']=='Мой проект')
        await self.action('contact.category_members',{'id':category['id'],'add_ids':[person['id']],'remove_ids':[]},rev)
        filtered,rev=await self.contacts({'category':category['id']})
        self.assertEqual([x['id'] for x in filtered['items']],[person['id']])
        self.assertEqual(PrivacyVault().snapshot(self.key).facts,())
        await self.action('contact.category_delete',{'id':category['id']},rev,confirm=True)
        page,_=await self.contacts();self.assertNotIn('Мой проект',[x['name'] for x in page['categories']])
        self.assertEqual(page['items'][0]['category_ids'],[])

    async def test_wrong_session_cross_kind_and_owner_change_fail_before_write(self):
        page,rev=await self.contacts();person=page['items'][0]
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.service.screen(replace(self.identity,session_id='B'*43),'contacts',{'id':person['id']})
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('contact.category_members',{'id':person['id'],'add_ids':[]},rev)
        self.change_owner()
        with self.assertRaisesRegex(MiniAppError,'unauthorized'):await self.contacts()

    async def test_uncategorized_read_filters_the_full_directory_and_validates_query(self):
        self.directory().import_contacts(101,[{'source_key':str(n),'name':f'Без группы {n:03}'} for n in range(65)])
        page,revision=await self.contacts()
        category=page['categories'][0]
        await self.action('contact.category_members',{'id':category['id'],'add_ids':[item['id'] for item in page['items']],'remove_ids':[]},revision)
        first,_=await self.contacts({'uncategorized':'1'})
        second,_=await self.contacts({'uncategorized':'1','offset':'30'})
        self.assertEqual(first['total'],36)
        self.assertEqual((len(first['items']),len(second['items'])),(30,6))
        self.assertTrue(all(not item['category_ids'] for item in first['items']+second['items']))
        self.assertEqual((await self.contacts({'uncategorized':'0'}))[0]['total'],66)
        self.assertEqual(PrivacyVault().snapshot(self.key).facts,())
        for query in ({'uncategorized':'yes'},{'uncategorized':True},
                      {'uncategorized':'1','category':category['id']},{'uncategorized':'1','id':page['items'][0]['id']}):
            with self.assertRaisesRegex(MiniAppError,'invalid_request'):
                await self.contacts(query)

    async def test_selected_contact_can_configure_access_before_dialogue(self):
        self.choose();page,_=await self.contacts({'query':'Новый человек'});person=page['items'][0]
        self.assertEqual(person['link_state'],'selected');self.assertNotIn('dialog_id',person)
        self.assertTrue(person['privacy_recipients'][0]['pending'])
        opaque=person['privacy_recipient_ids'][0]
        view,rev=await self.service.screen(self.identity,'privacy',{'id':opaque})
        recipient=view['recipients'][0];self.assertTrue(recipient['pending'])
        await self.action('privacy.recipient',{'id':opaque,'stealth':True},rev)
        _,rev=await self.service.screen(self.identity,'privacy')
        await self.action('privacy.fact_save',{'label':'Справка','text':'SYNTHETIC_SELECTED_ONLY',
            'level':'selected','allowed_recipient_ids':[opaque]},rev)
        key=DialogKey(101,'synthetic_connection',505)
        with self.assertRaisesRegex(PrivacyError,'unknown_recipient'):PrivacyVault().snapshot(key)
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM dialog_memory WHERE chat_id=505').fetchone())
        self.service.dialogs.ensure_dialog(key)
        self.assertEqual([f.text for f in PrivacyVault().snapshot(key).facts],['SYNTHETIC_SELECTED_ONLY'])

    async def test_privacy_token_cannot_be_used_for_dialogue_actions(self):
        self.choose();view,rev=await self.service.screen(self.identity,'privacy',{'query':'Новый человек'})
        recipient=view['recipients'][0]
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.service.screen(self.identity,'dialogs',{'id':recipient['id']})

    async def test_fact_selected_recipients_survive_search_and_later_pages(self):
        for number in range(35):self.choose(500+number,f'Контакт {number:03}')
        found,rev=await self.service.screen(self.identity,'privacy',{'query':'Контакт 034'})
        selected=found['recipients'][0]['id']
        await self.action('privacy.fact_save',{'label':'Факт','text':'SYNTHETIC_LATER_PAGE',
            'level':'selected','allowed_recipient_ids':[selected]},rev)
        first,_=await self.service.screen(self.identity,'privacy')
        self.assertEqual(first['total'],36);self.assertEqual(len(first['recipients']),30)
        self.assertNotIn(selected,[item['id'] for item in first['recipients']])
        self.assertEqual(first['facts'][0]['allowed_recipient_ids'],[selected])
        self.assertEqual(first['facts'][0]['selected_recipients'][0]['name'],'Контакт 034')
        empty,_=await self.service.screen(self.identity,'privacy',{'query':'Nothing matches'})
        self.assertEqual(empty['recipients'],[])
        self.assertEqual(empty['facts'][0]['allowed_recipient_ids'],[selected])

    async def test_multiple_connections_require_explicit_scope_and_never_mix_grants(self):
        self.service.dialogs.ensure_dialog(DialogKey(101,'second_connection',303),'Other')
        self.choose();contacts,_=await self.contacts({'query':'Новый человек'})
        choices=contacts['items'][0]['privacy_recipients'];self.assertEqual(len(choices),2)
        view,rev=await self.service.screen(self.identity,'privacy')
        with self.assertRaisesRegex(MiniAppError,'choose_recipient'):
            await self.action('privacy.fact_save',{'label':'Факт','text':'SYNTHETIC','level':'public'},rev)
        await self.action('privacy.fact_save',{'label':'Факт','text':'SYNTHETIC','level':'public',
            'connection_id':view['connections'][0]['id']},rev)
        view,rev=await self.service.screen(self.identity,'privacy')
        with self.assertRaisesRegex(MiniAppError,'invalid_request'):
            await self.action('privacy.fact_save',{'label':'Нельзя','text':'SYNTHETIC','level':'selected',
                'allowed_recipient_ids':[choice['id'] for choice in choices]},rev)

    async def test_imported_profile_id_has_no_preconfiguration_options(self):
        self.directory().import_contacts(101,[{'source_key':'p505','name':'Импортированный','telegram_user_id':505}],source='chat_profile')
        page,_=await self.contacts({'query':'Импортированный'})
        self.assertEqual(page['items'][0]['link_state'],'identified')
        self.assertEqual(page['items'][0]['privacy_recipients'],[])
        privacy,_=await self.service.screen(self.identity,'privacy',{'query':'Импортированный'})
        self.assertEqual(privacy['recipients'],[])

    async def test_contact_picker_link_is_owner_scoped_opaque_and_bounded(self):
        from owner_contacts import OwnerContactRequests
        requests=OwnerContactRequests(self.connect);requests.initialize()
        imported=self.directory().import_contacts(101,[{'source_key':'unlinked','name':'Привязать'}])
        page,rev=await self.contacts({'query':'Привязать'})
        response=await self.action('contact.pick',{'id':page['items'][0]['id']},rev)
        self.assertTrue(response['url'].startswith('https://t.me/synthetic_bot?start=contact_link_'))
        self.assertEqual(response['expires_in'],600)
        self.assertNotIn(imported['contact_ids'][0],response['url'])
        with closing(self.connect()) as db:
            row=db.execute('SELECT owner_id,target_contact_id,consumed_at FROM owner_contact_requests').fetchone()
        self.assertEqual(row,(101,imported['contact_ids'][0],None))
        page,rev=await self.contacts()
        bulk=await self.action('contact.pick',{},rev)
        self.assertEqual(bulk['url'],'https://t.me/synthetic_bot?start=contacts')
        self.assertIsNone(bulk['expires_in'])

    async def test_existing_dialogue_link_can_open_and_save_privacy_with_live_only_fallback(self):
        dialogues,_=await self.service.screen(self.identity,'dialogs')
        card=dialogues['items'][0]
        self.assertNotEqual(card['privacy_id'],card['id'])
        view,rev=await self.service.screen(self.identity,'privacy',{'id':card['id']})
        self.assertEqual(view['recipients'][0]['id'],card['privacy_id'])
        await self.action('privacy.recipient',{'id':card['id'],'stealth':True},rev)
        self.assertTrue(PrivacyVault().snapshot(self.key).stealth)
        fake=self.service.opaque(self.identity,'dialog',DialogKey(101,'synthetic_connection',999))
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.service.screen(self.identity,'privacy',{'id':fake})

    async def test_opaque_pool_supports_old_cap_then_bounds_new_entries_and_reclaims_expired(self):
        now=time.time()
        self.service.ids={str(n):(now+900,self.identity.session_id,'synthetic',n) for n in range(1500)}
        page,_=await self.contacts()
        self.assertEqual(page['total'],1)
        with patch('miniapp_service.MAX_OPAQUE_IDS',len(self.service.ids)):
            token=page['items'][0]['id']
            contact=self.service.resolve(self.identity,'contact',token)
            self.assertEqual(self.service.opaque(self.identity,'contact',contact),token)
            with self.assertRaisesRegex(MiniAppError,'rate_limited'):
                self.service.opaque(self.identity,'new_scope','new_record')
            self.service.ids['0']=(now-1,self.identity.session_id,'synthetic',0)
            self.assertIsInstance(self.service.opaque(self.identity,'new_scope','new_record'),str)


if __name__=='__main__':unittest.main()
