"""Independent web/Telegram mutation lanes over synthetic SQLite; no live resources."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import dialog_memory as memory
import miniapp_auth as auth
import owner_context as context
import secretary_control as control


def digest(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


class MiniAppBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'synthetic-web-bridge.db'
        self.now = 1_800_000_000.0
        self.owner = 101
        for target in ('socket.create_connection', 'socket.socket.connect', 'socket.getaddrinfo'):
            guard = patch(target, side_effect=AssertionError('offline only'))
            guard.start()
            self.addCleanup(guard.stop)
        for module in {memory.storage, control.storage}:
            bound = patch.object(module, 'DB_PATH', self.path)
            bound.start()
            self.addCleanup(bound.stop)
        clock = patch.object(auth.time, 'time', lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        # Discovery may keep context captured under the main fixture's aliases.
        for name in ('VerifiedMiniAppIdentity', 'MiniAppCommand', 'claim_command'):
            bound = patch.object(context, name, getattr(auth, name))
            bound.start()
            self.addCleanup(bound.stop)
        memory.storage.initialize_storage()
        memory.storage.set_setting('owner_user_id', '101')
        self.identity = auth.VerifiedMiniAppIdentity(101, 999, 'S' * 43, self.now + 900)
        self.telegram = context.OwnerContextIdentity(101, 101)
        self.personal = context.OwnerContextStore(lambda: sqlite3.connect(self.path, timeout=5), lambda: self.owner)
        self.personal.initialize(self.telegram)
        self.store = memory.DialogStore(clock=lambda: self.now)
        self.key = memory.DialogKey(101, 'synthetic-connection', 202)
        self.store.ensure_dialog(self.key)

    def query(self, sql, values=()):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(sql, values).fetchall()

    def web(self, suffix='one'):
        return auth.MiniAppCommand(self.identity, 'synthetic-request-id-' + suffix)

    def change_context(self, text, expected=None, request='one'):
        return self.personal.web_change(self.identity, text, expected_digest=digest(expected),
                                        request_id=self.web(request).request_id)

    def dialog(self, command, *, snapshot=None, **options):
        before = snapshot or self.store.snapshot(self.key)
        return self.store.mutate_dialog(self.key, command,
            expected_control_revision=before.control_revision,
            expected_global_revision=before.global_revision, **options)

    def test_personal_web_cas_preserves_telegram_watermark_and_clear_order(self):
        self.assertTrue(self.personal.set_command(self.telegram, 'Telegram old', bot_id=999, message_id=10))
        before = self.query('SELECT * FROM owner_context_commands')
        self.assertTrue(self.change_context('Web replacement', 'Telegram old'))
        self.assertEqual(self.query('SELECT * FROM owner_context_commands'), before)
        self.assertFalse(self.personal.set_command(self.telegram, 'Delayed old message', bot_id=999, message_id=9))
        self.assertEqual(self.personal.get(self.identity), 'Web replacement')
        self.assertTrue(self.change_context(None, 'Web replacement', 'clear'))
        self.assertIsNone(self.personal.get(self.identity))
        self.assertEqual(self.query('SELECT * FROM owner_context_commands'), before)
        self.assertTrue(self.personal.set_command(self.telegram, 'New Telegram text', bot_id=999, message_id=11))

    def test_personal_replay_and_stale_digest_never_reapply_after_intervening_edit(self):
        self.assertTrue(self.change_context('First'))
        self.assertFalse(self.change_context('Replayed', 'First'))
        self.assertFalse(self.change_context('Stale', None, 'stale'))
        self.assertTrue(self.change_context(None, 'First', 'clear'))
        # A failed compare consumes this request ID; matching the old value later cannot revive it.
        self.assertFalse(self.change_context('Stale', None, 'stale'))
        self.assertIsNone(self.personal.get(self.identity))

    def test_personal_parallel_edits_from_same_snapshot_allow_one_writer(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda number: self.change_context(f'Choice {number}', request=str(number)), (1, 2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertIn(self.personal.get(self.identity), {'Choice 1', 'Choice 2'})
        self.assertEqual(self.query('SELECT * FROM owner_context_commands'), [])

    def test_personal_owner_revocation_before_or_inside_write_blocks_and_rolls_back(self):
        self.assertTrue(self.change_context('Original'))
        self.owner = 202
        with self.assertRaises(context.OwnerContextRejected):
            self.change_context('Denied', 'Original', 'denied')
        self.owner = 101
        def connect():
            db = sqlite3.connect(self.path)
            def trace(sql):
                if sql.startswith('INSERT INTO owner_context(owner_id,context_text)'):
                    self.owner = 202
            db.set_trace_callback(trace)
            return db
        self.personal.connect = connect
        with self.assertRaises(context.OwnerContextRejected):
            self.change_context('Revoked in transaction', 'Original', 'midflight')
        self.assertEqual(self.query('SELECT context_text FROM owner_context'), [('Original',)])
        self.assertEqual(self.query('SELECT request_id FROM miniapp_commands'), [(self.web().request_id,)])

    def test_personal_invalid_or_expired_web_identity_and_overlong_input_fail_closed(self):
        for identity in (self.telegram, replace(self.identity, user_id=202),
                         replace(self.identity, expires_at=self.now), replace(self.identity, session_id='bad')):
            with self.assertRaises(context.OwnerContextRejected):
                self.personal.web_change(identity, 'Denied', expected_digest=digest(None),
                                          request_id=self.web().request_id)
        with self.assertRaises(context.OwnerContextRejected):
            self.change_context('x' * 3001)
        self.assertIsNone(self.personal.get(self.telegram))

    def test_dialog_web_command_uses_existing_control_cas_without_telegram_watermark(self):
        old = memory.OwnerCommand(999, 101, 101, 10)
        self.assertTrue(self.dialog(old, mode='luna'))
        before = self.query('SELECT * FROM dialog_commands')
        snapshot = self.store.snapshot(self.key)
        self.assertTrue(self.dialog(self.web(), snapshot=snapshot, style='mock'))
        self.assertEqual(self.query('SELECT * FROM dialog_commands'), before)
        self.assertFalse(self.dialog(old, mode='sol'))
        self.assertFalse(self.dialog(self.web(), mode='sol'))
        self.assertFalse(self.dialog(self.web('stale'), snapshot=snapshot, mode='sol'))
        self.assertEqual(self.store.snapshot(self.key).style, 'mock')
        self.assertTrue(self.dialog(replace(old, message_id=11), mode='sol'))

    def test_dialog_options_and_list_share_one_web_claim_and_preserve_chat_order(self):
        self.assertTrue(self.store.mutate_options(memory.OwnerCommand(999, 101, 101, 10),
            expected_revision=0, mode='luna'))
        before = self.query('SELECT * FROM dialog_commands')
        self.assertTrue(self.store.mutate_options(self.web(), expected_revision=1, context_text='General'))
        self.assertFalse(self.dialog(self.web(), excluded=True))
        view, _ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(self.web('hide'), expected_revision=view.revision, through=view.through))
        view, _ = self.store.dialog_list_page(101)
        self.assertTrue(self.store.change_list_view(self.web('undo'), expected_revision=view.revision, undo=True))
        self.assertEqual(self.query('SELECT * FROM dialog_commands'), before)

    def test_dialog_revoked_owner_or_expired_session_never_changes_options(self):
        self.now += 901
        with self.assertRaises(memory.DialogMemoryError):
            self.dialog(self.web(), mode='sol')
        self.now -= 901
        memory.storage.set_setting('owner_user_id', '202')
        with self.assertRaises(memory.DialogMemoryError):
            self.dialog(self.web(), mode='sol')
        self.assertEqual(self.query('SELECT mode FROM dialog_memory'), [('auto',)])

    def test_pause_resume_web_lane_keeps_telegram_watermark_and_backlog_boundary(self):
        old = memory.OwnerCommand(999, 101, 101, 10)
        self.assertTrue(control.apply_control(old, False, now=self.now))
        before = self.query('SELECT * FROM secretary_control_commands')
        self.assertTrue(control.apply_web_control(self.identity, True, self.web().request_id, False, now=self.now + 1))
        self.assertEqual(self.query('SELECT * FROM secretary_control_commands'), before)
        self.assertTrue(control.suppress_event(self.now + 1))
        self.assertFalse(control.suppress_event(self.now + 2))
        self.assertFalse(control.apply_control(old, False, now=self.now + 3))
        self.assertFalse(control.apply_web_control(self.identity, False, self.web().request_id, True))
        self.assertTrue(control.apply_web_control(self.identity, True, self.web('same').request_id, True, now=self.now + 4))
        self.assertEqual(control.storage.get_setting('secretary_resumed_at'), str(self.now + 1))

    def test_pause_stale_compare_revocation_and_expiry_do_not_change_state(self):
        self.assertFalse(control.apply_web_control(self.identity, False, self.web().request_id, False))
        self.assertFalse(control.apply_web_control(self.identity, False, self.web().request_id, True))
        memory.storage.set_setting('owner_user_id', '202')
        self.assertFalse(control.apply_web_control(self.identity, False, self.web('revoked').request_id, True))
        memory.storage.set_setting('owner_user_id', '101')
        self.now += 901
        self.assertFalse(control.apply_web_control(self.identity, False, self.web('expired').request_id, True))
        self.assertTrue(control.enabled())

    def test_request_reuse_across_context_and_emergency_control_is_rejected(self):
        self.assertTrue(self.change_context('Synthetic'))
        self.assertFalse(control.apply_web_control(self.identity, False, self.web().request_id, True))
        self.assertTrue(control.enabled())


if __name__ == '__main__':
    unittest.main()
