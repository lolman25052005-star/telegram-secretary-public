"""Offline Google transport, privacy, parsing and uncertain-insert contracts."""
import asyncio
import base64
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import json
import unittest

import httpx

from google_client import (
    Availability, BusyInterval, CALENDAR_URL, GMAIL_URL, GoogleClient,
    GoogleCredentials, GoogleError, MAX_RESPONSE_BYTES, REQUIRED_SCOPES, TOKEN_URL,
)


ACCOUNT = "test-owner@example.test"
START = "2026-09-13T09:00:00Z"
END = "2026-09-13T12:00:00Z"
EVENT_ID = "a0123456789bcdef0123456789abcdef01"
PROFILE = {"emailAddress": ACCOUNT, "historyId": "101", "messagesTotal": 2, "threadsTotal": 1}
PAYLOAD = {"summary": "Synthetic appointment", "start": {"dateTime": START}, "end": {"dateTime": END}}


def credentials(**changes):
    values = dict(client_id="synthetic-client", client_secret="synthetic-secret",
                  refresh_token="synthetic-refresh", expected_account=ACCOUNT,
                  granted_scopes=REQUIRED_SCOPES)
    values.update(changes)
    return GoogleCredentials(**values)


def event(**changes):
    result = {"id": EVENT_ID, "status": "confirmed", **PAYLOAD, "reminders": {"useDefault": False}}
    result.update(changes)
    return result


def freebusy(**changes):
    result = {"timeMin": START, "timeMax": END, "calendars": {"primary": {"busy": []}}}
    result.update(changes)
    return result


class GoogleClientTests(unittest.IsolatedAsyncioTestCase):
    async def client(self, handler, *, verify=True, credential=None, **options):
        async def route(request):
            if request.url.path.endswith("/profile"):
                return httpx.Response(200, json=PROFILE)
            response = handler(request)
            return await response if hasattr(response, "__await__") else response
        client = GoogleClient(credential or credentials(), transport=httpx.MockTransport(route),
                              access_token="synthetic-access", access_token_lifetime=3600, **options)
        self.addAsyncCleanup(client.close)
        if verify:
            await client.verify_account()
        return client

    async def test_requires_verified_identity_before_mail_calendar_or_create(self):
        requests = []
        client = await self.client(lambda r: requests.append(r), verify=False)
        for call in (client.list_labels(), client.list_messages(), client.get_message("abc123"),
                     client.list_history("1"), client.list_events(START, END), client.free_busy(START, END),
                     client.create_event(EVENT_ID, PAYLOAD), client.get_event(EVENT_ID)):
            with self.assertRaisesRegex(GoogleError, "account_unverified"):
                await call
        self.assertEqual(requests, [])

    async def test_wrong_account_never_returns_profile_or_enables_data(self):
        async def route(request):
            return httpx.Response(200, json={**PROFILE, "emailAddress": "other@example.test"})
        client = GoogleClient(credentials(), transport=httpx.MockTransport(route), access_token="synthetic", access_token_lifetime=3600)
        self.addAsyncCleanup(client.close)
        with self.assertRaisesRegex(GoogleError, "account_mismatch") as error:
            await client.profile()
        self.assertNotIn("other@", str(error.exception))
        with self.assertRaisesRegex(GoogleError, "account_mismatch"):
            await client.list_messages()

    async def test_partial_scope_grant_rejected_without_network(self):
        requests = []
        client = await self.client(lambda r: requests.append(r), verify=False,
                                   credential=credentials(granted_scopes=frozenset()))
        with self.assertRaisesRegex(GoogleError, "missing_scopes"):
            await client.verify_account()
        self.assertEqual(requests, [])

    async def test_profile_is_bounded_projection(self):
        client = await self.client(lambda r: None)
        self.assertEqual(await client.profile(), PROFILE)

    async def test_credentials_repr_excludes_all_account_and_credential_values(self):
        value = credentials()
        self.assertEqual(repr(value), "GoogleCredentials()")
        with self.assertRaises(FrozenInstanceError):
            value.expected_account = "other@example.test"

    async def test_refresh_after_concurrent_401_is_singleflight(self):
        first_requests = 0
        refreshes = 0
        both_started = asyncio.Event()
        async def route(request):
            nonlocal first_requests, refreshes
            if str(request.url) == TOKEN_URL:
                refreshes += 1
                form = request.content.decode()
                self.assertIn("grant_type=refresh_token", form)
                self.assertNotIn("synthetic-refresh", str(request.url))
                return httpx.Response(200, json={"access_token": "replacement", "token_type": "Bearer", "expires_in": 3600, "scope": " ".join(REQUIRED_SCOPES)})
            if request.headers["authorization"] == "Bearer synthetic-access":
                first_requests += 1
                if first_requests == 2:
                    both_started.set()
                await both_started.wait()
                return httpx.Response(401, json={"error": "secret provider text"})
            return httpx.Response(200, json={"messages": []})
        client = await self.client(route)
        results = await asyncio.gather(client.list_messages(), client.list_messages())
        self.assertEqual(results, [{"messages": []}, {"messages": []}])
        self.assertEqual(refreshes, 1)
        self.assertEqual(first_requests, 2)

    async def test_expired_access_token_refreshes_once_for_parallel_readers(self):
        now = [0.0]
        refreshes = 0
        async def route(request):
            nonlocal refreshes
            if str(request.url) == TOKEN_URL:
                refreshes += 1
                await asyncio.sleep(0)
                return httpx.Response(200, json={"access_token": "replacement", "token_type": "Bearer", "expires_in": 3600})
            return httpx.Response(200, json={"messages": []})
        client = await self.client(route, clock=lambda: now[0])
        now[0] = 4000.0
        await asyncio.gather(*(client.list_messages() for _ in range(8)))
        self.assertEqual(refreshes, 1)

    async def test_second_401_is_not_retried(self):
        calls = []
        def route(request):
            calls.append(request.url.path)
            if str(request.url) == TOKEN_URL:
                return httpx.Response(200, json={"access_token": "replacement", "token_type": "Bearer", "expires_in": 3600})
            return httpx.Response(401, json={"error": "provider message"})
        client = await self.client(route)
        with self.assertRaisesRegex(GoogleError, "unauthorized"):
            await client.list_messages()
        self.assertEqual(len(calls), 3)

    async def test_invalid_grant_disables_connection_and_redacts_error(self):
        calls = []
        def route(request):
            calls.append(request)
            if str(request.url) == TOKEN_URL:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PRIVATE_REFRESH"})
            return httpx.Response(401)
        client = await self.client(route)
        with self.assertRaises(GoogleError) as error:
            await client.list_messages()
        self.assertEqual((error.exception.code, error.exception.status), ("invalid_grant", 400))
        self.assertNotIn("PRIVATE_REFRESH", repr(error.exception))
        with self.assertRaisesRegex(GoogleError, "invalid_grant"):
            await client.list_messages()
        self.assertEqual(len(calls), 2)

    async def test_refresh_partial_scope_or_rotation_fails_closed(self):
        for extra, code in (({"scope": "insufficient"}, "missing_scopes"),
                            ({"refresh_token": "replacement-private-token"}, "refresh_rotation_required")):
            with self.subTest(code=code):
                def route(request):
                    if str(request.url) == TOKEN_URL:
                        return httpx.Response(200, json={"access_token": "replacement", "token_type": "Bearer", "expires_in": 3600, **extra})
                    return httpx.Response(401)
                client = await self.client(route)
                with self.assertRaisesRegex(GoogleError, code):
                    await client.list_messages()
                with self.assertRaisesRegex(GoogleError, code):
                    await client.list_events(START, END)

    async def test_quota_and_5xx_are_bounded_without_internal_retries(self):
        for status, code in ((429, "quota"), (503, "unavailable"), (403, "forbidden"), (404, "not_found"), (410, "gone")):
            with self.subTest(status=status):
                calls = []
                def route(request):
                    calls.append(request)
                    return httpx.Response(status, headers={"Retry-After": "999999"}, json={"error": {"message": "PRIVATE"}})
                client = await self.client(route)
                with self.assertRaises(GoogleError) as error:
                    await client.list_history("100")
                self.assertEqual((error.exception.code, error.exception.status), (code, status))
                self.assertEqual(len(calls), 1)
                self.assertNotIn("PRIVATE", str(error.exception))

    async def test_redirect_is_not_followed_or_sent_authorization(self):
        calls = []
        def route(request):
            calls.append(request)
            return httpx.Response(302, headers={"Location": "https://evil.example.test/collect"})
        client = await self.client(route)
        with self.assertRaisesRegex(GoogleError, "http_error"):
            await client.list_messages()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].url.host, "gmail.googleapis.com")

    async def test_google_403_rate_limit_is_quota_without_provider_text(self):
        response = {"error": {"message": "PRIVATE_PROVIDER_DETAIL", "errors": [{"reason": "userRateLimitExceeded"}]}}
        client = await self.client(lambda r: httpx.Response(403, json=response))
        with self.assertRaises(GoogleError) as error:
            await client.list_messages()
        self.assertEqual((error.exception.code, error.exception.status), ("quota", 403))
        self.assertNotIn("PRIVATE", str(error.exception))

    async def test_malformed_token_response_stays_typed_and_unusable(self):
        for changes in ({"token_type": []}, {"expires_in": True}, {"access_token": "bad\x00value"}):
            def route(request):
                if str(request.url) == TOKEN_URL:
                    return httpx.Response(200, json={"access_token": "replacement", "token_type": "Bearer", "expires_in": 3600, **changes})
                return httpx.Response(401)
            client = await self.client(route)
            with self.assertRaisesRegex(GoogleError, "malformed_response"):
                await client.list_messages()

    async def test_malformed_json_and_schema_are_typed(self):
        for response in (httpx.Response(200, content=b"not JSON"), httpx.Response(200, json=[]),
                         httpx.Response(200, json={"messages": {}}),
                         httpx.Response(200, json={"messages": [{"id": "../../other"}]})):
            with self.subTest(response=response.content):
                client = await self.client(lambda r: response)
                with self.assertRaisesRegex(GoogleError, "malformed_response"):
                    await client.list_messages()

    async def test_oversized_response_is_rejected(self):
        client = await self.client(lambda r: httpx.Response(200, content=b"x" * (MAX_RESPONSE_BYTES + 1)))
        with self.assertRaisesRegex(GoogleError, "response_too_large"):
            await client.list_messages()

    async def test_invalid_ids_windows_and_page_limits_never_reach_network(self):
        requests = []
        client = await self.client(lambda r: requests.append(r))
        for call in (client.get_message("../me"), client.get_event("https://evil.test"),
                     client.list_history("1&userId=other"), client.list_messages(max_results=101),
                     client.list_messages(page_token="bad\nvalue"), client.list_messages(label_id="../INBOX"),
                     client.list_events("2026-09-13T09:00:00", END), client.list_events(END, START),
                     client.list_events(START, "2027-01-01T00:00:00Z")):
            with self.assertRaisesRegex(GoogleError, "invalid_input"):
                await call
        self.assertEqual(requests, [])

    async def test_message_pagination_and_query_are_encoded_parameters(self):
        requests = []
        def route(request):
            requests.append(request)
            return httpx.Response(200, json={"messages": [{"id": "abc123", "threadId": "def456"}], "nextPageToken": "opaque+/=", "resultSizeEstimate": 4})
        client = await self.client(route)
        result = await client.list_messages(label_id="INBOX", page_token="opaque+/=", query="is:unread from:example.test", max_results=2)
        self.assertEqual(result["nextPageToken"], "opaque+/=")
        self.assertEqual(requests[0].url.params["labelIds"], "INBOX")
        self.assertEqual(requests[0].url.params["q"], "is:unread from:example.test")
        self.assertEqual(requests[0].url.path, "/gmail/v1/users/me/messages")

    async def test_metadata_projection_drops_unapproved_headers_and_body(self):
        source = {"id": "abc123", "threadId": "def456", "labelIds": ["UNREAD"], "historyId": "100", "internalDate": "1780000000000", "snippet": "Synthetic summary", "payload": {"headers": [{"name": "Subject", "value": "Synthetic title"}, {"name": "Authentication-Results", "value": "INTERNAL"}], "body": {"data": "PRIVATE_BODY"}}, "raw": "PRIVATE_RAW"}
        requests = []
        def route(request):
            requests.append(request)
            return httpx.Response(200, json=source)
        client = await self.client(route)
        result = await client.get_message("abc123")
        self.assertEqual(result["payload"], {"headers": [{"name": "Subject", "value": "Synthetic title"}]})
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertNotIn("INTERNAL", json.dumps(result))
        self.assertEqual(requests[0].url.params["format"], "metadata")

    async def test_full_message_has_only_bounded_plain_text_no_attachments_html(self):
        def encoded(text):
            return base64.urlsafe_b64encode(text.encode()).decode()
        source = {"id": "abc123", "payload": {"mimeType": "multipart/mixed", "parts": [
            {"mimeType": "text/plain", "body": {"data": encoded("Visible text " * 2000)}},
            {"mimeType": "text/html", "body": {"data": encoded("<img src='https://evil.test'>PRIVATE_HTML")}},
            {"mimeType": "text/plain", "filename": "secret.txt", "body": {"data": encoded("PRIVATE_FILE")}},
            {"mimeType": "text/plain", "body": {"attachmentId": "private-id", "data": encoded("PRIVATE_ATTACHMENT")}},
        ]}}
        calls = []
        def route(request):
            calls.append(request)
            return httpx.Response(200, json=source)
        client = await self.client(route)
        result = await client.get_message("abc123", format="full")
        self.assertEqual(len(result["text"]), 20000)
        self.assertTrue(result["bodyTruncated"])
        self.assertFalse(result["bodyUnavailable"])
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertEqual(len(calls), 1)

    async def test_invalid_mime_and_depth_fail_typed(self):
        deep = {"mimeType": "text/plain", "body": {"data": "aGVsbG8="}}
        for _ in range(10):
            deep = {"parts": [deep]}
        for payload in ({"mimeType": "text/plain", "body": {"data": "!invalid!"}}, deep):
            client = await self.client(lambda r: httpx.Response(200, json={"id": "abc123", "payload": payload}))
            with self.assertRaisesRegex(GoogleError, "malformed_response"):
                await client.get_message("abc123", format="full")

    async def test_history_preserves_typed_changes_and_opaque_cursor(self):
        source = {"historyId": "999", "nextPageToken": "opaque=", "history": [{"id": "300", "messages": [{"id": "irrelevant"}], "messagesAdded": [{"message": {"id": "abc123", "threadId": "thread1"}}], "labelsRemoved": [{"message": {"id": "abc123"}, "labelIds": ["UNREAD"]}]}]}
        client = await self.client(lambda r: httpx.Response(200, json=source))
        result = await client.list_history("100")
        self.assertEqual(result["historyId"], "999")
        self.assertEqual(result["history"][0]["labelsRemoved"][0]["labelIds"], ["UNREAD"])
        self.assertNotIn("messages", result["history"][0])

    async def test_events_use_primary_and_utc_bounded_window(self):
        requests = []
        def route(request):
            requests.append(request)
            return httpx.Response(200, json={"items": [event(attendees=[{"email": "PRIVATE"}], htmlLink="PRIVATE")], "nextPageToken": "next="})
        client = await self.client(route)
        result = await client.list_events("2026-09-13T12:00:00+03:00", datetime(2026, 9, 13, 12, tzinfo=timezone.utc))
        self.assertEqual(requests[0].url.path, "/calendar/v3/calendars/primary/events")
        self.assertEqual(requests[0].url.params["timeMin"], START)
        self.assertEqual(requests[0].url.params["singleEvents"], "true")
        self.assertEqual(result["nextPageToken"], "next=")
        self.assertNotIn("PRIVATE", json.dumps(result))

    async def test_events_accept_all_day_and_minimal_cancelled(self):
        client = await self.client(lambda r: httpx.Response(200, json={"items": [event(start={"date": "2026-09-13"}, end={"date": "2026-09-14"}), {"id": "abcde", "status": "cancelled"}]}))
        result = await client.list_events(START, END)
        self.assertEqual(result["items"][0]["start"], {"date": "2026-09-13"})
        self.assertEqual(result["items"][1], {"id": "abcde", "status": "cancelled"})

    async def test_freebusy_contains_intervals_only_and_merges_overlap(self):
        requests = []
        source = freebusy(calendars={"primary": {"busy": [
            {"start": "2026-09-13T10:00:00Z", "end": "2026-09-13T11:00:00Z", "summary": "PRIVATE_EVENT"},
            {"start": "2026-09-13T10:30:00Z", "end": "2026-09-13T11:30:00Z", "description": "PRIVATE_DESCRIPTION"},
        ], "summary": "PRIVATE_CALENDAR"}})
        def route(request):
            requests.append(request)
            return httpx.Response(200, json=source)
        client = await self.client(route)
        result = await client.free_busy(START, END)
        self.assertEqual(result, Availability(True, (BusyInterval("2026-09-13T10:00:00Z", "2026-09-13T11:30:00Z"),)))
        self.assertNotIn("PRIVATE", repr(result))
        self.assertEqual(json.loads(requests[0].content)["items"], [{"id": "primary"}])
        self.assertEqual(requests[0].url.path, "/calendar/v3/freeBusy")
        with self.assertRaises(FrozenInstanceError):
            result.known = False

    async def test_http200_calendar_errors_are_unknown_not_free(self):
        for source in (freebusy(calendars={"primary": {"busy": [], "errors": [{"domain": "global", "reason": "notFound"}]}}),
                       freebusy(calendars={}), freebusy(calendars={"other": {"busy": []}}),
                       freebusy(calendars={"primary": {}}), freebusy(timeMax=START),
                       freebusy(calendars={"primary": {"busy": [], "errors": None}})):
            client = await self.client(lambda r: httpx.Response(200, json=source))
            result = await client.free_busy(START, END)
            self.assertFalse(result.known)
            self.assertEqual(result.busy, ())
            self.assertIsNotNone(result.reason)

    async def test_freebusy_http_error_is_unknown_and_empty_valid_result_is_known(self):
        client = await self.client(lambda r: httpx.Response(429, json={"error": "PRIVATE"}))
        self.assertEqual(await client.free_busy(START, END), Availability(False, reason="quota"))
        client = await self.client(lambda r: httpx.Response(200, json=freebusy()))
        self.assertEqual(await client.free_busy(START, END), Availability(True))

    async def test_create_strict_payload_no_invites_or_email_reminders(self):
        requests = []
        client = await self.client(lambda r: requests.append(r))
        for changes in ({"attendees": []}, {"conferenceData": {}}, {"recurrence": []}, {"id": "override"},
                        {"reminders": {"useDefault": True}},
                        {"reminders": {"useDefault": False, "overrides": [{"method": "email", "minutes": 10}]}},
                        {"start": {"dateTime": START, "privateField": "x"}}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(GoogleError, "invalid_input"):
                    await client.create_event(EVENT_ID, {**PAYLOAD, **changes})
        with self.assertRaisesRegex(GoogleError, "invalid_input"):
            await client.create_event("invalid-uuid", PAYLOAD)
        self.assertEqual(requests, [])

    async def test_create_uses_reserved_id_no_guests_and_no_default_reminders(self):
        requests = []
        def route(request):
            requests.append(request)
            return httpx.Response(200, json=event())
        client = await self.client(route)
        self.assertEqual(await client.create_event(EVENT_ID, PAYLOAD), event())
        body = json.loads(requests[0].content)
        self.assertEqual(body["id"], EVENT_ID)
        self.assertEqual(body["reminders"], {"useDefault": False})
        self.assertNotIn("attendees", body)
        self.assertEqual(requests[0].url.params["sendUpdates"], "none")
        self.assertEqual(len(requests), 1)

    async def test_insert_timeout_never_retries_and_get_reconciles_same_id(self):
        requests = []
        def route(request):
            requests.append(request)
            if request.method == "POST":
                raise httpx.ReadTimeout("PRIVATE transport diagnostics", request=request)
            return httpx.Response(200, json=event())
        client = await self.client(route)
        with self.assertRaises(GoogleError) as error:
            await client.create_event(EVENT_ID, PAYLOAD)
        self.assertEqual(error.exception.code, "uncertain_create")
        self.assertNotIn("PRIVATE", str(error.exception))
        self.assertEqual(len(requests), 1)
        result = await client.get_event(EVENT_ID)
        self.assertEqual(result["id"], EVENT_ID)
        self.assertEqual(requests[1].method, "GET")
        self.assertTrue(requests[1].url.path.endswith("/" + EVENT_ID))

    async def test_insert_http_failures_never_refresh_retry_or_generate_new_id(self):
        for response, code in ((httpx.Response(401), "unauthorized"), (httpx.Response(409), "conflict"),
                               (httpx.Response(503), "uncertain_create"), (httpx.Response(200, content=b"garbage"), "uncertain_create"),
                               (httpx.Response(200, json=event(id="unrelated")), "uncertain_create")):
            calls = []
            def route(request):
                calls.append(request)
                return response
            client = await self.client(route)
            with self.assertRaises(GoogleError) as error:
                await client.create_event(EVENT_ID, PAYLOAD)
            self.assertEqual(error.exception.code, code)
            self.assertEqual(len(calls), 1)
            self.assertEqual(json.loads(calls[0].content)["id"], EVENT_ID)

    async def test_close_prevents_further_io(self):
        calls = []
        client = await self.client(lambda r: calls.append(r))
        await client.close()
        with self.assertRaisesRegex(GoogleError, "client_closed"):
            await client.list_messages()
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
