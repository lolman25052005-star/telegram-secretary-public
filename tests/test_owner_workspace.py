"""Owner UI contracts using real temporary stores and synthetic private facts/files."""
from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_miniapp_service as fixture
from miniapp_auth import MiniAppError
from privacy_vault import PrivacyVault
from dialog_memory import DialogKey


class OwnerWorkspaceTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.MiniAppServiceTests.setUp
    request_id = fixture.MiniAppServiceTests.request_id
    action = fixture.MiniAppServiceTests.action
    change_owner = fixture.MiniAppServiceTests.change_owner

    async def privacy(self):
        return await self.service.screen(self.identity, 'privacy')

    async def add_fact(self, *, text='SYNTHETIC_OWNER_PRIVATE_7781'):
        view, revision = await self.privacy()
        await self.action('privacy.fact_save', {'label': 'Справка владельца', 'text': text,
            'level': 'selected', 'allowed_recipient_ids': [view['recipients'][0]['id']]}, revision)
        return (await self.privacy())[0]['facts'][-1]

    async def test_privacy_grant_enable_revoke_and_no_stable_ids_in_ui(self):
        view, revision = await self.privacy()
        selected = view['recipients'][0]
        self.assertFalse(selected['stealth'])
        self.assertNotEqual('202', selected['id'])
        await self.action('privacy.recipient', {'id': selected['id'], 'stealth': True,
                          'custom_style': 'Отвечать коротко.'}, revision)
        fact = await self.add_fact()
        lease = PrivacyVault().snapshot(self.key)
        self.assertTrue(lease.stealth)
        self.assertEqual(lease.custom_style, 'Отвечать коротко.')
        self.assertEqual(lease.facts[0].text, 'SYNTHETIC_OWNER_PRIVATE_7781')
        view, revision = await self.privacy()
        fact = view['facts'][0]
        await self.action('privacy.fact_save', {**fact, 'allowed_recipient_ids': []}, revision)
        self.assertEqual(PrivacyVault().snapshot(self.key).facts, ())
        self.assertFalse(PrivacyVault().is_current(lease))

    async def test_private_fact_delete_requires_confirmation(self):
        await self.add_fact()
        view, revision = await self.privacy()
        payload = {'id': view['facts'][0]['id']}
        first = await self.action('privacy.fact_delete', payload, revision)
        self.assertIn('confirmation', first)
        self.assertEqual(len((await self.privacy())[0]['facts']), 1)
        await self.action('privacy.fact_delete', {**payload,
            'confirmation_token': first['confirmation']['token']}, revision)
        self.assertEqual((await self.privacy())[0]['facts'], [])

    async def test_recipient_and_fact_ids_are_bound_to_session_and_kind(self):
        await self.add_fact()
        view, revision = await self.privacy()
        other = replace(self.identity, session_id='B' * 43)
        for action, payload in (
            ('privacy.recipient', {'id': view['recipients'][0]['id'], 'stealth': True}),
            ('privacy.fact_save', {**view['facts'][0], 'allowed_recipient_ids': []}),
        ):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.service.action(other, action, payload, revision, self.request_id())
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('privacy.recipient', {'id': view['facts'][0]['id'], 'stealth': True}, revision)

    async def test_owner_change_denies_sensitive_screens_and_import(self):
        view, _ = await self.service.screen(self.identity, 'archive')
        selected = view['recipients'][0]['id']
        self.change_owner()
        for name in ('privacy', 'storage', 'archive'):
            with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                await self.service.screen(self.identity, name)
        with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
            await self.service.import_archive(self.identity, b'{}', [selected], self.request_id())

    async def test_private_grants_cannot_span_connections(self):
        self.service.dialogs.ensure_dialog(DialogKey(101, 'other_connection', 404), label='Другой')
        view, revision = await self.privacy()
        ids = [item['id'] for item in view['recipients']]
        with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
            await self.action('privacy.fact_save', {'label': 'Справка', 'text': 'SYNTHETIC',
                'level': 'selected', 'allowed_recipient_ids': ids}, revision)
        self.assertEqual((await self.privacy())[0]['facts'], [])

    def media(self, name='202_91.mp4', *, old=True):
        folder = self.path.parent / 'media'
        folder.mkdir(exist_ok=True)
        path = folder / name
        path.write_bytes(b'SYNTHETIC_RAW_VIDEO')
        if old:
            os.utime(path, (time.time() - 90000, time.time() - 90000))
        return path

    async def test_storage_delete_requires_confirmation_and_keeps_database(self):
        media = self.media()
        view, revision = await self.service.screen(self.identity, 'storage')
        item = next(item for item in view['items'] if item['name'] == media.name)
        self.assertTrue(item['can_delete'])
        self.assertNotIn(str(self.path.parent), json.dumps(view))
        payload = {'id': item['id']}
        response = await self.action('storage.delete', payload, revision)
        self.assertIn('confirmation', response)
        self.assertTrue(media.is_file())
        await self.action('storage.delete', {**payload,
            'confirmation_token': response['confirmation']['token']}, revision)
        self.assertFalse(media.exists())
        self.assertTrue(self.path.is_file())

    async def test_export_size_and_confirmed_cleanup_use_only_session_handles(self):
        from test_owner_chat_exports import NOW, CHAT, message
        from owner_chat_exports import OwnerExportStore
        store = OwnerExportStore(self.path.parent/'exports.sqlite',owner_id=self.identity.user_id,
            owner_guard=lambda:True,private_guard=lambda _:True,clock=lambda:NOW)
        store.catalog([{'id':CHAT,'kind':'group','title':'Синтетический чат'}])
        store.select(CHAT,enabled=True,scheduled=False,expected=0)
        job = store.request(CHAT,cutoff=NOW,key='cleanup')
        store.target(job,1)
        store.page(job,[message(1)])
        store.seal(job)
        store.claim_part()
        store.finish_part(job,1)
        store.clock = lambda:NOW+90000
        with patch.object(self.service,'export_store',return_value=store):
            view,revision = await self.service.screen(self.identity,'storage')
            item = view['exports']['items'][0]
            self.assertNotIn(job,json.dumps(view))
            self.assertNotIn('Исходное сообщение',json.dumps(view,ensure_ascii=False))
            self.assertGreater(item['bytes'],0)
            payload = {'id':item['id']}
            first = await self.action('storage.delete',payload,revision)
            self.assertGreater(store.storage_inventory()['copy_bytes'],0)
            await self.action('storage.delete',{**payload,'confirmation_token':first['confirmation']['token']},revision)
        self.assertEqual(store.storage_inventory()['copy_bytes'],0)
        self.assertEqual(store.storage_inventory()['source_messages'],1)

    async def test_storage_delete_rejects_changed_file_or_session(self):
        media = self.media()
        view, revision = await self.service.screen(self.identity, 'storage')
        item = next(item for item in view['items'] if item['name'] == media.name)
        payload = {'id': item['id']}
        first = await self.action('storage.delete', payload, revision)
        media.write_bytes(b'NEW_SYNTHETIC_CONTENT')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('storage.delete', {**payload,
                'confirmation_token': first['confirmation']['token']}, revision)
        self.assertTrue(media.exists())
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            self.service.resolve(replace(self.identity, session_id='B' * 43), 'storage_file', item['id'])

    async def test_recent_media_cannot_be_deleted_even_after_confirmation(self):
        media = self.media(old=False)
        view, revision = await self.service.screen(self.identity, 'storage')
        item = next(item for item in view['items'] if item['name'] == media.name)
        self.assertFalse(item['can_delete'])
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('storage.delete', {'id': item['id']}, revision, confirm=True)
        self.assertTrue(media.exists())

    async def test_import_accepts_selected_human_only_and_keeps_media_source_without_paths(self):
        view, _ = await self.service.screen(self.identity, 'archive')
        chosen = view['recipients'][0]['id']
        data = {'chats': {'list': [
            {'id': 202, 'type': 'personal_chat', 'messages': [
                {'id': 1, 'type': 'message', 'from_id': 'user202', 'from': 'Друг',
                 'date': '2026-09-01T12:00:00', 'text': 'SYNTHETIC_SELECTED_ARCHIVE'},
                {'id': 2, 'type': 'message', 'from_id': 'user202', 'from': 'Друг',
                 'date': '2026-09-01T12:01:00', 'text': '', 'media_type': 'video_message',
                 'file': 'https://example.invalid/never-fetch.mp4'}]},
            {'id': 999, 'type': 'personal_chat', 'messages': [
                {'id': 1, 'type': 'message', 'from_id': 'user999', 'from': 'Чужой',
                 'date': '2026-09-01T12:00:00', 'text': 'SYNTHETIC_UNSELECTED'}]}
        ]}}
        result = await self.service.import_archive(self.identity, json.dumps(data).encode(), [chosen], self.request_id())
        self.assertEqual(result['imported'], 2)
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT owner_id,connection_id,chat_id,source,text FROM imported_chat_text ORDER BY message_id').fetchall()
        self.assertEqual(rows[0], (101, 'synthetic_connection', 202, 'text', 'SYNTHETIC_SELECTED_ARCHIVE'))
        self.assertEqual(rows[1][3:], ('video_note_caption', ''))
        self.assertNotIn('SYNTHETIC_UNSELECTED', repr(rows))
        self.assertNotIn('never-fetch', repr(rows))

    async def test_import_rejects_other_session_recipient_before_write(self):
        view, _ = await self.service.screen(self.identity, 'archive')
        other = replace(self.identity, session_id='B' * 43)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.import_archive(other, b'{}', [view['recipients'][0]['id']], self.request_id())
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='imported_chat_text'").fetchone())

    async def test_owner_can_edit_or_delete_oversized_fact_set_even_when_runtime_rejects_it(self):
        view, revision = await self.privacy()
        await self.action('privacy.recipient', {'id': view['recipients'][0]['id'], 'stealth': True}, revision)
        for _ in range(3):
            await self.add_fact(text='x' * 800)
        view, revision = await self.privacy()
        self.assertEqual(len(view['facts']), 3)
        self.assertTrue(view['recipients'][0]['disclosure_warning'])
        await self.action('privacy.fact_delete', {'id': view['facts'][0]['id']}, revision, confirm=True)
        self.assertEqual(len((await self.privacy())[0]['facts']), 2)

    async def test_saved_style_remains_editable_when_stealth_is_disabled(self):
        view, revision = await self.privacy()
        await self.action('privacy.recipient', {'id': view['recipients'][0]['id'], 'stealth': False,
                          'custom_style': 'Мой сохранённый стиль'}, revision)
        view, _ = await self.privacy()
        self.assertEqual(view['recipients'][0]['custom_style'], 'Мой сохранённый стиль')
        self.assertEqual(PrivacyVault().snapshot(self.key).custom_style, '')


if __name__ == '__main__':
    unittest.main()
