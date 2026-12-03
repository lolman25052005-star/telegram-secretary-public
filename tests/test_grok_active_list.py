"""Synthetic SQLite and owner-action boundaries for hidden active Grok."""
from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import test_dialog_controls as controls_fixture
import test_dialog_memory as memory_fixture
memory = memory_fixture.memory
controls = controls_fixture.controls

class ActiveGrokStoreTests(unittest.TestCase):
    for _name in ('setUp','query','archive','command','mutate'):
        locals()[_name] = getattr(memory_fixture.DialogMemoryTests,_name)

    def test_active_page_ignores_visibility_and_exclusion_but_not_expiry_or_owner(self):
        now = 1800000000.0
        self.store.clock = lambda: now
        self.store.ensure_dialog(self.key,'Synthetic hidden active')
        self.archive(1)
        self.store.remember(self.key,1,'human','synthetic memory')
        self.assertTrue(self.mutate(style='aggressive',excluded=True))
        self.store.ensure_dialog(memory.DialogKey(101,'synthetic-business',303),'Synthetic ordinary')
        view,_ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(self.command(2),expected_revision=view.revision,through=view.through))
        for owner,chat,expires in ((999,404,now+600),(101,505,now),(101,606,now+1201)):
            self.query('INSERT INTO dialog_memory(owner_id,connection_id,chat_id,style,grok_expires_at) VALUES(?,?,?,?,?)',
                       (owner,'synthetic-business',chat,'mock',expires))
        tables = ('dialog_memory','dialog_entries','dialog_list_view','dialog_list_activity','dialog_commands','messages')
        before = {table:self.query('SELECT * FROM '+table) for table in tables}
        self.assertEqual([row.key for row in self.store.active_grok_page(101)],[self.key])
        self.assertEqual({table:self.query('SELECT * FROM '+table) for table in tables},before)
        self.assertEqual(self.store.snapshot(self.key).grok_expires_at,now+1200)
        memory_fixture.storage.set_setting('owner_user_id','999')
        with self.assertRaisesRegex(memory.DialogMemoryError,'dialog_owner_denied'):
            self.store.active_grok_page(101)

    def test_active_pagination_and_snapshot_expiry_recheck(self):
        now = 1800000000.0
        self.store.clock = lambda: now
        for number in range(11):
            key = memory.DialogKey(101,'synthetic-business',700+number)
            self.store.ensure_dialog(key)
            snapshot = self.store.snapshot(key)
            self.assertTrue(self.store.mutate_dialog(key,self.command(number+1),
                expected_revision=snapshot.revision,expected_global_revision=snapshot.global_revision,style='mock'))
        self.assertEqual([row.key.chat_id for row in self.store.active_grok_page(101,limit=8)],list(range(710,702,-1)))
        self.assertEqual([row.key.chat_id for row in self.store.active_grok_page(101,limit=8,offset=8)],[702,701,700])
        for limit,offset in ((0,0),(21,0),(True,0),(8,-1),(8,10001)):
            with self.assertRaisesRegex(memory.DialogMemoryError,'invalid_dialog_page'):
                self.store.active_grok_page(101,limit=limit,offset=offset)
        calls = 0
        def clock():
            nonlocal calls
            calls += 1
            return now+1199 if calls==1 else now+1200
        self.store.clock = clock
        self.assertEqual(self.store.active_grok_page(101),())

class ActiveGrokActionTests(unittest.IsolatedAsyncioTestCase):
    for _name in ('event','emit','until','asyncSetUp','make_application','send','click',
                  'finish_export','snapshot','select','texts'):
        locals()[_name] = getattr(controls_fixture.DialogControlTests,_name)

    async def action(self,name,*,page=None,text='Активный Грок',value=None,number=None,**changes):
        number = self.next_id if number is None else number
        self.next_id = max(self.next_id,number+1)
        context = SimpleNamespace(bot=self.app.bot,application=self.app)
        return await controls.perform_dialog_action(self.event(number,text,**changes),context,name,
            key=page.key if page else None,value=value,
            expected_revision=page.revision if page else None,
            expected_global_revision=page.global_revision if page else None)

    async def activate_and_hide(self):
        await self.select(grok=True)
        await self.click('AGGRESSIVE')
        await self.click('CONFIRM_STYLE')
        await self.click('DIALOGS')
        await self.click('CLEAR_LIST')
        await self.click('CONFIRM_LIST')

    async def test_hidden_active_has_only_stop_controls_and_stop_preserves_visibility(self):
        await self.activate_and_hide()
        view = self.store.dialog_list_page(101)[0]
        before = self.snapshot()
        ordinary = await self.action('grok_list')
        self.assertEqual(ordinary.choices,())
        self.assertIn((controls.ACTIVE_GROK,),ordinary.rows)
        active = await self.action('grok_active_list')
        self.assertEqual(active.mode,'grok_active_dialogs')
        self.assertEqual([pair for _,pair in active.choices],[('connection-a',202)])
        selected = SimpleNamespace(key=active.choices[0][1],revision=None,global_revision=None)
        card = await self.action('grok_active',page=selected)
        self.assertEqual(card.mode,'grok_active')
        self.assertEqual(card.rows,(('Выключить Грок',),))
        self.assertEqual(self.snapshot(),before)
        self.grok_available = False
        runtime = self.app.bot_data['business_runtime']
        with patch.object(runtime,'dialog_changed') as changed:
            stopped = await self.action('stop_grok',page=card,text='Выключить Грок',value='aggressive')
            changed.assert_called_once_with(101,'connection-a',202)
        self.assertEqual(stopped.mode,'grok_active')
        self.assertEqual(stopped.rows,())
        self.assertEqual(self.snapshot(),replace(before,revision=before.revision+1,
                         control_revision=before.control_revision+1,style='normal',grok_expires_at=0.0))
        self.assertEqual(self.store.dialog_list_page(101)[0],view)
        self.assertEqual(self.store.list_dialogs(101),())
        self.assertEqual((await self.action('grok_active_list')).choices,())
        self.endpoint.assert_not_awaited()

    async def test_stop_rejects_wrong_text_owner_and_stale_revision_without_renewal(self):
        await self.activate_and_hide()
        active = await self.action('grok_active_list')
        selected = SimpleNamespace(key=active.choices[0][1],revision=None,global_revision=None)
        card = await self.action('grok_active',page=selected)
        before = self.snapshot()
        for changes in ({'text':controls.GROK_CONFIRM},{'user':404},{'chat':-101,'chat_type':'group'},
                        {'sender_bot':True},{'kind':'edited_message'},{'kind':'business_message'}):
            await self.action('stop_grok',page=card,**{'text':'Выключить Грок',**changes})
            self.assertEqual(self.snapshot(),before)
        self.store.remember(self.key,888,'human','fresh input changes revision')
        current = self.snapshot()
        runtime = self.app.bot_data['business_runtime']
        with patch.object(runtime,'dialog_changed') as changed:
            result = await self.action('stop_grok',page=card,text='Выключить Грок')
            self.assertIn('Ничего не изменено',result.text)
            self.assertEqual(self.snapshot(),current)
            changed.assert_not_called()
        self.endpoint.assert_not_awaited()

if __name__=='__main__':
    unittest.main()
