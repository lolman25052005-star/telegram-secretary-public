"""Synthetic file metadata and byte bodies; never request a Telegram file."""
import asyncio
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telegram import File
from telegram.constants import FileSizeLimit
import media_archive as archive


class FakeFile:
    def __init__(self, body=b'data', *, size=4, unique='synthetic-unique', failure=False):
        self.file_id = 'synthetic-file'
        self.file_unique_id = unique
        self.file_size = size
        self.body = body
        self.failure = failure
        self.download_to_memory = AsyncMock(side_effect=self.memory)
        self.download_to_drive = AsyncMock(side_effect=self.drive)

    async def memory(self, out, **kwargs):
        out.write(self.body)
        if self.failure:
            raise ValueError('PRIVATE-TRANSPORT-ERROR')

    async def drive(self, custom_path, **kwargs):
        Path(custom_path).write_bytes(self.body)
        if self.failure:
            raise ValueError('PRIVATE-TRANSPORT-ERROR')


def message(kind='voice', *, size=4, filename=None, chat=202, number=1, file_id='synthetic-file'):
    entity = SimpleNamespace(file_id=file_id, file_unique_id='synthetic-unique', file_size=size, file_name=filename)
    value = SimpleNamespace(chat=SimpleNamespace(id=chat), message_id=number,
                            **{name: None for name in ('voice','video_note','photo','video','audio','document')})
    setattr(value, kind, (entity,) if kind == 'photo' else entity)
    return value


class MediaIntakeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.media = self.base / 'media'
        self.patch = patch.object(archive, 'MEDIA_DIR', self.media)
        self.patch.start(); self.addCleanup(self.patch.stop)
        self.disk = patch.object(archive.shutil, 'disk_usage',
                                 return_value=SimpleNamespace(free=64 * 1024**3))
        self.disk.start(); self.addCleanup(self.disk.stop)
        self.remote = FakeFile()
        self.bot = SimpleNamespace(get_file=AsyncMock(return_value=self.remote))
        self.context = SimpleNamespace(bot=self.bot)

    async def asyncTearDown(self):
        self.assertEqual(archive._RESERVED_BYTES, {})

    async def test_total_quota_preserves_existing_files_and_refuses_before_download(self):
        self.media.mkdir()
        existing = self.media / 'saved.bin'; existing.write_bytes(b'preserve')
        with patch.object(archive, 'ARCHIVE_MAX_BYTES', 10):
            self.assertEqual(await archive.archive_media(message('document'), self.context), ('document', None))
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual(list(self.media.iterdir()), [existing])
        self.assertEqual(existing.read_bytes(), b'preserve')

    async def test_free_space_reserve_blocks_each_media_type_without_deleting(self):
        self.disk.stop()
        with patch.object(archive.shutil, 'disk_usage',
                          return_value=SimpleNamespace(free=archive.ARCHIVE_MIN_FREE_BYTES + 3)):
            for kind in ('voice', 'video_note', 'photo', 'video', 'audio', 'document'):
                self.assertEqual(await archive.archive_media(message(kind), self.context), (kind, None))
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_unknown_size_reserves_full_allowed_file_size(self):
        self.remote.file_size = None
        with patch.object(archive, 'ARCHIVE_MAX_BYTES', archive.MEDIA_MAX_BYTES - 1):
            self.assertEqual(await archive.archive_media(message('document', size=None), self.context), ('document', None))
        self.remote.download_to_memory.assert_not_awaited()

    async def test_concurrent_downloads_cannot_overbook_quota_and_cancel_releases(self):
        started = asyncio.Event()
        async def pending(writer, **kwargs):
            started.set()
            await asyncio.Event().wait()
        self.remote.download_to_memory.side_effect = pending
        with patch.object(archive, 'ARCHIVE_MAX_BYTES', 7):
            first = asyncio.create_task(archive.archive_media(message('document'), self.context))
            await asyncio.wait_for(started.wait(), 3)
            try:
                self.assertEqual(await archive.archive_media(message('document', number=2), self.context), ('document', None))
                self.assertEqual(self.remote.download_to_memory.await_count, 1)
            finally:
                first.cancel()
                with self.assertRaises(asyncio.CancelledError): await first
            self.remote.download_to_memory.side_effect = self.remote.memory
            kind, path = await archive.archive_media(message('document', number=3), self.context)
            self.assertEqual(kind, 'document')
            self.assertEqual(Path(path).read_bytes(), b'data')

    async def test_bounded_inventory_and_unsafe_existing_entries_fail_closed(self):
        self.media.mkdir()
        (self.media / 'one.bin').write_bytes(b'1')
        (self.media / 'two.bin').write_bytes(b'2')
        with patch.object(archive, 'ARCHIVE_MAX_FILES', 2):
            self.assertEqual(await archive.archive_media(message('document'), self.context), ('document', None))
        (self.media / 'nested').mkdir()
        self.assertEqual(await archive.archive_media(message('document'), self.context), ('document', None))
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual((self.media / 'one.bin').read_bytes(), b'1')

    async def test_unknown_disk_state_fails_closed_without_raw_error_in_logs(self):
        with patch.object(archive.shutil, 'disk_usage', side_effect=OSError('PRIVATE-DISK-ERROR')):
            with redirect_stdout(io.StringIO()) as logs:
                self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertNotIn('PRIVATE', logs.getvalue())
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_existing_hard_link_refuses_intake_without_touching_either_name(self):
        self.media.mkdir()
        outside = self.base / 'outside.bin'; outside.write_bytes(b'KEEP')
        linked = self.media / 'linked.bin'; os.link(outside, linked)
        self.assertEqual(await archive.archive_media(message('document'), self.context), ('document', None))
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual(outside.read_bytes(), b'KEEP')
        self.assertEqual(linked.read_bytes(), b'KEEP')

    async def test_oversized_voice_rejected_before_get_file_or_directory(self):
        result = await archive.archive_media(message(size=8*1024*1024+1), self.context)
        self.assertEqual(result, ('voice', None))
        self.bot.get_file.assert_not_awaited()
        self.assertFalse(self.media.exists())

    async def test_video_uses_speech_archive_limit_and_requires_declared_size_before_io(self):
        for size in (None,8*1024*1024+1):
            self.assertEqual(await archive.archive_media(message(kind='video',size=size),self.context),('video',None))
        self.bot.get_file.assert_not_awaited()
        self.assertFalse(self.media.exists())

    async def test_invalid_or_missing_voice_metadata_and_ids_refuse_before_io(self):
        for changes in ({'size': None}, {'size': True}, {'size': -1}, {'size': '4'}, {'size': 0},
                        {'chat': '../outside'}, {'number': True}, {'number': 0}, {'file_id': 'bad\x00id'},
                        {'file_id': ''}, {'file_id': 'x' * 513}):
            with self.subTest(changes=changes):
                self.assertEqual(await archive.archive_media(message(**changes), self.context), ('voice', None))
        self.bot.get_file.assert_not_awaited()
        self.assertFalse(self.media.exists())

    async def test_get_file_size_and_unique_identity_checked_before_directory(self):
        for size, unique in ((8*1024*1024+1, 'synthetic-unique'), (5, 'synthetic-unique'),
                             (True, 'synthetic-unique'), (4, 'wrong-unique')):
            with self.subTest(size=size, unique=unique):
                self.remote = FakeFile(size=size, unique=unique)
                self.bot.get_file.return_value = self.remote
                self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
                self.remote.download_to_memory.assert_not_awaited()
                self.assertFalse(self.media.exists())

    async def test_actual_body_beyond_declared_never_published(self):
        self.remote.body = b'12345'
        self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_short_and_empty_body_never_published(self):
        for body in (b'', b'abc'):
            self.remote.body = body
            self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
            self.assertEqual(list(self.media.iterdir()), [])

    async def test_partial_download_failure_removes_temp_and_final(self):
        self.remote = FakeFile(body=b'ab', failure=True)
        self.bot.get_file.return_value = self.remote
        with redirect_stdout(io.StringIO()) as logs:
            self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(list(self.media.iterdir()), [])
        self.assertNotIn('PRIVATE', logs.getvalue())

    async def test_existing_archive_never_overwritten(self):
        self.media.mkdir(); target = self.media / '202_1.ogg'; target.write_bytes(b'KEEP')
        await archive.archive_media(message(), self.context)
        self.assertEqual(target.read_bytes(), b'KEEP')
        self.assertEqual(list(self.media.iterdir()), [target])

    async def test_success_exact_file_all_media_types_and_safe_document_suffix(self):
        for number, (kind, suffix) in enumerate((('voice','.ogg'), ('video_note','.mp4'), ('photo','.jpg'),
                                                ('video','.mp4'), ('audio','.mp3'), ('document','.pdf')), 1):
            with self.subTest(kind=kind):
                selected, name = await archive.archive_media(message(kind, filename='../../user.pdf', number=number), self.context)
                self.assertEqual(selected, kind)
                path = Path(name)
                self.assertEqual(path.parent, self.media)
                self.assertEqual(path.name, f'202_{number}{suffix}')
                self.assertEqual(path.read_bytes(), b'data')
                self.assertEqual(path.stat().st_nlink, 1)
        kind, name = await archive.archive_media(message('document', filename='x.bad:stream', number=7), self.context)
        self.assertEqual(Path(name).suffix, '.bin')
        self.assertFalse(list(self.media.glob('*.part')))

    async def test_nonvoice_optional_sizes_preserved_and_official_ceiling_enforced(self):
        self.assertEqual(archive.MEDIA_MAX_BYTES, int(FileSizeLimit.FILESIZE_DOWNLOAD))
        self.remote.file_size = None
        kind, name = await archive.archive_media(message('document', size=None), self.context)
        self.assertEqual(kind, 'document'); self.assertEqual(Path(name).read_bytes(), b'data')
        self.bot.get_file.reset_mock()
        self.assertEqual(await archive.archive_media(message('document', size=20_000_001, number=2), self.context), ('document', None))
        self.bot.get_file.assert_not_awaited()

    async def test_cancel_during_download_closes_writer_and_removes_partial(self):
        started = asyncio.Event(); pending = asyncio.Event()
        async def download(writer, **kwargs):
            writer.write(b'ab'); started.set(); await pending.wait()
        self.remote.download_to_memory.side_effect = download
        task = asyncio.create_task(archive.archive_media(message(), self.context))
        await asyncio.wait_for(started.wait(), 5)
        self.assertFalse((self.media / '202_1.ogg').exists())
        self.assertEqual(len(list(self.media.iterdir())), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_timeout_during_download_cleans_partial_without_retry(self):
        started = asyncio.Event()
        async def download(writer, **kwargs):
            writer.write(b'a')
            started.set()
            await asyncio.Event().wait()
        self.remote.download_to_memory.side_effect = download
        # Zero schedules the real asyncio.timeout cancellation at the first
        # blocking await; it is deterministic and does not rely on disk speed.
        with patch.object(archive, 'ARCHIVE_TIMEOUT_SECONDS', 0):
            result = await asyncio.wait_for(archive.archive_media(message(), self.context), 5)
        self.assertTrue(started.is_set())
        self.assertEqual(result, ('voice', None))
        self.remote.download_to_memory.assert_awaited_once()
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_failed_publication_cleans_temporary_without_touching_existing_file(self):
        with patch.object(archive.os, 'link', side_effect=OSError('PRIVATE-LINK-ERROR')):
            self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_parent_file_or_dotdot_archive_path_refused(self):
        obstruction = self.base / 'obstruction'; obstruction.write_bytes(b'KEEP')
        for target in (obstruction / 'media', self.base / '..' / 'escape'):
            with self.subTest(target=target), patch.object(archive, 'MEDIA_DIR', target):
                self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(obstruction.read_bytes(), b'KEEP')
        self.assertFalse(self.media.exists())

    async def test_directory_redirect_refused_before_download_or_creation_outside(self):
        outside = self.base / 'other'; outside.mkdir()
        sentinel = outside / 'sentinel'; sentinel.write_bytes(b'KEEP')
        link = self.base / 'redirect'
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)
            self.addCleanup(link.unlink)
        with patch.object(archive, 'MEDIA_DIR', link / 'media'):
            self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.remote.download_to_memory.assert_not_awaited()
        self.assertEqual(list(outside.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b'KEEP')

    async def test_fdopen_failure_closes_descriptor_and_cleans_temporary(self):
        descriptors = []
        create = archive.tempfile.mkstemp
        def capture(*args, **kwargs):
            value = create(*args, **kwargs); descriptors.append(value[0]); return value
        with patch.object(archive.tempfile, 'mkstemp', side_effect=capture), \
             patch.object(archive.os, 'fdopen', side_effect=OSError('synthetic file failure')):
            self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(len(descriptors), 1)
        with self.assertRaises(OSError): os.fstat(descriptors[0])
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_real_ptb_download_contract_passes_bytes_through_bounded_writer(self):
        remote = File('synthetic-file', 'synthetic-unique', file_size=4, file_path='https://example.invalid/synthetic')
        request = SimpleNamespace(retrieve=AsyncMock(return_value=b'data'))
        remote.set_bot(SimpleNamespace(request=request))
        self.bot.get_file.return_value = remote
        kind, path = await archive.archive_media(message(), self.context)
        self.assertEqual(kind, 'voice'); self.assertEqual(Path(path).read_bytes(), b'data')
        self.assertEqual(request.retrieve.await_args.kwargs['read_timeout'], 20)
        Path(path).unlink()
        request.retrieve.return_value = b'12345'
        self.assertEqual(await archive.archive_media(message(), self.context), ('voice', None))
        self.assertEqual(list(self.media.iterdir()), [])

    async def test_bounded_writer_counts_chunks_and_rejects_before_target_write(self):
        target = io.BytesIO()
        with archive.LimitedWriter(target, 4) as writer:
            self.assertEqual(writer.write(b'ab'), 2)
            self.assertEqual(writer.write(b'cd'), 2)
            with self.assertRaises(archive.MediaRejected): writer.write(b'e')
            self.assertEqual(target.getvalue(), b'abcd')


if __name__ == '__main__':
    unittest.main()
