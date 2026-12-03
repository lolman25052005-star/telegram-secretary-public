"""Additive migration and durable claim tests, using synthetic temporary SQLite."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import storage


class BusinessStorageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(storage, "DB_PATH", Path(self.temp.name) / "synthetic.db")
        patcher.start()
        self.addCleanup(patcher.stop)
        storage.initialize_storage()

    def save(self, text="Synthetic original"):
        return storage.save_message("connection-a", 202, 1, 202, "Synthetic", None,
                                    text, None, None)

    def test_claim_is_atomic_between_connections_and_survives_reinitialization(self):
        barrier = threading.Barrier(2)
        def claim():
            barrier.wait(timeout=2)
            return storage.claim_business_event("synthetic-event")
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: claim(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        storage.initialize_storage()
        self.assertFalse(storage.claim_business_event("synthetic-event"))

    def test_upgrade_recreates_only_new_tables_without_touching_archive_or_owner(self):
        storage.set_setting("owner_user_id", 101)
        self.assertTrue(self.save())
        storage.update_message_text(202, 1, "Synthetic edit")
        with closing(sqlite3.connect(storage.DB_PATH)) as database, database:
            database.execute("DROP TABLE business_events")
            database.execute("DROP TABLE owner_activity")
        storage.initialize_storage()
        storage.initialize_storage()
        row = storage.get_message(202, 1)
        self.assertEqual(row["original_text"], "Synthetic original")
        self.assertEqual(row["current_text"], "Synthetic edit")
        self.assertEqual(storage.get_setting("owner_user_id"), "101")
        self.assertTrue(storage.claim_business_event("new-synthetic-event"))
        self.assertFalse(self.save("Must not overwrite the archive"))

    def test_owner_pause_is_conversation_scoped_and_never_shortened(self):
        self.assertEqual(storage.owner_activity_until("connection-a", 202), 0)
        storage.record_owner_activity("connection-a", 202, 1000)
        storage.record_owner_activity("connection-a", 202, 900)
        storage.record_owner_activity("connection-a", 202, 1100)
        self.assertEqual(storage.owner_activity_until("connection-a", 202), 1100)
        self.assertEqual(storage.owner_activity_until("connection-a", 303), 0)
        self.assertEqual(storage.owner_activity_until("connection-b", 202), 0)

    def test_owner_event_and_pause_are_atomic_and_duplicate_does_not_extend_pause(self):
        self.assertTrue(storage.claim_owner_activity("owner-event", "connection-a", 202, 1000))
        self.assertFalse(storage.claim_owner_activity("owner-event", "connection-a", 202, 2000))
        self.assertEqual(storage.owner_activity_until("connection-a", 202), 1000)
        # Force the pause write to fail after the claim insert. Both must roll back.
        with closing(sqlite3.connect(storage.DB_PATH)) as database, database:
            database.execute("""CREATE TRIGGER reject_synthetic_pause BEFORE INSERT ON owner_activity
                                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        with self.assertRaises(sqlite3.Error):
            storage.claim_owner_activity("failed-owner-event", "connection-a", 202, 3000)
        self.assertTrue(storage.claim_business_event("failed-owner-event"))
        self.assertEqual(storage.owner_activity_until("connection-a", 202), 1000)

    def hard_pause(self, event='owner-1', *, owner=101, connection='connection-a', chat=202,
                   start=1000, duration=20, received=None):
        return storage.claim_owner_activity(event, connection, chat, start+duration,
            owner_id=owner, started_at=start, pause_seconds=duration,
            received_at=start if received is None else received)

    def test_hard_pause_metadata_survives_reinitialization_and_uses_half_open_interval(self):
        self.assertTrue(self.hard_pause())
        storage.initialize_storage();storage.initialize_storage()
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,999))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1000))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1019.5))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1020))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1100,sent_at=1019))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1100,sent_at=999))
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            columns=[row[1] for row in db.execute('PRAGMA table_info(owner_pause_windows)')]
            self.assertEqual(columns,['owner_id','business_connection_id','chat_id','started_at','ended_at'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM messages').fetchone()[0],0)

    def test_hard_pause_is_owner_connection_and_chat_scoped(self):
        self.hard_pause()
        for owner,connection,chat in [(102,'connection-a',202),(101,'connection-b',202),(101,'connection-a',303)]:
            with self.subTest(owner=owner,connection=connection,chat=chat):
                self.assertFalse(storage.owner_pause_suppresses(owner,connection,chat,1001))
        self.assertEqual(storage.owner_pause_scopes(101),[('connection-a',202)])
        self.assertEqual(storage.owner_pause_scopes(102),[])

    def test_hard_pause_zero_setting_retains_only_elapsed_history(self):
        self.hard_pause()
        storage.configure_owner_pause(101,'connection-a',202,0,1008)
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1008))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1100,sent_at=1007))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1100,sent_at=1009))
        storage.configure_owner_pause(101,'connection-a',202,30,1010)
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1100,sent_at=1009))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1010))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1030))

    def test_hard_pause_claim_failure_rolls_back_event_legacy_pause_and_metadata(self):
        with closing(sqlite3.connect(storage.DB_PATH)) as db,db:
            db.execute('''CREATE TRIGGER reject_pause_window BEFORE INSERT ON owner_pause_windows
                BEGIN SELECT RAISE(ABORT,'synthetic ledger failure'); END''')
        with self.assertRaises(sqlite3.Error):self.hard_pause()
        self.assertTrue(storage.claim_business_event('owner-1'))
        self.assertEqual(storage.owner_activity_until('connection-a',202),0)
        self.assertEqual(storage.owner_pause_scopes(101),[])

    def test_duplicate_and_older_owner_events_cannot_extend_or_replace_current_pause(self):
        self.assertTrue(self.hard_pause(start=1010))
        self.assertFalse(self.hard_pause(start=1100))
        self.assertTrue(self.hard_pause('older-owner',start=1000,received=1015,duration=500))
        self.assertTrue(storage.owner_pause_suppresses(101,'connection-a',202,1029))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1030))
        storage.configure_owner_pause(101,'connection-a',202,0,1016)
        self.assertTrue(self.hard_pause('older-again',start=1001,received=1017,duration=500))
        self.assertFalse(storage.owner_pause_suppresses(101,'connection-a',202,1017))

    def test_paused_source_revoke_checks_owner_connection_and_discards_derivatives(self):
        from file_catalog import FileCatalog
        storage.set_setting('owner_user_id',101)
        self.save('ORIGINAL_PRIVATE_TEXT')
        storage.attach_message_media(202,1,'document','/synthetic/not-read')
        with closing(sqlite3.connect(storage.DB_PATH)) as db:
            catalog=FileCatalog(lambda:sqlite3.connect(storage.DB_PATH));catalog.initialize()
            asset=catalog.register(owner_id=101,connection_id='connection-a',chat_id=202,message_id=1,
                filename='synthetic.txt',mime_type='text/plain',declared_bytes=12)
            catalog.set_extraction(101,asset,{'text':'DERIVATIVE_PRIVATE_TEXT','source_revision':0,'truncated':False},'a'*64)
            storage.save_voice_transcript('connection-a',202,1,'VOICE_PRIVATE_TEXT',1)
            self.assertFalse(storage.revoke_paused_source(999,'connection-a',202,1,deleted=True))
            self.assertFalse(storage.revoke_paused_source(101,'connection-b',202,1,deleted=True))
            self.assertFalse(storage.revoke_paused_source(101,'connection-a',202,2,deleted=True))
            self.assertEqual(storage.get_message(202,1)['current_text'],'ORIGINAL_PRIVATE_TEXT')
            self.assertTrue(storage.revoke_paused_source(101,'connection-a',202,1,deleted=False))
            row=storage.get_message(202,1)
            self.assertEqual(row['original_text'],'ORIGINAL_PRIVATE_TEXT')
            self.assertEqual(row['deleted'],0)
            self.assertEqual(row['summarized'],1)
            self.assertNotIn('ORIGINAL_PRIVATE_TEXT',row['current_text'])
            self.assertIsNone(storage.get_voice_transcript('connection-a',202,1))
            self.assertIsNone(catalog.get(101,asset))
            db.row_factory=sqlite3.Row
            item=db.execute('SELECT * FROM file_catalog_assets WHERE asset_id=?',(asset,)).fetchone()
            self.assertEqual(item['status'],'deleted')
            self.assertIsNone(item['extracted_text'])
            self.assertIsNone(item['content_sha256'])
            self.assertEqual(catalog.search(101,'synthetic'),[])
            self.assertTrue(storage.revoke_paused_source(101,'connection-a',202,1,deleted=True))
            self.assertEqual(storage.get_message(202,1)['deleted'],1)

    def test_enrichment_and_media_attachment_preserve_original_edit_and_deletion(self):
        self.save()
        row = storage.get_message(202, 1)
        self.assertEqual(row["category"], "unanalysed")
        self.assertEqual(row["importance"], 0)
        self.assertEqual(row["summary"], "Synthetic original")
        storage.update_message_text(202, 1, "Synthetic edit")
        storage.mark_deleted(202, 1)
        analysis = SimpleNamespace(importance=7, category="request", summary="Synthetic summary",
                                   action_required=True, action="Check", event_detected=False,
                                   event_date=None, event_time=None, location=None)
        storage.update_message_analysis(202, 1, analysis)
        storage.attach_message_media(202, 1, "voice", "synthetic/voice.ogg")
        row = storage.get_message(202, 1)
        self.assertEqual(row["original_text"], "Synthetic original")
        self.assertEqual(row["current_text"], "Synthetic edit")
        self.assertEqual(row["deleted"], 1)
        self.assertEqual(row["importance"], 7)
        self.assertEqual(row["media_type"], "voice")


if __name__ == "__main__":
    unittest.main()
