"""Synthetic Telegram HMAC vectors, session limits and durable action replay checks."""
from contextlib import closing
from dataclasses import replace
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import miniapp_auth as auth
from miniapp_state import WebState, fingerprint

TOKEN = 'synthetic-no-live-token'
STAMP = 1_800_000_000


def signed(*, user=101, stamp=STAMP, query='synthetic-query', extra=None, user_json=None):
    values = {'auth_date': str(stamp), 'query_id': query,
              'user': user_json or json.dumps({'id': user, 'first_name': 'Test'}, separators=(',', ':'))}
    values.update(extra or {})
    check = '\n'.join(key + '=' + value for key, value in sorted(values.items()))
    key = hmac.digest(b'WebAppData', TOKEN.encode(), 'sha256')
    values['hash'] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


class MiniAppAuthTests(unittest.TestCase):
    def setUp(self):
        self.now, self.owner = float(STAMP), 101
        self.sessions = auth.Sessions(TOKEN, 999, lambda: self.owner, clock=lambda: self.now)

    def rejected(self, raw, code='unauthorized'):
        with self.assertRaises(auth.MiniAppError) as caught:
            self.sessions.exchange(raw)
        self.assertEqual(caught.exception.code, code)

    def test_frozen_hmac_vector_and_original_owner_identity(self):
        vector = ('auth_date=1800000000&query_id=synthetic-query&'
                  'user=%7B%22id%22%3A101%2C%22first_name%22%3A%22Test%22%7D&'
                  'hash=591b2f6b1cc14ef84f346232e5e51d0507b43a84e687e0a42a840f55041ae018')
        token, csrf = self.sessions.exchange(vector)
        identity = self.sessions.get(token, csrf)
        self.assertEqual((identity.user_id, identity.bot_id), (101, 999))
        self.assertEqual(identity.expires_at, self.now + 900)
        self.assertNotIn(token, repr(identity))
        self.assertEqual(len(csrf), 43)

    def test_changed_hash_user_fields_or_secret_key_fail_closed(self):
        raw = signed()
        self.rejected(raw[:-1] + ('0' if raw[-1] != '0' else '1'))
        self.rejected(raw.replace('%3A101', '%3A202'))
        self.sessions._token = 'different-synthetic-key'
        self.rejected(raw)

    def test_valid_signature_does_not_authorize_other_owner_bot_or_group(self):
        for raw in (signed(user=202), signed(user=True),
                    signed(user_json='{"id":101,"is_bot":true}'),
                    signed(extra={'chat_type': 'group'})):
            self.rejected(raw)
        self.owner = 0
        self.rejected(signed(user=0))

    def test_expired_future_and_boundary_auth_dates(self):
        self.rejected(signed(stamp=STAMP-301))
        self.rejected(signed(stamp=STAMP+31))
        for stamp in (STAMP-300, STAMP+30):
            self.sessions.exchange(signed(stamp=stamp))

    def test_duplicate_outer_and_nested_fields_and_malformed_encoding_are_denied(self):
        for raw in (signed() + '&user=%7B%22id%22%3A101%7D', signed() + '&hash=' + 'a'*64,
                    signed(user_json='{"id":202,"id":101}'),
                    signed() + '&x=%QQ', 'a=' + '%FF', 'a=' * 9000,
                    signed(extra={'bad\nkey': 'synthetic'})):
            self.rejected(raw)

    def test_bot_hmac_includes_the_new_signature_field(self):
        raw = signed(extra={'signature': 'synthetic-public-signature'})
        token, _ = self.sessions.exchange(raw)
        self.assertEqual(self.sessions.get(token).user_id, 101)
        other = auth.Sessions(TOKEN, 999, lambda: 101, clock=lambda: self.now)
        with self.assertRaises(auth.MiniAppError):
            other.exchange(raw.replace('synthetic-public-signature', 'changed'))

    def test_exact_init_data_replay_and_session_expiry_are_rejected(self):
        token, _ = self.sessions.exchange(signed())
        self.rejected(signed(), 'expired_session')
        self.now += 900
        with self.assertRaises(auth.MiniAppError):
            self.sessions.get(token)
        self.rejected(signed())

    def test_same_cookie_and_exact_init_data_resume_original_lease(self):
        raw = signed()
        token, csrf = self.sessions.exchange(raw)
        original = self.sessions.get(token)
        self.now += 400  # New issuance would now fail the five-minute auth window.
        self.assertEqual(self.sessions.exchange(raw, existing_token=token), (token, csrf))
        self.assertIs(self.sessions.get(token), original)
        self.assertEqual(original.expires_at, STAMP + self.sessions.TTL)
        self.assertEqual(len(self.sessions._sessions), 1)
        self.now = float(STAMP + self.sessions.TTL - 1)
        self.assertEqual(self.sessions.exchange(raw, existing_token=token), (token, csrf))
        self.now += 1
        with self.assertRaises(auth.MiniAppError):
            self.sessions.exchange(raw, existing_token=token)

    def test_cookie_cannot_resume_other_signed_launch_or_semantically_equal_raw(self):
        first, second = signed(query='first'), signed(query='second')
        first_token, _ = self.sessions.exchange(first)
        second_token, _ = self.sessions.exchange(second)
        for cookie, raw in ((None, first), ('F' * 43, first), (second_token, first),
                            (first_token, '&'.join(reversed(first.split('&'))))):
            with self.assertRaises(auth.MiniAppError) as caught:
                self.sessions.exchange(raw, existing_token=cookie)
            self.assertEqual(caught.exception.status, 401)
        self.assertEqual(len(self.sessions._sessions), 2)

    def test_resume_requires_nonempty_exact_raw_and_current_owner(self):
        raw = signed()
        token, _ = self.sessions.exchange(raw)
        for changed in ('', None, '\ud800', raw.replace('synthetic-query', 'tampered'),
                        signed(user=202, query='different-user')):
            with self.assertRaises(auth.MiniAppError) as caught:
                self.sessions.exchange(changed, existing_token=token)
            self.assertEqual(caught.exception.status, 401)
        self.owner = 202
        with self.assertRaises(auth.MiniAppError) as caught:
            self.sessions.exchange(raw, existing_token=token)
        self.assertEqual(caught.exception.code, 'unauthorized')

    def test_different_fresh_valid_launch_uses_full_issuance_with_new_cookie(self):
        previous, _ = self.sessions.exchange(signed())
        self.now += 100
        fresh = signed(stamp=int(self.now), query='new-authorized-launch')
        token, _ = self.sessions.exchange(fresh, existing_token=previous)
        self.assertNotEqual(token, previous)
        self.assertEqual(self.sessions.get(previous).expires_at, STAMP + 900)
        self.assertEqual(self.sessions.get(token).expires_at, self.now + 900)
        self.assertEqual(len(self.sessions._sessions), 2)
        with self.assertRaises(auth.MiniAppError):
            self.sessions.exchange(fresh, existing_token=previous)

    def test_restart_does_not_resume_lease_from_only_cookie_and_old_raw(self):
        raw = signed()
        token, _ = self.sessions.exchange(raw)
        self.now += 400
        restarted = auth.Sessions(TOKEN, 999, lambda: self.owner, clock=lambda: self.now)
        with self.assertRaises(auth.MiniAppError):
            restarted.exchange(raw, existing_token=token)
        self.assertFalse(restarted._sessions)

    def test_revoked_owner_session_and_non_ascii_csrf_have_fixed_errors(self):
        token, csrf = self.sessions.exchange(signed())
        for invalid in ('', 'неверный', csrf[:-1] + ('A' if csrf[-1] != 'A' else 'B')):
            with self.assertRaises(auth.MiniAppError) as caught:
                self.sessions.get(token, invalid)
            self.assertEqual(caught.exception.code, 'forbidden')
        self.owner = 202
        with self.assertRaises(auth.MiniAppError) as caught:
            self.sessions.get(token, csrf)
        self.assertEqual(caught.exception.code, 'unauthorized')

    def test_malformed_tokens_and_identity_expiry_values_are_denied(self):
        for token in (None, [], {}, 'short', 'я'*43):
            with self.assertRaises(auth.MiniAppError):
                self.sessions.get(token)
        identity = auth.VerifiedMiniAppIdentity(101, 999, 'S'*43, self.now+900)
        for value in (float('nan'), float('inf'), True, self.now, self.now+1801):
            self.assertFalse(replace(identity, expires_at=value).valid(101, self.now))

    def test_session_and_auth_attempt_limits_are_bounded_and_expire(self):
        tokens=[]
        for number in range(8):
            tokens.append(self.sessions.exchange(signed(query=str(number)))[0])
        self.sessions.exchange(signed(query='ninth'))
        self.assertEqual(len(self.sessions._sessions),8)
        with self.assertRaises(auth.MiniAppError):self.sessions.get(tokens[0])
        self.now += 901
        self.sessions.exchange(signed(stamp=int(self.now), query='new-session'))
        self.assertEqual(len(self.sessions._sessions), 1)
        attempts = auth.Sessions(TOKEN, 999, lambda: 101, clock=lambda: self.now)
        raw = signed(stamp=int(self.now), query='owner-limit')
        token, _ = attempts.exchange(raw)
        for _ in range(19):
            attempts.exchange(raw, existing_token=token)
        with self.assertRaises(auth.MiniAppError) as caught:
            attempts.exchange(raw, existing_token=token)
        self.assertEqual(caught.exception.code, 'rate_limited')
        self.assertEqual(len(attempts._attempts), 20)
        self.now += 61
        attempts.exchange(raw, existing_token=token)

    def test_unsigned_attempts_cannot_starve_the_owner_login(self):
        for _ in range(40):
            self.rejected('bad')
            self.rejected(signed(user=202, query='other-owner'))
        self.assertEqual(self.sessions._attempts, [])
        token, csrf = self.sessions.exchange(signed(query='owner-after-noise'))
        self.assertEqual(self.sessions.get(token, csrf).user_id, 101)


class MiniAppWebStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'synthetic-actions.db'
        self.owner, self.now = 101, float(STAMP)
        clock = patch.object(auth.time, 'time', lambda: self.now)
        clock.start(); self.addCleanup(clock.stop)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT)')
            db.execute("INSERT INTO settings VALUES('owner_user_id','101')")
        self.state = WebState(self.path, lambda: self.owner)
        self.identity = auth.VerifiedMiniAppIdentity(101, 999, 'S'*43, self.now+900)

    def claim(self, number=0, *, action='context.save', payload=None, version=0):
        return self.state.claim(self.identity, f'synthetic-request-{number:08}', action,
                                {'text': 'SYNTHETIC_PRIVATE_BODY'} if payload is None else payload, version)

    def test_action_replay_conflicting_payload_and_reopen_never_repeat_work(self):
        self.claim()
        for payload, code in ((None, 'already_attempted'), ({'text': 'different'}, 'conflict')):
            with self.assertRaises(auth.MiniAppError) as caught: self.claim(payload=payload)
            self.assertEqual(caught.exception.code, code)
        self.state.finish(self.identity, 'synthetic-request-00000000')
        self.state = WebState(self.path, lambda: self.owner)
        with self.assertRaises(auth.MiniAppError): self.claim()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertNotIn('SYNTHETIC_PRIVATE_BODY', ' '.join(db.iterdump()))

    def test_action_limiter_counts_attempted_not_just_finished_actions(self):
        for number in range(30): self.claim(number)
        with self.assertRaises(auth.MiniAppError) as caught: self.claim(31)
        self.assertEqual(caught.exception.code, 'rate_limited')
        self.now += 61
        self.claim(31)

    def test_daily_ask_cap_and_expired_ledger_cleanup(self):
        for number in range(50):
            self.now = float(STAMP) + number * 3
            self.claim(number, action='ask')
        with self.assertRaises(auth.MiniAppError) as caught: self.claim(51, action='ask')
        self.assertEqual(caught.exception.code, 'rate_limited')
        self.now += 86401
        self.identity = replace(self.identity, expires_at=self.now+900)
        self.claim(51, action='ask')

    def test_confirmations_bound_session_payload_revision_and_one_time_use(self):
        token = self.state.confirmation(self.identity, 'context.clear', {'scope':'personal'}, 3)
        self.assertIsNone(self.state.confirmation(self.identity, 'context.clear',
            {'scope':'personal', 'confirmation_token':token}, 3))
        with self.assertRaises(auth.MiniAppError):
            self.state.confirmation(self.identity, 'context.clear', {'scope':'personal','confirmation_token':token}, 3)
        for changed in ({'scope':'business'}, {'scope':'personal'}):
            token = self.state.confirmation(self.identity, 'context.clear', {'scope':'personal'}, 3)
            with self.assertRaises(auth.MiniAppError):
                self.state.confirmation(self.identity, 'context.clear', {**changed,'confirmation_token':token}, 4)
        token = self.state.confirmation(self.identity, 'context.clear', {}, 0)
        other = replace(self.identity, session_id='T'*43)
        with self.assertRaises(auth.MiniAppError):
            self.state.confirmation(other, 'context.clear', {'confirmation_token':token}, 0)

    def test_confirmation_expiry_and_capacity(self):
        tokens = [self.state.confirmation(self.identity, 'context.clear', {}, n) for n in range(30)]
        with self.assertRaises(auth.MiniAppError): self.state.confirmation(self.identity, 'context.clear', {}, 31)
        self.now += 120
        with self.assertRaises(auth.MiniAppError):
            self.state.confirmation(self.identity, 'context.clear', {'confirmation_token':tokens[0]}, 0)

    def test_owner_revoke_db_change_and_expiry_fail_closed(self):
        self.owner = 202
        with self.assertRaises(auth.MiniAppError): self.claim()
        with self.assertRaises(auth.MiniAppError): self.state.confirmation(self.identity, 'context.clear', {}, 0)
        self.owner = 101
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE settings SET value='202' WHERE key='owner_user_id'")
        with self.assertRaises(auth.MiniAppError): self.claim()
        self.now += 900
        with self.assertRaises(auth.MiniAppError): self.claim()

    def test_fingerprint_rejects_nan_private_errors_and_overlarge_payload(self):
        for value in (float('nan'), {'text':'x'*32769}, {'x':'\ud800'}):
            with self.assertRaises(auth.MiniAppError) as caught: fingerprint(value)
            self.assertEqual(str(caught.exception), 'invalid_request')


if __name__ == '__main__': unittest.main()
