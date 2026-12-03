"""Synthetic temporary SQLite only; never loads OAuth files or contacts Google."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from google_state import (GoogleAccount, GoogleState, GoogleStateError, MailHeader,
                          MAX_MAIL_CACHE)
from owner_context import OwnerContextIdentity


class GoogleStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-google.db"
        self.now = 1000.0
        self.identity = OwnerContextIdentity(101, 101)
        self.connect = lambda: sqlite3.connect(self.path, timeout=10)
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.store = GoogleState(self.connect, clock=lambda: self.now)
        self.store.initialize()
        self.account = self.store.configure_account(self.identity, "owner@example.com", verified_email="owner@example.com")
        for target in ("socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Offline test"))
            guard.start()
            self.addCleanup(guard.stop)

    def reopen(self):
        return GoogleState(self.connect, clock=lambda: self.now)

    def test_additive_summary_model_migration_preserves_old_text_and_claims(self):
        for key in ('ready','uncertain'):
            self.store.claim_mail_summary(self.account,key,'a'*64)
            self.store.finish_mail_summary(self.account,key,'a'*64,
                                          text='Old synthetic summary' if key=='ready' else None)
        # Reconstruct the immediately preceding schema in this temporary DB.
        with closing(self.connect()) as db,db:
            db.execute('ALTER TABLE google_mail_summaries DROP COLUMN model')
        self.store.initialize()
        self.assertEqual(self.store.mail_summary(self.account,'ready','a'*64,include_model=True),
                         ('ready','Old synthetic summary',None))
        self.assertEqual(self.store.mail_summary(self.account,'uncertain','a'*64),('unknown',None))
        self.assertEqual(self.store.claim_mail_summary(self.account,'ready','a'*64),'exists')
        self.assertEqual(self.store.claim_mail_summary(self.account,'uncertain','a'*64),'exists')

    def test_summary_model_is_committed_with_text_and_invalid_metadata_rejected(self):
        self.store.claim_mail_summary(self.account,'letter','b'*64)
        for model in ('private\nvalue',True,'x'*97):
            with self.assertRaises(GoogleStateError):
                self.store.finish_mail_summary(self.account,'letter','b'*64,text='Synthetic',model=model)
        self.store.finish_mail_summary(self.account,'letter','b'*64,text='Synthetic',model='claude-sonnet-5-5')
        self.assertEqual(self.reopen().mail_summary(self.account,'letter','b'*64,include_model=True),
                         ('ready','Synthetic','claude-sonnet-5-5'))
        # The previous public tuple contract remains valid for old callers.
        self.assertEqual(self.store.mail_summary(self.account,'letter','b'*64),('ready','Synthetic'))

    def owner(self, value):
        with closing(self.connect()) as db, db:
            db.execute("UPDATE settings SET value=? WHERE key='owner_user_id'", (str(value),))

    def proposal(self, **kwargs):
        fields = dict(title="Synthetic appointment", start="2026-09-15T10:00:00+03:00",
                      end="2026-09-15T11:00:00+03:00", time_zone="Europe/Moscow",
                      confirmation_after_message_id=10)
        fields.update(kwargs)
        return self.store.prepare_calendar(self.account, **fields)

    def confirm(self, proposal, *, message_id=11):
        return self.store.confirm_calendar(self.identity, self.account, proposal.proposal_id,
                                           proposal.revision, bot_id=900, message_id=message_id)

    def claimed(self):
        proposal = self.proposal()
        self.assertTrue(self.confirm(proposal))
        return self.store.claim_calendar_creation(self.account, proposal.proposal_id, proposal.revision)

    @staticmethod
    def mail(number):
        return MailHeader(str(number), "Synthetic <sender@example.com>", f"Synthetic {number}",
                          "Tue, 15 Sep 2026 10:00:00 +0300")

    def batch(self, items=None, *, expected="100", following="200", complete=True):
        return self.store.commit_mail_batch(self.account, expected_cursor=expected,
            next_cursor=following, items=items if items is not None else [self.mail(1)], complete=complete)

    def test_constructor_has_no_io_and_default_path_is_resolved_at_operation(self):
        factory = Mock()
        GoogleState(factory)
        factory.assert_not_called()
        dynamic = GoogleState(clock=lambda: self.now)
        with patch("storage.DB_PATH", self.path):
            self.assertEqual(dynamic.current_account(self.identity), self.account)

    def test_initialization_is_additive_repeatable_and_default_disconnected(self):
        self.owner(202)
        self.store.initialize()
        self.assertIsNone(self.store.current_account(OwnerContextIdentity(202, 202)))
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='owner_user_id'").fetchone()[0], "202")
            columns = {row[1] for row in db.execute("PRAGMA table_info(google_accounts)")}
            self.assertFalse(columns & {"token", "refresh_token", "client_secret", "access_token"})

    def test_duration_metadata_migration_preserves_existing_values_and_legacy_hash(self):
        original = self.proposal()
        with closing(self.connect()) as db, db:
            db.execute('ALTER TABLE google_calendar_proposals DROP COLUMN duration_proposed')
            before = db.execute('SELECT * FROM google_calendar_proposals').fetchone()
        self.store.initialize(); self.store.initialize()
        with closing(self.connect()) as db:
            after = db.execute('SELECT * FROM google_calendar_proposals').fetchone()
        self.assertEqual(before, after[:-1])
        self.assertEqual(after[-1], 0)
        restored = self.reopen().get_calendar(self.account, original.proposal_id)
        self.assertFalse(restored.duration_proposed)
        legacy = hashlib.sha256(json.dumps(original.payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        self.assertEqual(restored.payload_fingerprint, legacy)

    def test_proposed_duration_persists_and_requires_owner_confirmation_and_once_only_claim(self):
        proposal = self.proposal(end='2026-09-15T10:30:00+03:00', interlocutor_key='dialog-a', duration_proposed=True)
        self.assertTrue(self.reopen().get_calendar(self.account, proposal.proposal_id).duration_proposed)
        self.assertIsNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, proposal.revision))
        legacy = hashlib.sha256(json.dumps(proposal.payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()
        self.assertNotEqual(proposal.payload_fingerprint, legacy)
        self.assertNotIn('duration_proposed', proposal.payload)
        self.assertNotIn('proposal_metadata', proposal.payload)
        self.assertTrue(self.confirm(proposal))
        claimed = self.store.claim_calendar_creation(self.account, proposal.proposal_id, proposal.revision)
        self.assertTrue(claimed.duration_proposed)
        self.assertIsNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, proposal.revision))

    def test_proposed_duration_rejects_wrong_types_bounds_and_non_business_scope(self):
        for fields in ({'duration_proposed':1}, {'duration_proposed':'true'}, {'duration_proposed':None},
                       {'duration_proposed':True}, {'duration_proposed':True,'interlocutor_key':'dialog-a'}):
            with self.assertRaisesRegex(GoogleStateError, 'google_calendar_proposed_duration_invalid'):
                self.proposal(**fields)
        self.assertEqual(self.store.list_calendar(self.identity, self.account), ())

    def test_duration_warning_tampering_blocks_creation_and_owner_revision_resets_it(self):
        proposal = self.proposal(end='2026-09-15T10:30:00+03:00', interlocutor_key='dialog-a', duration_proposed=True)
        self.confirm(proposal)
        with closing(self.connect()) as db, db:
            db.execute('UPDATE google_calendar_proposals SET duration_proposed=0 WHERE proposal_id=?',(proposal.proposal_id,))
        with self.assertRaisesRegex(GoogleStateError,'google_calendar_payload_changed'):
            self.store.claim_calendar_creation(self.account, proposal.proposal_id, proposal.revision)
        revised = self.store.revise_calendar(self.identity, self.account, proposal.proposal_id, proposal.revision,
            bot_id=900, message_id=12, title=proposal.title, start=proposal.start, end=proposal.end, time_zone=proposal.time_zone)
        self.assertFalse(revised.duration_proposed)
        self.assertEqual(revised.status,'awaiting')
        self.assertTrue(self.confirm(revised,message_id=13))
        self.assertIsNotNone(self.store.claim_calendar_creation(self.account,revised.proposal_id,revised.revision))

    def test_account_requires_explicit_matching_validated_email(self):
        for email, verified in (("", ""), ("bad", "bad"), ("x@example.com", "y@example.com"),
                                ("owner@example.com\n", "owner@example.com\n")):
            with self.subTest(email=email), self.assertRaises(GoogleStateError):
                self.store.configure_account(self.identity, email, verified_email=verified)
        self.assertEqual(self.store.current_account(self.identity), self.account)
        current = self.store.configure_account(self.identity, "OWNER@EXAMPLE.COM", verified_email="owner@example.com")
        self.assertEqual(current.email, "owner@example.com")
        self.assertNotEqual(current.generation, self.account.generation)

    def test_private_human_owner_messages_only(self):
        proposal = self.proposal()
        invalid = [OwnerContextIdentity(202, 202), replace(self.identity, chat_type="group"),
                   replace(self.identity, user_is_bot=True), replace(self.identity, chat_id=202),
                   replace(self.identity, update_kind="edited_message"),
                   replace(self.identity, update_kind="business_message"),
                   replace(self.identity, business_connection_id="synthetic"),
                   replace(self.identity, sender_business_bot_id=123),
                   replace(self.identity, user_id=True), None]
        for identity in invalid:
            with self.subTest(identity=identity):
                with self.assertRaises(GoogleStateError):
                    self.store.confirm_calendar(identity, self.account, proposal.proposal_id, 1,
                                                bot_id=900, message_id=11)
                with self.assertRaises(GoogleStateError):
                    self.store.current_account(identity)
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, "awaiting")

    def test_stale_owner_blocks_reads_claims_cursor_and_results(self):
        proposal = self.claimed()
        self.store.set_cursor(self.account, "100")
        self.batch()
        self.owner(202)
        for action in (lambda: self.store.get_cursor(self.account),
                       lambda: self.store.recent_mail(self.account),
                       lambda: self.store.claim_mail_notice(self.account),
                       lambda: self.batch(expected="200", following="300"),
                       lambda: self.store.get_calendar(self.account, proposal.proposal_id),
                       lambda: self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                           event_id=proposal.event_id, outcome="created")):
            with self.assertRaisesRegex(GoogleStateError, "^google_owner_denied$"):
                action()
        self.assertFalse(self.store.account_is_current(self.account))

    def test_owner_change_inside_transaction_rolls_back_result(self):
        proposal = self.claimed()
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TRIGGER change_owner AFTER UPDATE ON google_calendar_proposals
                BEGIN UPDATE settings SET value='202' WHERE key='owner_user_id'; END""")
        with self.assertRaisesRegex(GoogleStateError, "^google_owner_denied$"):
            self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                               event_id=proposal.event_id, outcome="created")
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, "creating")

    def test_reconnection_and_disconnect_invalidate_every_old_account_reference(self):
        proposal = self.claimed()
        self.store.set_cursor(self.account, "100")
        self.batch()
        new = self.store.configure_account(self.identity, self.account.email, verified_email=self.account.email)
        self.assertIsNone(self.store.get_cursor(new))
        self.assertEqual(self.store.recent_mail(new), ())
        self.assertIsNone(self.store.get_calendar(new, proposal.proposal_id))
        for action in (lambda: self.store.claim_mail_notice(self.account),
                       lambda: self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                           event_id=proposal.event_id, outcome="created")):
            with self.assertRaisesRegex(GoogleStateError, "^google_account_stale$"):
                action()
        self.store.disconnect_account(self.identity)
        self.assertFalse(self.store.account_is_current(new))

    def test_baseline_only_once_and_excludes_initial_archive(self):
        self.assertIsNone(self.store.get_cursor(self.account))
        self.assertFalse(self.batch())
        self.assertTrue(self.store.set_cursor(self.account, "100"))
        self.assertFalse(self.store.set_cursor(self.account, "200"))
        self.assertEqual(self.store.recent_mail(self.account), ())
        self.assertIsNone(self.store.claim_mail_notice(self.account))

    def test_paginated_mail_commits_only_after_final_page_and_survives_restart(self):
        self.store.set_cursor(self.account, "100")
        self.assertTrue(self.batch([self.mail(1)], complete=False))
        reopened = self.reopen()
        self.assertEqual(reopened.get_cursor(self.account), "100")
        self.assertEqual(reopened.recent_mail(self.account), ())
        self.assertIsNone(reopened.claim_mail_notice(self.account))
        self.assertTrue(reopened.commit_mail_batch(self.account, expected_cursor="100", next_cursor="200",
                                                  items=[self.mail(1), self.mail(2)], complete=True))
        self.assertEqual(reopened.get_cursor(self.account), "200")
        self.assertEqual([mail.message_id for mail in reopened.recent_mail(self.account)], ["2", "1"])
        self.assertFalse(self.batch([self.mail(3)]))

    def test_failed_final_cursor_write_rolls_back_all_mail(self):
        self.store.set_cursor(self.account, "100")
        self.batch([self.mail(1)], complete=False)
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TRIGGER fail_cursor BEFORE UPDATE ON google_accounts
                BEGIN SELECT RAISE(ABORT,'PRIVATE-SYNTHETIC-DATABASE'); END""")
        with self.assertRaisesRegex(GoogleStateError, "^google_state_unavailable$"):
            self.batch([self.mail(2)])
        self.assertEqual(self.store.recent_mail(self.account), ())
        self.assertEqual(self.store.get_cursor(self.account), "100")
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_mail_seen").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_mail_staging").fetchone()[0], 1)

    def test_latest_cache_bounded_but_evicted_ids_do_not_repeat_notifications(self):
        self.store.set_cursor(self.account, "100")
        self.batch([self.mail(i) for i in range(120)])
        recent = self.store.recent_mail(self.account, limit=MAX_MAIL_CACHE)
        self.assertEqual(len(recent), MAX_MAIL_CACHE)
        self.assertEqual((recent[0].message_id, recent[-1].message_id), ("119", "20"))
        self.batch([self.mail(1)], expected="200", following="300")
        self.assertIsNone(self.store.claim_mail_notice(self.account, "1"))
        self.assertNotIn("1", [mail.message_id for mail in self.store.recent_mail(self.account, limit=100)])
        for bad in (0, 101, True, -1):
            with self.assertRaises(GoogleStateError):
                self.store.recent_mail(self.account, limit=bad)

    def test_mail_claim_is_single_winner_and_not_retried_after_crash_or_unknown(self):
        self.store.set_cursor(self.account, "100")
        self.batch([self.mail(1), self.mail(2)])
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.store.claim_mail_notice(self.account, "1"), range(6)))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertIsNone(self.reopen().claim_mail_notice(self.account, "1"))
        self.assertTrue(self.store.finish_mail_notice(self.account, "1", outcome="unknown"))
        self.assertFalse(self.store.finish_mail_notice(self.account, "1", outcome="sent"))
        self.assertIsNone(self.store.claim_mail_notice(self.account, "1"))
        self.assertEqual(self.store.claim_mail_notice(self.account).message_id, "2")
        self.assertTrue(self.store.finish_mail_notice(self.account, "2", outcome="sent"))
        self.batch([self.mail(1), self.mail(2)], expected="200", following="300")
        self.assertIsNone(self.store.claim_mail_notice(self.account))

    def test_mail_header_only_rejects_bodies_and_invalid_batch_without_writes(self):
        self.store.set_cursor(self.account, "100")
        for items in ([{"message_id": "1", "sender": "x", "subject": "x", "date": "x", "body": "private"}],
                      [replace(self.mail(1), source="other")], [replace(self.mail(1), subject="x" * 2001)],
                      [replace(self.mail(1), sender="bad\ud800")],
                      [replace(self.mail(1), message_id=123)], [None]):
            with self.assertRaises(GoogleStateError):
                self.batch(items)
        self.assertEqual(self.store.recent_mail(self.account), ())
        with self.assertRaises(GoogleStateError):
            self.batch(following="99")
        self.assertEqual(self.store.get_cursor(self.account), "100")

    def test_known_source_codes_roundtrip_without_message_bodies(self):
        self.store.set_cursor(self.account, "100")
        self.batch([replace(self.mail(1), source="yandex"), replace(self.mail(2), source="university")])
        self.assertEqual([item.source for item in self.store.recent_mail(self.account)], ["university", "yandex"])

    def test_calendar_proposal_is_durable_and_never_claimed_before_owner_confirmation(self):
        proposal = self.proposal(interlocutor_key="synthetic-dialog", location="Synthetic room")
        self.assertEqual(self.reopen().get_calendar(self.account, proposal.proposal_id), proposal)
        self.assertEqual(proposal.status, "awaiting")
        self.assertRegex(proposal.event_id, "^[0-9a-f]{32}$")
        self.assertIsNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, 1))
        self.assertIsNone(self.store.claim_calendar_notice(self.account, proposal.proposal_id))
        encoded = json.dumps(proposal.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(proposal.payload_fingerprint, hashlib.sha256(encoded.encode()).hexdigest())
        payload = proposal.payload
        payload["summary"] = "Changed by caller"
        self.assertEqual(proposal.payload["summary"], "Synthetic appointment")

    def test_calendar_list_is_private_bounded_and_filters_status(self):
        first, second = self.proposal(), self.proposal()
        self.confirm(first)
        self.assertEqual(self.store.list_calendar(self.identity, self.account, limit=1), (second,))
        confirmed = self.store.list_calendar(self.identity, self.account, statuses=("confirmed",))
        self.assertEqual([row.proposal_id for row in confirmed], [first.proposal_id])
        with self.assertRaises(GoogleStateError):
            self.store.list_calendar(replace(self.identity, chat_type="group"), self.account)
        with self.assertRaises(GoogleStateError):
            self.store.list_calendar(self.identity, self.account, limit=21)

    def test_corrected_dialogue_proposal_supersedes_only_matching_unstarted_intent(self):
        first = self.proposal(interlocutor_key="synthetic-dialog-a")
        other = self.proposal(interlocutor_key="synthetic-dialog-b")
        self.confirm(first)
        correction = self.proposal(interlocutor_key="synthetic-dialog-a", title="Corrected synthetic")
        self.assertEqual(self.store.get_calendar(self.account, first.proposal_id).status, "cancelled")
        self.assertEqual(self.store.get_calendar(self.account, other.proposal_id).status, "awaiting")
        self.assertEqual(self.store.get_calendar(self.account, correction.proposal_id).status, "awaiting")
        self.assertFalse(self.confirm(first, message_id=12))
        self.assertIsNone(self.store.claim_calendar_creation(self.account, first.proposal_id, 1))
        self.assertTrue(self.confirm(correction, message_id=13))
        claimed = self.store.claim_calendar_creation(self.account, correction.proposal_id, 1)
        another = self.proposal(interlocutor_key="synthetic-dialog-a")
        self.assertEqual(self.store.get_calendar(self.account, claimed.proposal_id).status, "creating")
        self.assertEqual(another.status, "awaiting")

    def test_failed_dialogue_correction_rolls_back_supersession(self):
        first = self.proposal(interlocutor_key="synthetic-dialog")
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TRIGGER block_proposal BEFORE INSERT ON google_calendar_proposals
                BEGIN SELECT RAISE(ABORT,'PRIVATE-SYNTHETIC-FAILURE'); END""")
        with self.assertRaisesRegex(GoogleStateError, "^google_state_unavailable$"):
            self.proposal(interlocutor_key="synthetic-dialog")
        self.assertEqual(self.store.get_calendar(self.account, first.proposal_id).status, "awaiting")

    def test_business_cancellation_only_retires_exact_dialogue_unstarted_proposals(self):
        first = self.proposal(interlocutor_key="synthetic-a")
        second = self.proposal(interlocutor_key="synthetic-b")
        self.confirm(first)
        self.assertEqual(self.store.cancel_business_calendar(self.account, "synthetic-a"), 1)
        self.assertEqual(self.store.cancel_business_calendar(self.account, "synthetic-a"), 0)
        self.assertEqual(self.store.get_calendar(self.account, first.proposal_id).status, "cancelled")
        self.assertEqual(self.store.get_calendar(self.account, second.proposal_id).status, "awaiting")
        self.assertFalse(self.confirm(first, message_id=12))
        self.assertTrue(self.confirm(second, message_id=13))
        self.store.claim_calendar_creation(self.account, second.proposal_id, 1)
        self.assertEqual(self.store.cancel_business_calendar(self.account, "synthetic-b"), 0)
        self.assertEqual(self.store.get_calendar(self.account, second.proposal_id).status, "creating")
        self.store.finish_calendar_creation(self.account, second.proposal_id,
                                            event_id=second.event_id, outcome="unknown")
        self.assertEqual(self.store.cancel_business_calendar(self.account, "synthetic-b"), 0)

    def test_business_cancellation_rejects_stale_account_and_owner(self):
        self.proposal(interlocutor_key="synthetic-a")
        self.owner(202)
        with self.assertRaisesRegex(GoogleStateError, "^google_owner_denied$"):
            self.store.cancel_business_calendar(self.account, "synthetic-a")
        self.owner(101)
        self.store.configure_account(self.identity, self.account.email, verified_email=self.account.email)
        with self.assertRaisesRegex(GoogleStateError, "^google_account_stale$"):
            self.store.cancel_business_calendar(self.account, "synthetic-a")

    def test_confirmation_requires_exact_revision_and_new_command(self):
        proposal = self.proposal()
        self.assertFalse(self.confirm(proposal, message_id=10))
        self.assertFalse(self.store.confirm_calendar(self.identity, self.account, proposal.proposal_id, 2,
                                                    bot_id=900, message_id=12))
        self.assertFalse(self.confirm(proposal, message_id=11))
        self.assertTrue(self.confirm(proposal, message_id=13))
        self.assertFalse(self.confirm(proposal, message_id=14))
        self.assertEqual(self.store.get_calendar(self.account, proposal.proposal_id).status, "confirmed")

    def test_revision_invalidates_old_confirmation_and_freezes_claimed_payload(self):
        original = self.proposal()
        self.assertTrue(self.confirm(original))
        fields = dict(title="Revised synthetic appointment", start=original.start, end=original.end,
                      time_zone=original.time_zone)
        revised = self.store.revise_calendar(self.identity, self.account, original.proposal_id, 1,
                                            bot_id=900, message_id=12, **fields)
        self.assertEqual((revised.revision, revised.status, revised.event_id), (2, "awaiting", original.event_id))
        self.assertNotEqual(revised.payload_fingerprint, original.payload_fingerprint)
        self.assertFalse(self.confirm(original, message_id=13))
        self.assertIsNone(self.store.claim_calendar_creation(self.account, original.proposal_id, 1))
        self.assertTrue(self.confirm(revised, message_id=14))
        claim = self.store.claim_calendar_creation(self.account, original.proposal_id, 2)
        self.assertEqual(claim.title, fields["title"])
        self.assertIsNone(self.store.revise_calendar(self.identity, self.account, original.proposal_id, 2,
                                                    bot_id=900, message_id=15, **fields))
        self.assertFalse(self.store.cancel_calendar(self.identity, self.account, original.proposal_id, 2,
                                                   bot_id=900, message_id=16))

    def test_concurrent_creation_claim_and_crash_do_not_retry(self):
        proposal = self.proposal()
        self.confirm(proposal)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.store.claim_calendar_creation(self.account,
                                       proposal.proposal_id, 1), range(6)))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertIsNone(self.reopen().claim_calendar_creation(self.account, proposal.proposal_id, 1))
        self.assertEqual(self.reopen().get_calendar(self.account, proposal.proposal_id).status, "creating")
        self.assertIsNone(self.reopen().claim_calendar_notice(self.account, proposal.proposal_id))

    def test_unknown_creation_never_becomes_success_or_notifies(self):
        proposal = self.claimed()
        self.assertTrue(self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                                           event_id=proposal.event_id, outcome="unknown"))
        self.assertFalse(self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                                            event_id=proposal.event_id, outcome="created"))
        self.assertIsNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, 1))
        self.assertIsNone(self.store.claim_calendar_notice(self.account, proposal.proposal_id))

    def test_external_write_recheck_requires_live_exact_frozen_claim(self):
        proposal = self.claimed()
        self.assertTrue(self.store.calendar_creation_is_current(self.account, proposal))
        self.assertFalse(self.store.calendar_creation_is_current(self.account, replace(proposal, title="Changed")))
        self.now = proposal.expires_at
        self.assertFalse(self.store.calendar_creation_is_current(self.account, proposal))
        self.now = 1000
        self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                            event_id=proposal.event_id, outcome="created")
        self.assertFalse(self.store.calendar_creation_is_current(self.account, proposal))
        self.now = proposal.expires_at
        self.assertIsNotNone(self.store.claim_calendar_notice(self.account, proposal.proposal_id))

    def test_availability_change_invalidates_confirmation_durably(self):
        proposal = self.proposal()
        self.confirm(proposal)
        revised = self.store.require_calendar_reconfirmation(self.account, proposal.proposal_id, 1)
        self.assertEqual((revised.status, revised.revision), ("awaiting", 2))
        self.assertEqual(revised.confirmation_after_message_id, 11)
        self.assertIsNone(self.reopen().claim_calendar_creation(self.account, proposal.proposal_id, 1))
        self.assertFalse(self.confirm(revised, message_id=11))
        self.assertTrue(self.confirm(revised, message_id=12))
        self.assertIsNotNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, 2))

    def test_verified_event_id_required_before_single_notice_claim(self):
        proposal = self.claimed()
        self.assertFalse(self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                                            event_id="f" * 32, outcome="created"))
        self.assertIsNone(self.store.claim_calendar_notice(self.account, proposal.proposal_id))
        self.assertTrue(self.store.finish_calendar_creation(self.account, proposal.proposal_id,
                                                           event_id=proposal.event_id, outcome="created"))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.store.claim_calendar_notice(self.account,
                                       proposal.proposal_id), range(6)))
        self.assertEqual(sum(value is not None for value in results), 1)
        self.assertIsNone(self.reopen().claim_calendar_notice(self.account, proposal.proposal_id))
        self.assertTrue(self.store.finish_calendar_notice(self.account, proposal.proposal_id, outcome="sent"))
        self.assertFalse(self.store.finish_calendar_notice(self.account, proposal.proposal_id, outcome="sent"))

    def test_expired_confirm_claim_block_but_late_verified_result_is_preserved(self):
        proposal = self.proposal(expires_at=1001)
        self.now = 1001
        self.assertFalse(self.confirm(proposal))
        self.now = 1000
        second = self.proposal(expires_at=1002)
        self.assertTrue(self.confirm(second, message_id=12))
        self.now = 1002
        self.assertIsNone(self.store.claim_calendar_creation(self.account, second.proposal_id, 1))
        self.now = 1000
        third = self.proposal(expires_at=1003)
        self.assertTrue(self.confirm(third, message_id=13))
        self.store.claim_calendar_creation(self.account, third.proposal_id, 1)
        self.now = 1003
        self.assertTrue(self.store.finish_calendar_creation(self.account, third.proposal_id,
                                                           event_id=third.event_id, outcome="created"))
        self.assertEqual(self.store.get_calendar(self.account, third.proposal_id).status, "created")
        self.assertIsNotNone(self.store.claim_calendar_notice(self.account, third.proposal_id))

    def test_cancelled_proposal_cannot_be_confirmed_by_late_command(self):
        proposal = self.proposal()
        self.assertTrue(self.store.cancel_calendar(self.identity, self.account, proposal.proposal_id, 1,
                                                  bot_id=900, message_id=12))
        self.assertFalse(self.confirm(proposal, message_id=11))
        self.assertFalse(self.confirm(proposal, message_id=13))
        self.assertIsNone(self.store.claim_calendar_creation(self.account, proposal.proposal_id, 1))

    def test_calendar_validates_complete_times_timezone_text_and_expiry(self):
        for changes in (dict(title=""), dict(title="x" * 501), dict(start="2026-09-15"),
                        dict(end="2026-09-15T09:00:00+03:00"), dict(time_zone="Unknown/Zone"),
                        dict(start="2026-09-15T10:00:00+01:00"), dict(location="x" * 1001),
                        dict(expires_at=float("nan")), dict(expires_at=999),
                        dict(confirmation_after_message_id=True)):
            with self.subTest(changes=changes), self.assertRaises(GoogleStateError):
                self.proposal(**changes)

    def test_tampered_confirmed_payload_is_not_created(self):
        proposal = self.proposal()
        self.confirm(proposal)
        with closing(self.connect()) as db, db:
            db.execute("UPDATE google_calendar_proposals SET title='Altered synthetic' WHERE proposal_id=?",
                       (proposal.proposal_id,))
        with self.assertRaisesRegex(GoogleStateError, "^google_calendar_payload_changed$"):
            self.store.claim_calendar_creation(self.account, proposal.proposal_id, 1)


if __name__ == "__main__":
    unittest.main()
