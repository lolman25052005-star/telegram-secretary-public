"""Temporary SQLite/files only. No config, private archive, Telegram or network."""
from contextlib import closing, redirect_stdout
import io
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import storage
import text_archive as archive


class TextArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name).resolve()
        self.data.chmod(0o700)
        self.media = self.data / 'media'
        self.media.mkdir(mode=0o700)
        self.database = self.data / 'synthetic.db'
        storage.initialize_storage(self.database)
        self.connect = lambda: sqlite3.connect(self.database, timeout=2)
        self.snapshot = SimpleNamespace(
            key=SimpleNamespace(owner_id=101, connection_id='synthetic-connection', chat_id=202),
            revision=1, global_revision=1, label='Синтетический диалог', summary='Краткая память',
            initial=(), recent=(SimpleNamespace(sequence=1, message_id=1, role='human',
                                                text='Синтетический текст', voice=False),))
        for name in ('socket.socket.connect', 'socket.create_connection'):
            block = patch(name, side_effect=AssertionError('Offline only'))
            block.start(); self.addCleanup(block.stop)

    def add_voice(self, number=1, *, connection='synthetic-connection', chat=202, transcript=None):
        path = self.media / f'{chat}_{number}.ogg'
        path.write_bytes(b'SYNTHETIC-VOICE'); path.chmod(0o600)
        self.add_message(number, connection=connection, chat=chat, kind='voice', path=str(path))
        if transcript is not None:
            with closing(self.connect()) as db, db:
                db.execute('INSERT INTO voice_transcripts VALUES (?,?,?,?,?,?)',
                           (connection, chat, number, transcript, 1.0, '2026-09-12T00:00:00+00:00'))
        return path

    def add_message(self, number, *, connection='synthetic-connection', chat=202,
                    text='', original=None, kind=None, path=None, deleted=0):
        with closing(self.connect()) as db, db:
            db.execute('''INSERT INTO messages (business_connection_id,chat_id,message_id,
                sender_id,original_text,current_text,media_type,media_path,received_at,deleted)
                VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (connection, chat, number, 303, text if original is None else original,
                 text, kind, path, '2026-09-12T00:00:00+00:00', deleted))

    def register(self, number=1, now=10):
        return archive.register_new_voice_archive('synthetic-connection', 202, number,
                                                 connect=self.connect, media_dir=self.media, now=now)

    def discard(self, number=1, connect=None):
        return archive.discard_transcribed_voice('synthetic-connection', 202, number,
            connect=connect or self.connect, media_dir=self.media)

    def path_in_db(self, number=1):
        with closing(self.connect()) as db:
            return db.execute('SELECT media_path FROM messages WHERE chat_id=202 AND message_id=?',
                              (number,)).fetchone()[0]

    def simulated_unlink(self):
        # Test SQL lifecycle on Windows too. Real nofollow/dir_fd has its own test.
        return patch.object(archive, '_unlink_verified', side_effect=lambda path, *_: path.unlink())

    def test_untracked_historical_voice_is_never_discarded(self):
        path = self.add_voice(transcript='Полная расшифровка')
        self.assertEqual(self.discard(), 'not_tracked')
        self.assertTrue(path.exists())

    def test_new_marker_and_success_delete_preserve_full_transcript_and_origin(self):
        text = 'Голосовой текст ' * 700
        path = self.add_voice(transcript=text)
        self.assertEqual(self.register(), 'registered')
        self.assertEqual(self.register(now=999), 'already_registered')
        with self.simulated_unlink():
            self.assertEqual(self.discard(), 'discarded')
        self.assertFalse(path.exists()); self.assertIsNone(self.path_in_db())
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT transcript FROM voice_transcripts').fetchone()[0], text)
            self.assertEqual(db.execute('SELECT media_type FROM messages').fetchone()[0], 'voice')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM voice_archive_retention').fetchone()[0], 0)
        self.assertEqual(self.discard(), 'not_tracked')

    def test_missing_empty_foreign_or_invalid_transcript_cannot_delete(self):
        for number, text in enumerate((None, '', '  ', '\ud800'), 1):
            path = self.add_voice(number, transcript=None if text == '\ud800' else text)
            if text == '\ud800':
                with closing(self.connect()) as db, db:
                    db.execute('''INSERT INTO voice_transcripts VALUES
                        ('synthetic-connection',202,4,CAST(X'80' AS TEXT),1,'now')''')
            self.assertEqual(self.register(number), 'registered')
            with self.simulated_unlink() as unlink:
                self.assertEqual(self.discard(number), 'retention_unavailable')
                unlink.assert_not_called()
            self.assertTrue(path.exists())
        with closing(self.connect()) as db, db:
            db.execute('INSERT INTO voice_transcripts VALUES (?,?,?,?,?,?)',
                       ('other', 202, 1, 'FOREIGN', 1, 'now'))
        self.assertEqual(self.discard(1), 'retention_unavailable')

    def test_wrong_message_connection_or_path_does_not_touch_files(self):
        path = self.add_voice(transcript='Текст')
        self.assertEqual(self.register(), 'registered')
        for field, value in [('business_connection_id', 'other'), ('media_type', 'document'),
                             ('media_path', str(self.media / '202_2.ogg'))]:
            with closing(self.connect()) as db, db:
                original = db.execute(f'SELECT {field} FROM messages WHERE message_id=1').fetchone()[0]
                db.execute(f'UPDATE messages SET {field}=? WHERE message_id=1', (value,))
            with self.simulated_unlink() as unlink:
                self.assertIn(self.discard(), ('retention_unavailable', 'not_tracked'))
                unlink.assert_not_called()
            self.assertTrue(path.exists())
            with closing(self.connect()) as db, db:
                db.execute(f'UPDATE messages SET {field}=? WHERE message_id=1', (original,))

    def test_replaced_file_or_hardlink_refused_before_unlink(self):
        path = self.add_voice(transcript='Текст'); self.register()
        replacement = self.media / 'replacement'
        replacement.write_bytes(b'ANOTHER'); replacement.chmod(0o600)
        os.replace(replacement, path)
        with self.simulated_unlink() as unlink:
            self.assertEqual(self.discard(), 'retention_unavailable'); unlink.assert_not_called()
        path2 = self.add_voice(2, transcript='Текст'); self.register(2)
        os.link(path2, self.media / 'other-link')
        with self.simulated_unlink() as unlink:
            self.assertEqual(self.discard(2), 'retention_unavailable'); unlink.assert_not_called()
        self.assertTrue(path.exists()); self.assertTrue(path2.exists())

    def test_symlink_and_outside_or_nested_path_registration_refused(self):
        path = self.add_voice()
        outside = self.data / '202_1.ogg'; outside.write_bytes(b'KEEP'); outside.chmod(0o600)
        nested = self.media / 'nested'; nested.mkdir(mode=0o700)
        nested_path = nested / path.name; nested_path.write_bytes(b'KEEP'); nested_path.chmod(0o600)
        for raw in (str(outside), str(nested_path), str(self.media / '..' / path.name), str(path)+'.part'):
            with closing(self.connect()) as db, db:
                db.execute('UPDATE messages SET media_path=?', (raw,))
            self.assertEqual(self.register(), 'retention_unavailable')
        self.assertEqual(outside.read_bytes(), b'KEEP'); self.assertTrue(path.exists())

    def test_expiry_only_new_markers_bounded_and_no_fake_transcription(self):
        historical = self.add_voice(100)
        for number in range(1, 10):
            self.add_voice(number); self.assertEqual(self.register(number), 'registered')
        with self.simulated_unlink():
            result = archive.prune_expired_voice_archives(connect=self.connect, media_dir=self.media,
                                                        now=10 + archive.VOICE_RETENTION_SECONDS)
        self.assertEqual(result, {'status': 'complete', 'discarded': 8, 'unavailable': 0})
        self.assertTrue(historical.exists())
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM voice_transcripts').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM voice_archive_retention').fetchone()[0], 1)
        self.assertEqual(archive.prune_expired_voice_archives(connect=self.connect, media_dir=self.media,
                         now=0)['discarded'], 0)

    def test_unavailable_marker_does_not_starve_other_expired_files(self):
        first = self.add_voice(1); second = self.add_voice(2)
        self.register(1); self.register(2)
        first.unlink()
        now = 10 + archive.VOICE_RETENTION_SECONDS
        self.assertEqual(archive.prune_expired_voice_archives(connect=self.connect,media_dir=self.media,
                         now=now,limit=1)['unavailable'], 1)
        with self.simulated_unlink():
            self.assertEqual(archive.prune_expired_voice_archives(connect=self.connect,media_dir=self.media,
                             now=now+1,limit=1)['discarded'], 1)
        self.assertFalse(second.exists())

    def test_unlink_failure_retains_marker_and_db_path(self):
        path = self.add_voice(transcript='Текст'); self.register()
        with patch.object(archive, '_unlink_verified', side_effect=OSError('PRIVATE detail')):
            with redirect_stdout(io.StringIO()) as logs:
                self.assertEqual(self.discard(), 'retention_unavailable')
        self.assertEqual(logs.getvalue(), '')
        self.assertEqual(self.path_in_db(), str(path)); self.assertTrue(path.exists())

    def test_commit_failure_reports_uncertain_file_removal_without_false_success(self):
        path = self.add_voice(transcript='Текст'); self.register()
        class FailCommit(sqlite3.Connection):
            def commit(self):
                raise sqlite3.OperationalError('PRIVATE')
        connect = lambda: sqlite3.connect(self.database, factory=FailCommit)
        with self.simulated_unlink():
            self.assertEqual(self.discard(connect=connect), 'retention_unavailable')
        self.assertFalse(path.exists()); self.assertEqual(self.path_in_db(), str(path))
        with closing(self.connect()) as db:
            self.assertEqual(db.execute('SELECT transcript FROM voice_transcripts').fetchone()[0], 'Текст')

    def test_invalid_identity_and_autocommit_refuse_before_changes(self):
        factory = Mock(side_effect=AssertionError('must not open'))
        self.assertEqual(archive.register_new_voice_archive('x',True,1,connect=factory,
                         media_dir=self.media,now=0),'retention_unavailable')
        factory.assert_not_called()
        if hasattr(sqlite3, 'LEGACY_TRANSACTION_CONTROL'):
            self.add_voice()
            connect = lambda: sqlite3.connect(self.database, autocommit=True)
            self.assertEqual(archive.register_new_voice_archive('synthetic-connection',202,1,
                             connect=connect,media_dir=self.media,now=0),'retention_unavailable')

    def test_actual_descriptor_unlink_or_conservative_platform_refusal(self):
        path = self.add_voice(transcript='Текст'); self.register()
        supported = os.open in os.supports_dir_fd and os.stat in os.supports_dir_fd and os.unlink in os.supports_dir_fd
        self.assertEqual(self.discard(), 'discarded' if supported else 'retention_unavailable')
        self.assertEqual(path.exists(), not supported)

    def export(self, **kwargs):
        return archive.build_dialog_export(self.snapshot, data_dir=self.data,
            owner_guard=kwargs.pop('owner_guard', lambda: True), connect=self.connect, **kwargs)

    def test_export_accepts_real_100_entry_memory_after_summary_without_cross_dialogue_data(self):
        import dialog_memory
        with patch.object(dialog_memory, 'storage', storage), patch.object(storage, 'DB_PATH', self.database):
            storage.set_setting('owner_user_id', '101')
            store = dialog_memory.DialogStore()
            key = dialog_memory.DialogKey(101, 'synthetic-connection', 202)
            store.ensure_dialog(key, 'Синтетический диалог')
            for number in range(1, 101):
                role = ('human', 'owner', 'assistant')[number % 3]
                self.assertTrue(store.remember(key, number, role, f'MEMORY-{number:03d}', voice=number % 7 == 0))
            self.assertTrue(store.commit_summary(store.snapshot(key), 'Справка после ста записей.'))
            self.assertEqual(store.snapshot(key).recent, ())
            self.snapshot = store.export_snapshot(key)
            self.assertEqual(len(self.snapshot.recent), 100)
            self.add_message(500, text='ARCHIVE-ONLY-FACT')
            self.add_message(501, connection='foreign-connection', text='FOREIGN-CONNECTION-FACT')
            self.add_message(500, chat=303, text='FOREIGN-CHAT-FACT')
            exported = self.export(owner_guard=lambda: store.is_current(self.snapshot))
        with exported.open_verified() as source:
            data = source.read()
        body = data.decode('utf-8')
        for number in range(1, 101):
            self.assertEqual(body.count(f'MEMORY-{number:03d}\n'), 1)
        self.assertIn('Справка после ста записей.', body)
        self.assertIn('ARCHIVE-ONLY-FACT', body)
        self.assertNotIn('FOREIGN-CONNECTION-FACT', body)
        self.assertNotIn('FOREIGN-CHAT-FACT', body)
        self.assertIn('голосовое, расшифровка', body)
        self.assertEqual(exported.byte_count, len(data))
        self.assertLessEqual(len(data), 1024 * 1024)
        self.assertFalse(list(exported.path.parent.glob('*.part')))

    def test_export_rejects_101_memory_entries_before_creating_output(self):
        self.snapshot.recent = tuple(SimpleNamespace(sequence=number, message_id=number,
            role='human', text=f'SYNTHETIC-{number}', voice=False) for number in range(1, 102))
        with self.assertRaises(archive.TextArchiveRejected):
            self.export()
        self.assertFalse((self.data / 'text_exports').exists())

    def test_export_preserves_text_edits_deleted_and_voice_transcript_with_identity_isolation(self):
        self.add_message(1, text='Новый полный текст', original='Исходный текст', deleted=1)
        self.add_voice(2, transcript='Полная расшифровка ' * 400)
        self.add_message(1, chat=909, text='FOREIGN-CHAT')
        self.add_message(3, connection='foreign-connection', text='FOREIGN-CONNECTION')
        export = self.export()
        with export.open_verified() as source:
            text = source.read().decode('utf-8')
        for expected in ('Исходный текст','Новый полный текст','удалено в Telegram',
                         'голосовое','Полная расшифровка ' * 400,'Краткая память'):
            self.assertIn(expected, text)
        self.assertNotIn('FOREIGN', text)
        self.assertRegex(export.path.name, r'^dialog-[0-9a-f]{32}\.txt$')
        self.assertTrue(export.path.exists())
        self.assertEqual(export.byte_count, export.path.stat().st_size)
        self.assertFalse(list(export.path.parent.glob('*.part')))

    def test_export_empty_missing_transcript_is_explicit_and_persistent(self):
        self.add_voice()
        export = self.export()
        with export.open_verified() as source:
            self.assertIn('расшифровка не сохранена', source.read().decode())
        self.assertTrue(export.path.exists())

    def test_export_utf8_total_bound_rejects_without_partial_output(self):
        for number in range(1, 90):
            self.add_message(number, text='Ж' * 8000)
        with self.assertRaisesRegex(archive.TextArchiveRejected, 'text_export_too_large'):
            self.export()
        self.assertFalse((self.data / 'text_exports').exists())

    def test_export_oversized_single_row_and_row_count_refuse(self):
        self.add_message(1, text='x' * 65537)
        with self.assertRaisesRegex(archive.TextArchiveRejected, 'text_export_too_large'):
            self.export()
        with closing(self.connect()) as db, db:
            db.execute('DELETE FROM messages')
            db.executemany('''INSERT INTO messages(business_connection_id,chat_id,message_id,
                original_text,current_text,received_at) VALUES (?,?,?,?,?,?)''',
                [('synthetic-connection',202,n,'','','now') for n in range(1,2002)])
        with self.assertRaisesRegex(archive.TextArchiveRejected, 'text_export_too_large'):
            self.export()

    def test_invalid_unicode_or_owner_guard_refuses_before_io(self):
        self.snapshot.summary = '\ud800'
        with self.assertRaises(archive.TextArchiveRejected): self.export()
        self.snapshot.summary = 'okay'
        with self.assertRaises(archive.TextArchiveRejected): self.export(owner_guard=lambda: False)
        self.assertFalse((self.data / 'text_exports').exists())

    def test_cancel_before_publish_and_fdopen_failure_clean_only_partial(self):
        guard = Mock(side_effect=[True, True, False])
        # No archive rows: calls before rendering, before mkdir, before publication.
        with self.assertRaises(archive.TextArchiveRejected): self.export(owner_guard=guard)
        self.assertEqual(list((self.data/'text_exports').iterdir()), [])
        with patch.object(archive.os, 'fdopen', side_effect=OSError('PRIVATE')):
            with self.assertRaises(archive.TextArchiveRejected): self.export()
        self.assertEqual(list((self.data/'text_exports').iterdir()), [])

    def test_atomic_collision_and_open_replacement_never_overwrite_or_read_changed_file(self):
        fixed = SimpleNamespace(hex='a'*32)
        with patch.object(archive.uuid, 'uuid4', return_value=fixed):
            export = self.export(); original = export.path.read_bytes()
            with self.assertRaises(archive.TextArchiveRejected): self.export()
        self.assertEqual(export.path.read_bytes(), original)
        export.path.write_bytes(b'PRIVATE REPLACEMENT')
        with self.assertRaises(archive.TextArchiveRejected):
            with export.open_verified(): pass

    def test_export_unknown_file_or_hardlink_refuses_and_repeated_exports_are_bounded(self):
        export = self.export()
        os.link(export.path, export.path.parent/'other-link')
        with self.assertRaises(archive.TextArchiveRejected): self.export()
        with self.assertRaises(archive.TextArchiveRejected):
            with export.open_verified(): pass
        (export.path.parent/'other-link').unlink()
        with patch.object(archive, 'MAX_EXPORT_FILES', 2):
            self.export()
            with self.assertRaises(archive.TextArchiveRejected): self.export()

    def test_export_symlink_directory_refused(self):
        outside = self.data / 'outside'; outside.mkdir()
        link = self.data / 'text_exports'
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest('Host does not permit directory symlink creation')
        with self.assertRaises(archive.TextArchiveRejected): self.export()
        self.assertEqual(list(outside.iterdir()), [])

    def test_parallel_export_refuses_without_queue_or_file_creation(self):
        archive._export_lock.acquire()
        try:
            with self.assertRaises(archive.TextArchiveRejected): self.export()
            self.assertFalse((self.data/'text_exports').exists())
        finally:
            archive._export_lock.release()
        self.assertTrue(self.export().path.exists())

    def test_container_style_data755_gets_private_export_directory_and_files(self):
        self.data.chmod(0o755)
        export = self.export()
        if hasattr(os, 'getuid'):
            self.assertEqual(export.path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(export.path.stat().st_mode & 0o777, 0o600)
            self.data.chmod(0o777)
            with self.assertRaises(archive.TextArchiveRejected): self.export()
            self.data.chmod(0o755)


if __name__ == '__main__':
    unittest.main()
