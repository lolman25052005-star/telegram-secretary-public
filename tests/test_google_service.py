"""Offline asynchronous orchestration tests with temporary durable state."""
import asyncio
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from google_client import Availability, BusyInterval, GoogleError
from google_service import GoogleService, GoogleServiceError
from google_state import GoogleState, MailHeader
from owner_context import OwnerContextIdentity


class GoogleServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "synthetic-service.db"
        self.now, self.owner = 1000.0, 101
        self.identity = OwnerContextIdentity(101, 101)
        self.connect = lambda: sqlite3.connect(self.path, timeout=5)
        with closing(self.connect()) as db, db:
            db.execute("CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.state = GoogleState(self.connect, clock=lambda: self.now)
        self.state.initialize()
        self.account = self.state.configure_account(self.identity, "owner@example.com", verified_email="owner@example.com")
        self.client = Mock()
        self.profile = {"emailAddress": "owner@example.com", "historyId": "100"}
        self.client.profile = AsyncMock(return_value=self.profile)
        self.client.list_labels = AsyncMock(return_value={"labels": [
            {"id": "actual_gmail", "name": "Секретарь/Gmail", "type": "user"},
            {"id": "actual_yandex", "name": "Секретарь/Яндекс", "type": "user"},
            {"id": "actual_uni", "name": "Секретарь/Университет", "type": "user"}]})
        self.client.list_history = AsyncMock(return_value={"historyId": "200", "history": []})
        self.client.get_message = AsyncMock(side_effect=lambda message_id, **kwargs: self.message(message_id))
        self.client.free_busy = AsyncMock(return_value=Availability(True))
        self.client.create_event = AsyncMock(side_effect=self.created_event)
        self.client.get_event = AsyncMock(side_effect=GoogleError("not_found", 404))
        self.client.list_events = AsyncMock(return_value={"items": []})
        self.sender = AsyncMock()
        self.service = self.new_service()
        for target in ("socket.create_connection", "socket.socket.connect"):
            guard = patch(target, side_effect=AssertionError("Offline test"))
            guard.start()
            self.addCleanup(guard.stop)

    def new_service(self):
        return GoogleService(self.client, self.state, self.account,
                             send_owner=self.sender, current_owner=lambda: self.owner)

    @staticmethod
    def message(message_id, labels=None, *, internal_date="1000"):
        return {"id": message_id, "labelIds": labels if labels is not None else ["INBOX"],
                "internalDate": internal_date, "snippet": "PRIVATE-SYNTHETIC-SNIPPET",
                "text": "PRIVATE-SYNTHETIC-BODY", "payload": {"headers": [
                    {"name": "From", "value": "Synthetic sender <sender@example.com>"},
                    {"name": "Subject", "value": "Synthetic subject " + message_id},
                    {"name": "Date", "value": "Synthetic date"}]}}

    @staticmethod
    def history(*ids, cursor="200", token=None, extra=None):
        result = {"historyId": cursor, "history": [{"id": "150", "messagesAdded": [
            {"message": {"id": message_id}} for message_id in ids]}]}
        if extra:
            result["history"].extend(extra)
        if token:
            result["nextPageToken"] = token
        return result

    @staticmethod
    def created_event(event_id, payload):
        event = {"id": event_id, "status": "confirmed", **payload}
        for field in ("start", "end"):
            event[field] = {**event[field], "dateTime": datetime.fromisoformat(
                payload[field]["dateTime"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
        return event

    def proposal(self, *, confirm=True, message_id=11):
        proposal = self.state.prepare_calendar(self.account, title="Synthetic appointment",
            start="2026-09-15T10:00:00+03:00", end="2026-09-15T11:00:00+03:00",
            time_zone="Europe/Moscow", interlocutor_key="synthetic-dialog",
            confirmation_after_message_id=10)
        if confirm:
            self.state.confirm_calendar(self.identity, self.account, proposal.proposal_id, 1,
                                        bot_id=900, message_id=message_id)
        return proposal

    def change_owner(self):
        self.owner = 202
        with closing(self.connect()) as db, db:
            db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")

    async def test_constructor_performs_no_client_or_state_calls(self):
        client, state, sender, owner = Mock(), Mock(), AsyncMock(), Mock()
        service = GoogleService(client, state, self.account, send_owner=sender, current_owner=owner)
        self.assertEqual(service.status.mail_status, "not_started")
        self.assertEqual(client.mock_calls + state.mock_calls + owner.mock_calls, [])

    async def test_start_sets_only_absent_baseline_and_does_not_read_archive(self):
        self.assertEqual(await self.service.start(self.profile), "ready")
        self.assertEqual(self.state.get_cursor(self.account), "100")
        self.client.profile.assert_not_awaited()
        self.client.list_history.assert_not_awaited()
        self.client.get_message.assert_not_awaited()
        self.sender.assert_not_awaited()
        self.assertEqual(await self.new_service().start({**self.profile, "historyId": "500"}), "ready")
        self.assertEqual(self.state.get_cursor(self.account), "100")

    async def test_wrong_profile_and_owner_change_during_start_fail_closed(self):
        self.assertEqual(await self.service.start({**self.profile, "emailAddress": "other@example.com"}), "stale")
        self.assertIsNone(self.state.get_cursor(self.account))
        async def labels():
            self.change_owner()
            return {"labels": []}
        self.client.list_labels.side_effect = labels
        self.assertEqual(await self.service.start(self.profile), "stale")
        self.assertFalse(self.service.status.notifications_enabled)

    async def test_mail_sources_use_discovered_ids_and_never_body_or_snippet(self):
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history("gmail", "yandex", "uni")
        messages = {"gmail": self.message("gmail"),
                    "yandex": self.message("yandex", ["actual_yandex"]),
                    "uni": self.message("uni", ["INBOX", "actual_uni", "actual_gmail"])}
        self.client.get_message.side_effect = lambda message_id, **kwargs: messages[message_id]
        self.assertEqual(await self.service.poll_mail(), "ready")
        self.assertEqual({item.source for item in self.service.recent_mail(self.identity)},
                         {"gmail", "yandex", "university"})
        for call in self.client.get_message.await_args_list:
            self.assertEqual(call.kwargs, {"format": "metadata"})
        self.assertEqual(self.sender.await_count, 3)
        all_text = " ".join(call.args[0] for call in self.sender.await_args_list)
        self.assertNotIn("PRIVATE-SYNTHETIC", all_text)
        self.assertIn("Яндекс", all_text)
        self.assertIn("Университет", all_text)

    async def test_excludes_sent_drafts_spam_trash_unlabeled_archive_and_old_relabels(self):
        await self.service.start(self.profile)
        labels = (["INBOX", "SENT"], ["DRAFT", "actual_uni"], ["SPAM"], ["TRASH"], ["arbitrary_label"])
        ids = [str(index) for index in range(len(labels))]
        self.client.list_history.return_value = self.history(*ids, extra=[{
            "id": "160", "labelsAdded": [{"message": {"id": "old"}, "labelIds": ["actual_uni"]}]}])
        self.client.get_message.side_effect = lambda message_id, **kwargs: self.message(message_id, labels[int(message_id)])
        self.assertEqual(await self.service.poll_mail(), "ready")
        self.assertEqual(self.state.recent_mail(self.account), ())
        self.assertEqual(self.client.get_message.await_count, 5)
        self.sender.assert_not_awaited()

    async def test_paginated_scan_atomic_cursor_and_deleted_or_duplicate_refs(self):
        await self.service.start(self.profile)
        self.client.list_history.side_effect = [
            self.history("1", "deleted", cursor="180", token="next"),
            self.history("1", "2", cursor="200", extra=[{"id": "190", "messagesDeleted": [{"message": {"id": "deleted"}}]}])]
        self.assertEqual(await self.service.poll_mail(), "ready")
        self.assertEqual(self.state.get_cursor(self.account), "200")
        self.assertEqual(self.client.get_message.await_count, 2)
        self.assertEqual(self.sender.await_count, 2)
        self.assertEqual([call.kwargs["page_token"] for call in self.client.list_history.await_args_list], [None, "next"])

    async def test_partial_page_or_metadata_error_leaves_cursor_and_notices_untouched(self):
        await self.service.start(self.profile)
        self.client.list_history.side_effect = [self.history("1", token="next"), GoogleError("quota", 429)]
        self.assertEqual(await self.service.poll_mail(), "quota")
        self.assertEqual(self.state.get_cursor(self.account), "100")
        self.assertFalse(self.service.status.notifications_enabled)
        self.assertEqual(self.state.recent_mail(self.account), ())
        self.sender.assert_not_awaited()
        self.client.list_history.side_effect = None
        self.client.list_history.return_value = self.history("1", "2")
        self.client.get_message.side_effect = [self.message("1"), GoogleError("network_error")]
        self.assertEqual(await self.service.poll_mail(), "unavailable")
        self.assertEqual(self.state.get_cursor(self.account), "100")
        self.assertEqual(self.state.recent_mail(self.account), ())

    async def test_stale_history_never_backfills_or_silently_rebases(self):
        await self.service.start(self.profile)
        self.client.list_history.side_effect = GoogleError("not_found", 404)
        self.assertEqual(await self.service.poll_mail(), "history_stale")
        self.assertEqual(await self.service.poll_mail(), "history_stale")
        self.assertEqual(self.client.list_history.await_count, 1)
        self.assertEqual(self.state.get_cursor(self.account), "100")
        self.client.profile.assert_not_awaited()
        self.client.get_message.assert_not_awaited()

    async def test_excessive_or_looped_history_fails_with_no_partial_advance(self):
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history(*(str(i) for i in range(101)))
        self.assertEqual(await self.service.poll_mail(), "history_overflow")
        self.assertEqual(self.state.get_cursor(self.account), "100")
        self.client.get_message.assert_not_awaited()
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history("1", token="repeat")
        self.assertEqual(await self.service.poll_mail(), "history_overflow")
        self.assertEqual(self.state.get_cursor(self.account), "100")

    async def test_mail_poll_is_single_flight_without_a_followup_queue(self):
        await self.service.start(self.profile)
        entered, release = asyncio.Event(), asyncio.Event()
        async def history(*args, **kwargs):
            entered.set()
            await release.wait()
            return self.history("1")
        self.client.list_history.side_effect = history
        first = asyncio.create_task(self.service.poll_mail())
        await entered.wait()
        self.assertEqual(await self.service.poll_mail(), "busy")
        release.set()
        self.assertEqual(await first, "ready")
        self.assertEqual(self.client.list_history.await_count, 1)

    async def test_owner_or_generation_change_after_metadata_prevents_cache_and_notice(self):
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history("1")
        async def message(*args, **kwargs):
            self.state.configure_account(self.identity, self.account.email, verified_email=self.account.email)
            return self.message("1")
        self.client.get_message.side_effect = message
        self.assertEqual(await self.service.poll_mail(), "stale")
        self.sender.assert_not_awaited()
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM google_mail_seen").fetchone()[0], 0)

    async def test_uncertain_notice_is_not_retried_but_later_new_mail_can_notify(self):
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history("1")
        self.sender.side_effect = RuntimeError("PRIVATE-SYNTHETIC-SEND")
        self.assertEqual(await self.service.poll_mail(), "delivery_unknown")
        self.sender.side_effect = None
        self.client.list_history.return_value = self.history("1", "2", cursor="300")
        self.assertEqual(await self.service.poll_mail(), "ready")
        self.assertEqual(self.sender.await_count, 2)
        self.assertIn("subject 2", self.sender.await_args.args[0])
        self.assertIsNone(self.state.claim_mail_notice(self.account, "1"))

    async def test_cancellation_during_notice_never_retries_delivery(self):
        await self.service.start(self.profile)
        self.client.list_history.return_value = self.history("1")
        entered = asyncio.Event()
        async def send(text):
            entered.set()
            await asyncio.Event().wait()
        self.sender.side_effect = send
        task = asyncio.create_task(self.service.poll_mail())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.state.claim_mail_notice(self.account, "1"))
        self.assertEqual(self.state.get_cursor(self.account), "200")

    async def test_calendar_details_require_owner_but_freebusy_has_only_fixed_verdict(self):
        self.client.list_events.return_value = {"items": [{"summary": "PRIVATE-SYNTHETIC-EVENT"}]}
        with self.assertRaises(GoogleServiceError):
            await self.service.list_events(replace(self.identity, chat_type="group"), "start", "end")
        self.client.list_events.assert_not_awaited()
        self.assertEqual(await self.service.list_events(self.identity, "start", "end"),
                         ({"summary": "PRIVATE-SYNTHETIC-EVENT"},))
        self.assertEqual(await self.service.free_busy("start", "end"), "free")
        self.client.free_busy.return_value = Availability(True, (BusyInterval("start", "end"),))
        self.assertEqual(await self.service.free_busy("start", "end"), "busy")
        self.client.free_busy.return_value = Availability(False, reason="PRIVATE-SYNTHETIC")
        self.assertEqual(await self.service.free_busy("start", "end"), "unknown")

    async def test_owner_change_after_event_list_never_returns_private_results(self):
        async def events(*args, **kwargs):
            self.change_owner()
            return {"items": [{"summary": "PRIVATE-SYNTHETIC"}]}
        self.client.list_events.side_effect = events
        with self.assertRaisesRegex(GoogleServiceError, "^stale$"):
            await self.service.list_events(self.identity, "start", "end")

    async def test_creation_needs_prior_owner_confirmation_and_exact_revision(self):
        proposal = self.proposal(confirm=False)
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "not_confirmed")
        self.client.free_busy.assert_not_awaited()
        self.client.create_event.assert_not_awaited()

    async def test_busy_or_unknown_availability_durably_requires_new_confirmation(self):
        proposal = self.proposal()
        self.client.free_busy.return_value = Availability(True, (BusyInterval(proposal.start, proposal.end),))
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "needs_reconfirmation")
        current = self.state.get_calendar(self.account, proposal.proposal_id)
        self.assertEqual((current.status, current.revision), ("awaiting", 2))
        self.client.free_busy.return_value = Availability(True)
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 1), "not_confirmed")
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 2), "not_confirmed")
        self.client.create_event.assert_not_awaited()

    async def test_insert_uses_durable_id_disabled_reminders_and_normalized_verification(self):
        proposal = self.proposal()
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "created")
        self.assertEqual(self.client.create_event.await_count, 1)
        event_id, payload = self.client.create_event.await_args.args
        self.assertEqual(event_id, proposal.event_id)
        self.assertNotIn("id", payload)
        self.assertEqual(payload["reminders"], {"useDefault": False})
        self.assertFalse(set(payload) & {"attendees", "sendUpdates", "conferenceData"})
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "created")
        self.assertEqual(self.sender.await_count, 1)
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "not_confirmed")
        self.assertEqual(self.client.create_event.await_count, 1)

    async def test_concurrent_calendar_creation_has_one_insert_and_one_notice(self):
        proposal = self.proposal()
        results = await asyncio.gather(self.service.create_confirmed(proposal.proposal_id, 1),
                                       self.new_service().create_confirmed(proposal.proposal_id, 1))
        self.assertEqual(results.count("created"), 1)
        self.assertEqual(self.client.create_event.await_count, 1)
        self.assertEqual(self.sender.await_count, 1)

    async def test_uncertain_insert_reconciles_same_id_once_without_reinsert(self):
        proposal = self.proposal()
        self.client.create_event.side_effect = GoogleError("uncertain_create")
        payload = proposal.payload
        payload.pop("id")
        payload["reminders"] = {"useDefault": False}
        self.client.get_event.side_effect = None
        self.client.get_event.return_value = self.created_event(proposal.event_id, payload)
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "created")
        self.client.get_event.assert_awaited_once_with(proposal.event_id)
        self.assertEqual(self.client.create_event.await_count, 1)
        self.assertEqual(self.sender.await_count, 1)

    async def test_uncertain_insert_not_found_or_payload_mismatch_never_notifies_or_retries(self):
        proposal = self.proposal()
        self.client.create_event.side_effect = GoogleError("uncertain_create")
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "unknown")
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "unknown")
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 1), "not_confirmed")
        self.assertEqual(self.client.create_event.await_count, 1)
        self.sender.assert_not_awaited()
        second = self.proposal(message_id=12)
        payload = second.payload
        payload.pop("id")
        payload["summary"] = "Different synthetic event"
        payload["reminders"] = {"useDefault": False}
        self.client.get_event.side_effect = None
        self.client.get_event.return_value = self.created_event(second.event_id, payload)
        self.assertEqual(await self.service.create_confirmed(second.proposal_id, 1), "unknown")
        self.sender.assert_not_awaited()

    async def test_owner_change_after_freebusy_prevents_insert(self):
        proposal = self.proposal()
        async def availability(*args, **kwargs):
            self.change_owner()
            return Availability(True)
        self.client.free_busy.side_effect = availability
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "stale")
        self.client.create_event.assert_not_awaited()
        self.sender.assert_not_awaited()

    async def test_navigation_during_freebusy_requires_fresh_confirmation(self):
        proposal = self.proposal()
        current = True
        async def availability(*args, **kwargs):
            nonlocal current
            current = False
            return Availability(True)
        self.client.free_busy.side_effect = availability
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1,
                                                             guard=lambda: current), "stale")
        stored = self.state.get_calendar(self.account, proposal.proposal_id)
        self.assertEqual((stored.status, stored.revision), ("awaiting", 2))
        self.client.create_event.assert_not_awaited()
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 1), "not_confirmed")

    async def test_navigation_after_insert_keeps_verified_result_and_owner_notice(self):
        proposal = self.proposal()
        current = True
        async def create(event_id, payload):
            nonlocal current
            current = False
            return self.created_event(event_id, payload)
        self.client.create_event.side_effect = create
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1,
                                                             guard=lambda: current), "created")
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "created")
        self.assertEqual(self.sender.await_count, 1)

    async def test_expiry_during_insert_keeps_verified_evidence_and_success_notice(self):
        proposal = self.proposal()
        async def create(event_id, payload):
            self.now = proposal.expires_at + 1
            return self.created_event(event_id, payload)
        self.client.create_event.side_effect = create
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "created")
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "created")
        self.assertEqual(self.sender.await_count, 1)

    async def test_guard_loss_immediately_before_insert_retires_claim_without_network(self):
        proposal = self.proposal()
        guard = Mock(side_effect=[True, True, False])
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1, guard=guard), "stale")
        self.client.create_event.assert_not_awaited()
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 1), "not_confirmed")

    async def test_generation_change_after_insert_prevents_success_writeback_or_notice(self):
        proposal = self.proposal()
        async def create(event_id, payload):
            self.state.configure_account(self.identity, self.account.email, verified_email=self.account.email)
            return self.created_event(event_id, payload)
        self.client.create_event.side_effect = create
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "stale")
        self.sender.assert_not_awaited()
        with closing(self.connect()) as db:
            self.assertEqual(db.execute("SELECT status FROM google_calendar_proposals").fetchone()[0], "creating")

    async def test_cancellation_during_insert_is_durable_unknown_without_reconciliation(self):
        proposal = self.proposal()
        entered = asyncio.Event()
        async def create(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        self.client.create_event.side_effect = create
        task = asyncio.create_task(self.service.create_confirmed(proposal.proposal_id, 1))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.state.get_calendar(self.account, proposal.proposal_id).status, "unknown")
        self.client.get_event.assert_not_awaited()
        self.assertEqual(await self.new_service().create_confirmed(proposal.proposal_id, 1), "not_confirmed")
        self.sender.assert_not_awaited()

    async def test_created_unclaimed_notice_recovers_after_restart_and_proposal_expiry(self):
        proposal = self.proposal()
        self.state.claim_calendar_creation(self.account, proposal.proposal_id, 1)
        self.state.finish_calendar_creation(self.account, proposal.proposal_id,
                                             event_id=proposal.event_id, outcome="created")
        self.now = proposal.expires_at + 100
        self.assertEqual(await self.new_service().start(self.profile), "ready")
        self.assertEqual(self.sender.await_count, 1)
        self.assertEqual(await self.new_service().start(self.profile), "ready")
        self.assertEqual(self.sender.await_count, 1)
        self.client.create_event.assert_not_awaited()

    async def test_uncertain_calendar_notice_never_retries_and_success_remains_visible(self):
        proposal = self.proposal()
        self.sender.side_effect = RuntimeError("PRIVATE-SYNTHETIC-DELIVERY")
        self.assertEqual(await self.service.create_confirmed(proposal.proposal_id, 1), "created")
        current = self.state.get_calendar(self.account, proposal.proposal_id)
        self.assertEqual((current.status, current.notice_state), ("created", "unknown"))
        self.assertFalse(await self.new_service().notify_calendar_created(proposal.proposal_id))
        self.assertEqual(self.sender.await_count, 1)


if __name__ == "__main__":
    unittest.main()
