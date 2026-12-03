"""Offline owner file flows over real SQLite, archive bytes and local TXT reader."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import hashlib
import stat
import unittest
from unittest.mock import AsyncMock, patch

import storage
import test_miniapp_service as fixtures
from dialog_memory import DialogKey
from file_catalog import FileCatalog, FileCatalogError
from miniapp_auth import MiniAppError
from file_service import index_existing_archives
from owner_response_fixtures import completed_response


class FileServiceTests(unittest.IsolatedAsyncioTestCase):
    # Reuse setup only, not the unrelated Google/calendar test cases.
    request_id = fixtures.MiniAppServiceTests.request_id
    action = fixtures.MiniAppServiceTests.action
    change_owner = fixtures.MiniAppServiceTests.change_owner

    def setUp(self):
        fixtures.MiniAppServiceTests.setUp(self)
        self.media = Path(self.temp.name) / 'media'
        self.media.mkdir()
        archive_patch = patch('media_archive.MEDIA_DIR', self.media)
        archive_patch.start(); self.addCleanup(archive_patch.stop)
        # Some suite fixtures reload storage; use this test's exact binding.
        storage_patch = patch('voice_runtime.get_message', storage.get_message)
        storage_patch.start(); self.addCleanup(storage_patch.stop)
        self.catalog = FileCatalog(self.connect)
        self.catalog.initialize()
        self.connections = {}
        self.application.bot.get_business_connection = AsyncMock(side_effect=self.connection)
        self.application.bot.send_document = AsyncMock(return_value=SimpleNamespace(message_id=900))
        self.application.bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=901))

    async def connection(self, connection_id):
        return self.connections.setdefault(connection_id, SimpleNamespace(
            id=connection_id, user=SimpleNamespace(id=self.owner), is_enabled=True,
            rights=SimpleNamespace(can_reply=True)))

    def add(self, number=1, *, key=None, data=b'Synthetic document text', path=True,
            name='Synthetic.txt', kind='document'):
        key = key or self.key
        archive = self.media / f'{key.chat_id}-{number}.bin'
        if path:
            archive.write_bytes(data)
        storage.save_message(key.connection_id, key.chat_id, number, key.chat_id,
            'Synthetic', None, 'Original caption', kind, str(archive) if path else None)
        asset = self.catalog.register(owner_id=self.owner, connection_id=key.connection_id,
            chat_id=key.chat_id, message_id=number, filename=name, mime_type='text/plain',
            declared_bytes=len(data), media_type=kind)
        return self.service.opaque(self.identity, 'file', asset), archive, asset

    async def detail(self, opaque):
        return await self.service.screen(self.identity, 'files', {'id': opaque})

    def recipient(self, key=None):
        return self.service.opaque(self.identity, 'dialog', key or self.key)

    async def pending(self, opaque, version, *, recipient=None, caption='Synthetic caption'):
        payload = {'id': opaque, 'recipient_id': recipient or self.recipient(), 'caption': caption}
        # Preserve old single-use confirmation compatibility after the policy change.
        with patch('file_service.requires_confirmation', return_value=True):
            response = await self.action('file.send', payload, version)
        self.assertIn('confirmation', response)
        self.application.bot.send_document.assert_not_awaited()
        return {**payload, 'confirmation_token': response['confirmation']['token']}

    def delivery_states(self):
        with closing(self.connect()) as db:
            return [row[0] for row in db.execute('SELECT state FROM file_deliveries')]

    async def test_get_file_screens_do_not_initialize_schema_or_index_archives(self):
        opaque,_,_=self.add()
        with closing(self.connect()) as db:before=tuple(db.iterdump())
        with patch('file_service.index_existing_archives',side_effect=AssertionError('GET indexed archives')), patch.object(FileCatalog,'initialize',side_effect=AssertionError('GET initialized catalog')):
            await self.service.screen(self.identity,'files',{})
            await self.detail(opaque)
        with closing(self.connect()) as db:self.assertEqual(before,tuple(db.iterdump()))

    async def test_telegram_direct_send_has_no_confirmation_and_ignores_client_source_claim(self):
        opaque, archive, _ = self.add()
        detail, version = await self.detail(opaque)
        self.assertFalse(detail['file']['requires_confirmation'])
        payload = {'id': opaque, 'recipient_id': self.recipient(), 'caption': 'Synthetic'}
        result = await self.action('file.send', {**payload, 'source': 'drive'}, version)
        self.assertNotIn('confirmation', result)
        self.assertEqual(result['delivery_state'], 'sent')
        self.application.bot.send_document.assert_awaited_once()
        self.assertEqual(self.application.bot.send_document.await_args.kwargs['document'], archive.read_bytes())

    async def test_direct_send_uncertainty_retains_durable_claim_after_web_ledger_expiry(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        payload = {'id': opaque, 'recipient_id': self.recipient()}
        request = self.request_id()
        self.application.bot.send_document.side_effect = TimeoutError('synthetic')
        result, _ = await self.service.action(self.identity, 'file.send', payload, version, request)
        self.assertEqual(result['delivery_state'], 'unknown')
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM miniapp_actions')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.service.action(self.identity, 'file.send', payload, version, request)
        self.assertEqual(self.delivery_states(), ['uncertain'])
        self.application.bot.send_document.assert_awaited_once()

    async def test_direct_send_pause_during_validation_prevents_delivery(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        async def paused(_):
            storage.set_setting('auto_reply_enabled', '0')
            return 'document'
        with patch('file_delivery.delivery_kind', side_effect=paused):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('file.send', {'id': opaque, 'recipient_id': self.recipient()}, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_read_refresh_confirm_send_binds_exact_bytes_and_recipient(self):
        opaque, archive, asset = self.add(data='Только синтетический текст'.encode())
        first, version = await self.detail(opaque)
        self.assertEqual(first['file']['text'], '')
        self.assertTrue(first['file']['can_read'])
        read = await self.action('file.read', {'id': opaque}, version)
        self.assertEqual(read['read_status'], 'ok')
        detail, refreshed = await self.detail(opaque)
        self.assertNotEqual(version, refreshed)
        self.assertEqual(detail['file']['text'], 'Только синтетический текст')
        self.assertEqual(self.catalog.get(self.owner, asset)['status'], 'extracted')
        confirmed = await self.pending(opaque, refreshed)
        sent = await self.action('file.send', confirmed, refreshed)
        self.assertEqual(sent['delivery_state'], 'sent')
        self.application.bot.send_document.assert_awaited_once_with(
            chat_id=202, business_connection_id='synthetic_connection', document=archive.read_bytes(),
            filename='Synthetic.txt', caption='Synthetic caption', parse_mode=None,
            disable_content_type_detection=True)
        self.assertEqual(self.delivery_states(), ['sent'])

    async def test_cached_read_is_idempotent_and_never_reinvokes_parser(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        await self.action('file.read', {'id': opaque}, version)
        _, version = await self.detail(opaque)
        with patch('document_reader.read_document', side_effect=AssertionError('cache must be reused')):
            response = await self.action('file.read', {'id': opaque}, version)
        self.assertEqual(response['read_status'], 'cached')

    async def test_confirmed_static_photo_sends_photo_bubble_with_exact_approved_bytes(self):
        from test_file_delivery import png
        data = png()
        opaque, _, _ = self.add(data=data, name='Synthetic.png', kind='photo')
        _, version = await self.detail(opaque)
        with patch('file_delivery.delivery_kind', AsyncMock(return_value='photo')) as prepare:
            pending = await self.pending(opaque, version)
            prepare.assert_not_awaited()
            self.application.bot.send_photo.assert_not_awaited()
            result = await self.action('file.send', pending, version)
        self.assertEqual(result['delivery_state'], 'sent')
        prepare.assert_awaited_once_with(data)
        self.application.bot.send_photo.assert_awaited_once_with(chat_id=202,
            business_connection_id='synthetic_connection',photo=data,filename='Synthetic.png',
            caption='Synthetic caption',parse_mode=None)
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(), ['sent'])

    async def test_confirmed_photo_uncertainty_never_falls_back_or_reuses_confirmation(self):
        from test_file_delivery import png
        opaque, _, _ = self.add(data=png(), name='Synthetic.png', kind='photo')
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        self.application.bot.send_photo.side_effect = TimeoutError('synthetic uncertain delivery')
        with patch('file_delivery.delivery_kind', AsyncMock(return_value='photo')):
            result = await self.action('file.send', pending, version)
            self.assertEqual(result['delivery_state'], 'unknown')
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('file.send', pending, version)
        self.assertEqual(self.delivery_states(), ['uncertain'])
        self.application.bot.send_photo.assert_awaited_once()
        self.application.bot.send_document.assert_not_awaited()

    async def test_source_deleted_during_photo_validation_cannot_be_sent(self):
        from test_file_delivery import png
        opaque, _, _ = self.add(data=png(), name='Synthetic.png', kind='photo')
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        async def edited(_data):
            storage.mark_deleted(self.key.chat_id, 1)
            return 'photo'
        with patch('file_delivery.delivery_kind', side_effect=edited):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('file.send', pending, version)
        self.application.bot.send_photo.assert_not_awaited()
        self.application.bot.send_document.assert_not_awaited()

    async def test_delivery_work_quota_rejects_before_photo_validation(self):
        from abuse_limits import AbuseRejected
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        with patch('abuse_limits.admit_owner_work', side_effect=AbuseRejected('abuse_rate_limit')), \
                patch('file_delivery.delivery_kind', AsyncMock()) as prepare:
            with self.assertRaisesRegex(AbuseRejected, 'abuse_rate_limit'):
                await self.action('file.send', pending, version)
        prepare.assert_not_awaited()
        self.application.bot.send_photo.assert_not_awaited()
        self.application.bot.send_document.assert_not_awaited()

    async def test_missing_archive_metadata_disables_actions_in_list_and_detail(self):
        opaque, _, _ = self.add(path=False)
        listing, _ = await self.service.screen(self.identity, 'files')
        detail, version = await self.detail(opaque)
        for item in (listing['items'][0], detail['file']):
            self.assertFalse(item['can_read'])
            self.assertFalse(item['can_send'])
        with self.assertRaisesRegex(MiniAppError, 'file_unavailable'):
            await self.action('file.read', {'id': opaque}, version)

    async def test_stale_catalog_list_disables_actions_and_detail_refuses(self):
        opaque, _, _ = self.add()
        storage.update_message_text(202, 1, 'Changed caption')
        listing, _ = await self.service.screen(self.identity, 'files')
        self.assertEqual(listing['items'][0]['status'], 'stale')
        self.assertFalse(listing['items'][0]['can_read'])
        self.assertFalse(listing['items'][0]['can_send'])
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.detail(opaque)

    async def test_source_hash_change_between_detail_and_action_requires_refresh(self):
        opaque, archive, _ = self.add(data=b'original')
        _, version = await self.detail(opaque)
        archive.write_bytes(b'modified')  # Same length: size alone must not authorize it.
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.read', {'id': opaque}, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_hash_change_after_confirmation_prevents_sending_substitute(self):
        opaque, archive, _ = self.add(data=b'original')
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        archive.write_bytes(b'modified')
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_delete_after_confirmation_rejects_original_and_derivative(self):
        opaque, _, asset = self.add()
        _, version = await self.detail(opaque)
        await self.action('file.read', {'id': opaque}, version)
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        storage.mark_deleted(202, 1)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.assertIsNone(self.catalog.get(self.owner, asset))
        self.application.bot.send_document.assert_not_awaited()

    async def test_wrong_recipient_cannot_reuse_confirmation(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        another = DialogKey(self.owner, 'another_connection', 404)
        self.service.dialogs.ensure_dialog(another, label='Another synthetic person')
        pending['recipient_id'] = self.recipient(another)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_source_connection_revoked_after_confirmation_prevents_send(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        self.connections[self.key.connection_id].is_enabled = False
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_target_without_reply_right_never_receives_file(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        target = DialogKey(self.owner, 'target_connection', 404)
        self.service.dialogs.ensure_dialog(target, label='Target synthetic person')
        pending = await self.pending(opaque, version, recipient=self.recipient(target))
        connection = await self.connection(target.connection_id)
        connection.rights.can_reply = False
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_not_awaited()

    async def test_duplicate_confirmation_and_same_request_cannot_send_twice(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        request = self.request_id()
        await self.service.action(self.identity, 'file.send', pending, version, request)
        with self.assertRaises(MiniAppError):
            await self.service.action(self.identity, 'file.send', pending, version, request)
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_uncertain_network_claim_is_durable_and_never_retried(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        pending = await self.pending(opaque, version)
        self.application.bot.send_document.side_effect = TimeoutError('synthetic transport uncertainty')
        result = await self.action('file.send', pending, version)
        self.assertEqual(result['delivery_state'], 'unknown')
        self.assertEqual(self.delivery_states(), ['uncertain'])
        with self.assertRaisesRegex(MiniAppError, 'stale'):
            await self.action('file.send', pending, version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_owner_change_during_read_prevents_saving_or_sending(self):
        opaque, _, asset = self.add()
        _, version = await self.detail(opaque)
        async def changed_owner(*args, **kwargs):
            self.change_owner()
            return {'status': 'ok', 'text': 'Late synthetic text'}
        with patch('document_reader.read_document', side_effect=changed_owner):
            with self.assertRaisesRegex(MiniAppError, 'unauthorized'):
                await self.action('file.read', {'id': opaque}, version)
        with closing(self.connect()) as db:
            self.assertIsNone(db.execute('SELECT extracted_text FROM file_catalog_assets WHERE asset_id=?', (asset,)).fetchone()[0])
        self.application.bot.send_document.assert_not_awaited()

    async def test_cross_owner_and_cross_session_ids_cannot_read_archive(self):
        opaque, _, _ = self.add()
        for identity, error in ((replace(self.identity, user_id=999), 'unauthorized'),
                                (replace(self.identity, session_id='B' * 43), 'stale')):
            with self.subTest(error=error):
                with self.assertRaisesRegex(MiniAppError, error):
                    await self.service.screen(identity, 'files', {'id': opaque})
        self.application.bot.get_business_connection.assert_not_awaited()

    async def test_search_scope_is_applied_before_pagination_and_paths_are_absent(self):
        self.add(name='Synthetic Schedule.txt')
        other = DialogKey(self.owner, 'other_connection', 404)
        self.service.dialogs.ensure_dialog(other, label='Another synthetic person')
        self.add(2, key=other, name='Synthetic Schedule.txt')
        listing, _ = await self.service.screen(self.identity, 'files', {
            'search': 'SCHEDULE', 'dialog': self.recipient(), 'offset': '0'})
        self.assertEqual(len(listing['items']), 1)
        self.assertNotIn(str(self.media), str(listing))
        self.assertNotIn('source_revision', str(listing))
        self.assertNotIn('synthetic_connection', str(listing))

    async def test_catalog_validation_and_unavailability_become_safe_api_errors(self):
        with self.assertRaisesRegex(MiniAppError, 'invalid_request'):
            await self.service.screen(self.identity, 'files', {'search': '\x00'})
        with patch('file_service.catalog', side_effect=FileCatalogError('file_catalog_unavailable')):
            with self.assertRaisesRegex(MiniAppError, 'unavailable'):
                await self.service.screen(self.identity, 'files')

    async def test_extraction_source_edit_race_is_safe_api_stale(self):
        opaque, _, _ = self.add()
        _, version = await self.detail(opaque)
        async def edit_source(*args, **kwargs):
            storage.update_message_text(202, 1, 'Changed while reading')
            return {'status': 'ok', 'text': 'Late synthetic text'}
        with patch('document_reader.read_document', side_effect=edit_source):
            with self.assertRaisesRegex(MiniAppError, 'stale'):
                await self.action('file.read', {'id': opaque}, version)

    def legacy(self, number=1, *, key=None, sender=None, path=None, kind='document'):
        key=key or self.key
        archive=path or self.media / f'legacy-{number}.pdf'
        if path is None:
            archive.write_bytes(b'Synthetic historic bytes')
        storage.save_message(key.connection_id,key.chat_id,number,key.chat_id if sender is None else sender,
            'Synthetic',None,'Historic caption',kind,str(archive))
        return archive

    async def test_backfill_adds_only_matching_owner_connection_live_private_sources(self):
        valid=self.legacy()
        owner_sent=self.legacy(2,sender=self.owner)
        self.legacy(3,sender=909)  # Not the owner or exact interlocutor.
        self.legacy(4); storage.mark_deleted(self.key.chat_id,4)
        self.legacy(5,key=DialogKey(self.owner,'unregistered_connection',self.key.chat_id))
        self.legacy(6,key=DialogKey(self.owner,self.key.connection_id,404))
        self.legacy(7,kind='voice')  # Speech retention is a separate lane.
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO dialog_memory(owner_id,connection_id,chat_id) VALUES(?,?,?)',
                       (999,'other_owner',505))
            db.execute('INSERT INTO dialog_memory(owner_id,connection_id,chat_id) VALUES(?,?,?)',
                       (self.owner,'group_source',-100))
        self.legacy(8,key=DialogKey(999,'other_owner',505))
        self.legacy(9,key=SimpleNamespace(connection_id='group_source',chat_id=-100),sender=self.owner)
        index_existing_archives(self.owner,self.catalog)
        items=self.catalog.search(self.owner)
        self.assertCountEqual([item['filename'] for item in items],['Архив 2.pdf','Архив 1.pdf'])
        self.assertTrue(all(item['mime_type']=='application/octet-stream' for item in items))
        self.assertTrue(all(item['status']=='registered' for item in items))
        self.assertTrue(valid.exists() and owner_sent.exists())
        before=[i['asset_id'] for i in items]
        index_existing_archives(self.owner,self.catalog)
        self.assertEqual([i['asset_id'] for i in self.catalog.search(self.owner)],before)

    async def test_backfill_validates_owner_before_touching_candidate_file(self):
        archive=self.legacy()
        original=Path.lstat; touched=[]
        def observe(path,*args,**kwargs):
            touched.append(path)
            return original(path,*args,**kwargs)
        with patch.object(Path,'lstat',observe):
            for invalid in (None,True,999,-1): index_existing_archives(invalid,self.catalog)
        self.assertNotIn(archive,touched)
        self.assertEqual(self.catalog.search(self.owner),[])

    async def test_backfill_rejects_outside_nested_and_parent_traversal_before_file_stat(self):
        outside=Path(self.temp.name)/'outside.pdf'; outside.write_bytes(b'outside')
        nested=self.media/'nested'; nested.mkdir()
        nested_file=nested/'file.pdf'; nested_file.write_bytes(b'nested')
        self.legacy(1,path=outside)
        self.legacy(2,path=nested_file)
        self.legacy(3,path=self.media/'..'/'outside.pdf')
        self.legacy(4,path=self.media/'missing.pdf')
        original=Path.lstat; touched=[]
        def observe(path,*args,**kwargs):
            touched.append(path)
            return original(path,*args,**kwargs)
        with patch.object(Path,'lstat',observe):
            index_existing_archives(self.owner,self.catalog)
        self.assertNotIn(outside,touched); self.assertNotIn(nested_file,touched)
        self.assertEqual(self.catalog.search(self.owner),[])

    async def test_base_and_any_ancestor_symlink_or_windows_reparse_is_refused(self):
        archive=self.legacy()
        original=Path.lstat
        for component in (self.media,self.media.parent):
            for link_kind in ('symlink','reparse'):
                touched=[]
                def forged(path,*args,**kwargs):
                    touched.append(path)
                    info=original(path,*args,**kwargs)
                    if path==component:
                        return SimpleNamespace(st_mode=stat.S_IFLNK if link_kind=='symlink' else info.st_mode,
                            st_file_attributes=0x400 if link_kind=='reparse' else 0,
                            st_dev=info.st_dev,st_ino=info.st_ino)
                    return info
                with self.subTest(component=component.name,kind=link_kind),patch.object(Path,'lstat',forged):
                    index_existing_archives(self.owner,self.catalog)
                self.assertNotIn(archive,touched)
                self.assertEqual(self.catalog.search(self.owner),[])

    async def test_archive_leaf_symlink_reparse_hardlink_directory_and_sizes_refused(self):
        archive=self.legacy()
        original=Path.lstat
        changes=({'st_mode':stat.S_IFLNK},{'st_mode':stat.S_IFDIR},{'st_nlink':2},
                 {'st_file_attributes':0x400},{'st_size':0},{'st_size':20_000_001})
        for fields in changes:
            def forged(path,*args,**kwargs):
                info=original(path,*args,**kwargs)
                if path!=archive: return info
                values={key:getattr(info,key,0) for key in ('st_mode','st_nlink','st_size','st_dev','st_ino','st_file_attributes')}
                values.update(fields)
                return SimpleNamespace(**values)
            with self.subTest(fields=fields),patch.object(Path,'lstat',forged):
                index_existing_archives(self.owner,self.catalog)
            self.assertEqual(self.catalog.search(self.owner),[])

    async def test_ancestor_replaced_during_leaf_stat_prevents_metadata_registration(self):
        archive=self.legacy()
        original=Path.lstat; replaced=False
        def race(path,*args,**kwargs):
            nonlocal replaced
            info=original(path,*args,**kwargs)
            if path==archive: replaced=True
            if path==self.media.parent and replaced:
                return SimpleNamespace(st_mode=info.st_mode,st_file_attributes=0,
                    st_dev=info.st_dev,st_ino=info.st_ino+1)
            return info
        with patch.object(Path,'lstat',race):
            index_existing_archives(self.owner,self.catalog)
        self.assertTrue(replaced)
        self.assertEqual(self.catalog.search(self.owner),[])

    async def test_backfill_is_bounded_and_does_not_list_or_read_directory_contents(self):
        archive=self.media/'shared.pdf'; archive.write_bytes(b'file')
        for number in range(1,106): self.legacy(number,path=archive)
        with patch.object(Path,'iterdir',side_effect=AssertionError('No directory scan')), \
             patch.object(Path,'open',side_effect=AssertionError('No file bytes')):
            index_existing_archives(self.owner,self.catalog)
            with closing(self.connect()) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM file_catalog_assets').fetchone()[0],100)
            index_existing_archives(self.owner,self.catalog)
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM file_catalog_assets').fetchone()[0],105)

    async def test_short_truncated_extraction_marks_provider_payload_as_partial(self):
        opaque,_,asset=self.add()
        _,version=await self.detail(opaque)
        client=SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(
            return_value=completed_response('Синтетический разбор фрагмента.'))),close=AsyncMock())
        with patch('document_reader.read_document',AsyncMock(return_value={
                'status':'truncated','text':'Only the first page.'})), \
             patch('owner_api.create_client',return_value=client):
            result=await self.action('file.analyze',{'id':opaque,'question':'Что сказано?'},version)
        self.assertEqual(result['answer'],'Синтетический разбор фрагмента.')
        content=json.loads(client.responses.create.await_args.kwargs['input'][0]['content'])
        self.assertTrue(content['partial'])
        self.assertEqual(content['attachment_excerpt'],'Only the first page.')
        self.assertTrue(self.catalog.get(self.owner,asset)['truncated'])
        client.close.assert_awaited_once()

    async def scheduled_send(self, callback):
        """Inject the control change exactly after claim but before send starts."""
        opaque,_,_=self.add()
        _,version=await self.detail(opaque)
        pending=await self.pending(opaque,version)
        original=asyncio.wait_for
        async def schedule(coro,timeout):
            if timeout==35:
                callback()
            return await original(coro,timeout)
        with patch('file_service.asyncio.wait_for',side_effect=schedule):
            return await self.action('file.send',pending,version)

    async def test_global_disable_after_claim_before_scheduled_send_cancels(self):
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.scheduled_send(lambda: storage.set_setting('auto_reply_enabled','0'))
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(),['cancelled'])

    async def test_owner_revoke_after_claim_before_scheduled_send_cancels(self):
        with self.assertRaisesRegex(MiniAppError,'unauthorized'):
            await self.scheduled_send(self.change_owner)
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(),['cancelled'])

    async def test_dialogue_snapshot_change_after_claim_before_send_cancels(self):
        def changed():
            with closing(self.connect()) as db,db:
                db.execute('UPDATE dialog_memory SET excluded=1,revision=revision+1 '
                    'WHERE owner_id=? AND connection_id=? AND chat_id=?',
                    (self.owner,self.key.connection_id,self.key.chat_id))
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.scheduled_send(changed)
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(),['cancelled'])

    async def test_source_deleted_after_claim_before_scheduled_send_cancels(self):
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.scheduled_send(lambda: storage.mark_deleted(self.key.chat_id,1))
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(),['cancelled'])

    async def test_cancellation_before_send_starts_is_cancelled_not_uncertain(self):
        opaque,_,_=self.add()
        _,version=await self.detail(opaque)
        pending=await self.pending(opaque,version)
        original=asyncio.wait_for
        async def schedule(coro,timeout):
            if timeout==35:
                task=asyncio.create_task(coro); task.cancel()
                return await original(task,timeout)
            return await original(coro,timeout)
        with patch('file_service.asyncio.wait_for',side_effect=schedule),self.assertRaises(asyncio.CancelledError):
            await self.action('file.send',pending,version)
        self.application.bot.send_document.assert_not_awaited()
        self.assertEqual(self.delivery_states(),['cancelled'])

    async def test_cancellation_after_send_begins_is_uncertain_and_not_replayed(self):
        opaque,_,_=self.add()
        _,version=await self.detail(opaque)
        pending=await self.pending(opaque,version)
        started=asyncio.Event()
        async def send(**kwargs):
            started.set(); await asyncio.Event().wait()
        self.application.bot.send_document.side_effect=send
        task=asyncio.create_task(self.action('file.send',pending,version))
        await asyncio.wait_for(started.wait(),2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(self.delivery_states(),['uncertain'])
        with self.assertRaisesRegex(MiniAppError,'stale'):
            await self.action('file.send',pending,version)
        self.application.bot.send_document.assert_awaited_once()

    async def test_cached_source_edit_or_delete_during_parser_never_reaches_ai(self):
        for number,kind in enumerate(('edit','delete'),1):
            opaque,_,_=self.add(number)
            _,version=await self.detail(opaque)
            await self.action('file.read',{'id':opaque},version)
            _,version=await self.detail(opaque)
            async def changed(*args,**kwargs):
                if kind=='edit': storage.update_message_text(self.key.chat_id,number,'Edited during parsing')
                else: storage.mark_deleted(self.key.chat_id,number)
                return {'status':'ok','text':'Late revoked text'}
            with self.subTest(kind=kind),patch('document_reader.read_document',side_effect=changed), \
                 patch('owner_api.create_client') as provider:
                with self.assertRaisesRegex(MiniAppError,'stale'):
                    await self.action('file.analyze',{'id':opaque,'question':'Разбери'},version)
                provider.assert_not_called()

    async def test_cached_hash_substitution_after_refresh_never_reaches_ai(self):
        opaque,path,_=self.add()
        _,version=await self.detail(opaque)
        await self.action('file.read',{'id':opaque},version)
        path.write_bytes(b'X'*len(path.read_bytes()))
        _,version=await self.detail(opaque)
        with patch('owner_api.create_client') as provider:
            with self.assertRaisesRegex(MiniAppError,'stale'):
                await self.action('file.analyze',{'id':opaque,'question':'Разбери'},version)
            provider.assert_not_called()

    async def test_identical_concurrent_extraction_is_idempotent_before_analysis(self):
        opaque,path,asset=self.add()
        _,version=await self.detail(opaque)
        receipt=self.catalog.get(self.owner,asset)
        text=path.read_text()
        digest=hashlib.sha256(path.read_bytes()).hexdigest()
        async def parsed(*args,**kwargs):
            self.assertTrue(self.catalog.set_extraction(self.owner,asset,{
                'text':text,'source_revision':receipt['source_revision'],'truncated':False},digest))
            return {'status':'ok','text':text}
        client=SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(
            return_value=completed_response('Синтетический результат.'))),close=AsyncMock())
        with patch('document_reader.read_document',side_effect=parsed), \
             patch('owner_api.create_client',return_value=client):
            result=await self.action('file.analyze',{'id':opaque,'question':'Разбери'},version)
        self.assertEqual(result['answer'],'Синтетический результат.')
        client.responses.create.assert_awaited_once()

    async def test_analyze_rechecks_source_before_creating_client_and_immediately_before_call(self):
        for late in (False,True):
            client=SimpleNamespace(responses=SimpleNamespace(create=AsyncMock()),close=AsyncMock())
            checks=iter((True,False) if late else (False,))
            with self.subTest(late=late),patch('owner_api.create_client',return_value=client) as create:
                with self.assertRaisesRegex(MiniAppError,'stale'):
                    await self.service.analyze_file_text(self.identity,{'filename':'Synthetic.txt'},
                        'Revoked text','Разбери',source_current=lambda: next(checks))
                client.responses.create.assert_not_awaited()
                if late:
                    create.assert_called_once(); client.close.assert_awaited_once()
                else: create.assert_not_called()


if __name__ == '__main__':
    unittest.main()
