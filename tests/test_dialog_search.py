"""Owner-only Unicode search over real temporary SQLite; no Telegram requests."""
import unittest

import storage
from dialog_memory import DialogKey, DialogMemoryError, OwnerCommand
import test_miniapp_service as fixture


class DialogSearchTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp

    async def test_name_and_tag_search_reaches_people_beyond_first_page(self):
        for index in range(27):
            key = DialogKey(101, 'synthetic_connection', 1000 + index)
            self.service.dialogs.ensure_dialog(key, label=f'АнНа Студент {index}', username=f'person_{index}')
        listing, _ = await self.service.screen(self.identity, 'dialogs')
        self.assertEqual(len(listing['items']), 20)
        self.assertFalse(any(item['name'] == 'Друг' for item in listing['items']))
        found, _ = await self.service.screen(self.identity, 'dialogs', {'search': 'дРуГ'})
        self.assertEqual([item['name'] for item in found['items']], ['Друг'])
        names, _ = await self.service.screen(self.identity, 'dialogs', {'search': 'АННА', 'offset': '20'})
        self.assertEqual((names['total'], len(names['items']), names['has_more']), (27, 7, False))
        tags, _ = await self.service.screen(self.identity, 'dialogs', {'search': '@PERSON_0'})
        self.assertEqual([item['username'] for item in tags['items']], ['person_0'])
        self.client.list_messages.assert_not_awaited()

    async def test_search_is_literal_hidden_and_owner_isolated_and_read_only(self):
        found, _ = await self.service.screen(self.identity, 'dialogs', {'search': '% OR 1=1'})
        self.assertEqual(found['items'], [])
        view, _ = self.service.dialogs.dialog_list_page(101)
        self.service.dialogs.change_list_view(OwnerCommand(303, 101, 101, 88),
            expected_revision=view.revision, through=view.through)
        hidden, _ = await self.service.screen(self.identity, 'dialogs', {'search': 'Друг'})
        self.assertEqual(hidden['items'], [])
        self.assertTrue(hidden['can_restore'])
        self.assertIsNotNone(self.service.dialogs.export_snapshot(self.key))
        # The longstanding explicit exact tag selector remains available.
        exact, _ = await self.service.screen(self.identity, 'dialogs', {'query': '@synthetic_friend'})
        self.assertEqual(len(exact['items']), 1)
        storage.set_setting('owner_user_id', '909')
        with self.assertRaises(DialogMemoryError):
            self.service.dialogs.search_dialogs(101, 'Друг')

    async def test_excluded_people_remain_searchable_for_reenabling(self):
        snap = self.service.dialogs.snapshot(self.key)
        self.service.dialogs.mutate_dialog(self.key, OwnerCommand(303, 101, 101, 91),
            expected_revision=snap.revision, expected_global_revision=snap.global_revision, excluded=True)
        found, _ = await self.service.screen(self.identity, 'dialogs', {'search': 'Друг'})
        self.assertTrue(found['items'][0]['excluded'])
        with self.assertRaises(DialogMemoryError):
            self.service.dialogs.search_dialogs(101, 'x' * 101)
