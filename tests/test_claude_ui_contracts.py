"""Claude C-11/C-12: actual owner HTTP boundaries, UTF-8 and paged grants."""
from contextlib import closing
import json
import sqlite3
import unittest

import test_miniapp_http as http
import test_miniapp_service as fixture
from contact_directory import ContactDirectory
from privacy_vault import PrivacyVault


class ResponseContractTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = http.MiniAppHttpTests.asyncSetUp
    guard = http.MiniAppHttpTests.guard
    screen = http.MiniAppHttpTests.screen
    action = http.MiniAppHttpTests.action
    request = http.MiniAppHttpTests.request
    login = http.MiniAppHttpTests.login
    authorized = http.MiniAppHttpTests.authorized

    async def test_c12_real_contact_and_privacy_filter_queries(self):
        await self.login()
        async def screen(identity, name, query):
            self.assertIn(name, ('contacts', 'privacy'))
            self.assertEqual(query['offset'], '30')
            self.assertEqual(query['query'], '@some &connection=x')
            self.assertEqual(query.get('category', query.get('connection')), 'scope_a')
            return {'items': [], 'recipients': []}, 0
        self.service.screen.side_effect = screen
        for route, parameter in (('contacts', 'category'), ('privacy', 'connection')):
            response = await self.request('/api/v1/' + route +
                '?offset=30&query=%40some+%26connection%3Dx&' + parameter + '=scope_a',
                headers=self.authorized())
            self.assertEqual(response.status, 200)
        duplicate = await self.request('/api/v1/contacts?category=a&category=b',
            headers=self.authorized())
        self.assertEqual(duplicate.status, 400)

    async def test_c11_thirty_long_cyrillic_drafts_fit_utf8_client_limit(self):
        await self.login()
        rows = [{'id':str(i), 'text':'Ж' * 3000} for i in range(30)]
        self.service.screen.side_effect = lambda *_: (None, 0)
        async def screen(*_): return {'items':rows}, 1
        self.service.screen.side_effect = screen
        response = await self.request('/api/v1/drafts', headers=self.authorized())
        self.assertEqual(response.status, 200)
        body = await response.read()
        self.assertLess(len(body), 524288)
        self.assertEqual(json.loads(body)['data']['items'], rows)


class PrivacyPayloadTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp

    async def test_c11_forty_facts_hundred_grantees_have_bounded_pages_without_lost_grants(self):
        with closing(self.connect()) as db, db:
            db.executemany('INSERT INTO dialog_memory(owner_id,connection_id,chat_id,label,username) '
                'VALUES(101,?,?,?,?)', [('synthetic_connection',500+i,'Тестовый человек '+str(i),'student_'+str(i)) for i in range(100)])
        directory = ContactDirectory(self.connect)
        if hasattr(directory, 'initialize'): directory.initialize(101)
        vault = PrivacyVault()
        revision = 0
        for i in range(40):
            _, revision = vault.put_fact(101, 'synthetic_connection', label='Синтетическая справка '+str(i),
                text='Ф'*800, level='selected', expected_revision=revision, allowed_chat_ids=list(range(500,600)))
        data, version = await self.service.screen(self.identity, 'privacy')
        self.assertLess(len(json.dumps({'data':data,'revision':version},ensure_ascii=False).encode()),524288)
        self.assertLessEqual(len(data['facts']),10)
        seen = set()
        while True:
            for item in data['facts']:
                self.assertEqual(len(item['allowed_recipient_ids']),100)
                self.assertLessEqual(len(item['selected_recipients']),30)
                seen.add(item['id'])
            if data['facts_next_offset'] is None: break
            data,_ = await self.service.screen(self.identity,'privacy',{'fact_offset':str(data['facts_next_offset'])})
        self.assertEqual(len(seen),40)


if __name__ == '__main__': unittest.main()
