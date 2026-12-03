"""Owner-scoped timing CAS and inheritance, using only synthetic SQLite."""
from contextlib import closing
import sqlite3
import json
import unittest

import test_personalization as fixture
from personalization import PersonalizationStore, PersonalizationError, TIMING_FIELDS
from dialog_memory import DialogKey


class ReplyTimingTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp
    draft = fixture.PersonalizationTests.draft

    def global_change(self, **changes):
        prior = self.store.global_reply_timing(101)
        return self.store.configure_reply_timing(101, expected_revision=prior.revision,
            expected_effective=prior, changes=changes)

    def local_change(self, key=None, **changes):
        key = key or self.one
        prior = self.store.reply_timing(key)
        return self.store.configure_dialog_timing(key, expected_revision=prior.revision,
            expected_global_revision=prior.global_revision, expected_effective=prior, changes=changes)

    def test_read_preserves_unconfigured_legacy_and_creates_no_settings_rows(self):
        settings = self.store.global_reply_timing(101)
        self.assertFalse(settings.configured)
        self.assertEqual((settings.normal_wait_seconds, settings.stealth_wait_seconds, settings.burst_seconds), (300,120,6))
        self.assertTrue(settings.auto_enabled)
        with closing(self.store.connect()) as db:
            for table in ('reply_timing_global','reply_timing_dialog','personalization_global'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0], 0)

    def test_preserves_existing_global_waits_and_legacy_collection_delay(self):
        self.store.configure_global(101, expected_revision=0, enabled=True,
                                    normal_wait_seconds=470, stealth_wait_seconds=80)
        self.memory.snapshot(self.one)
        with closing(self.store.connect()) as db, db:
            db.execute('INSERT INTO dialog_options(owner_id,delay_seconds) VALUES(101,4.5)')
        prior = self.store.global_reply_timing(101)
        self.assertTrue(prior.configured)
        self.assertEqual((prior.normal_wait_seconds,prior.stealth_wait_seconds,prior.burst_seconds),(470,80,4.5))
        changed = self.global_change(auto_enabled=False)
        self.assertEqual((changed.normal_wait_seconds,changed.stealth_wait_seconds,changed.burst_seconds),(470,80,4.5))

    def test_zero_is_enabled_no_artificial_delay_and_off_is_separate(self):
        settings = self.global_change(normal_wait_seconds=0, stealth_wait_seconds=0, burst_seconds=0)
        self.assertTrue(settings.configured); self.assertTrue(settings.auto_enabled)
        self.assertEqual(settings.activated_at, self.now)
        self.assertFalse(self.global_change(auto_enabled=False).auto_enabled)

    def test_manual_pause_sidecar_preserves_old_schema_and_strict_override_json(self):
        untouched = self.store.global_reply_timing(101)
        self.assertEqual((untouched.normal_owner_pause_seconds, untouched.stealth_owner_pause_seconds), (0, 0))
        self.assertFalse(untouched.configured)
        changed = self.global_change(normal_owner_pause_seconds=900, stealth_owner_pause_seconds=0)
        local = self.local_change(normal_owner_pause_seconds=30, stealth_owner_pause_seconds=15)
        self.assertEqual((local.normal_owner_pause_seconds, local.stealth_owner_pause_seconds), (30, 15))
        with closing(self.store.connect()) as db, db:
            columns = [r[1] for r in db.execute('PRAGMA table_info(reply_timing_global)')]
            self.assertEqual(len(columns), 7)  # Previous image writes seven positional values.
            config = json.loads(db.execute('SELECT config FROM reply_timing_dialog').fetchone()[0])
            self.assertEqual(set(config), {'auto_enabled','normal_wait_seconds','stealth_wait_seconds','burst_seconds'})
            self.assertEqual(db.execute('SELECT COUNT(*) FROM reply_timing_owner_pauses').fetchone()[0], 2)
            # Actual old insert shape remains executable; it knows no sidecar.
            db.execute('INSERT OR REPLACE INTO reply_timing_global VALUES(?,?,?,?,?,?,?)',
                       (101, changed.revision + 1, 1, 300, 120, 6, self.now))
        self.assertEqual(self.store.global_reply_timing(101).normal_owner_pause_seconds, 900)
        self.local_change(normal_owner_pause_seconds=None, stealth_owner_pause_seconds=None)
        inherited = self.store.reply_timing(self.one)
        self.assertEqual((inherited.normal_owner_pause_seconds, inherited.stealth_owner_pause_seconds), (900, 0))
        self.assertEqual(self.store.reply_timing(self.two).stealth_owner_pause_seconds, 0)

    def test_manual_pause_validation_cas_and_restart(self):
        for field in ('normal_owner_pause_seconds', 'stealth_owner_pause_seconds'):
            for value in (-1, 3601, True, 0.5, None):
                with self.subTest(field=field, value=value), self.assertRaises(PersonalizationError):
                    self.global_change(**{field:value})
        before = self.store.reply_timing(self.one)
        self.global_change(normal_owner_pause_seconds=3600, stealth_owner_pause_seconds=0)
        self.assertFalse(self.store.reply_timing_current(before))
        selected = self.local_change(stealth_owner_pause_seconds=20)
        restarted = PersonalizationStore(connect=self.store.connect, clock=lambda:self.now)
        self.assertEqual(restarted.reply_timing(self.one), selected)

    def test_per_person_overrides_and_null_reset_are_owner_connection_chat_scoped(self):
        self.global_change(normal_wait_seconds=80,burst_seconds=4)
        local = self.local_change(normal_wait_seconds=0,burst_seconds=0,auto_enabled=False)
        self.assertEqual((local.normal_wait_seconds,local.burst_seconds,local.auto_enabled),(0,0,False))
        for key in (self.two,self.other):
            other=self.store.reply_timing(key)
            self.assertEqual((other.normal_wait_seconds,other.burst_seconds,other.auto_enabled),(80,4,True))
        restored = self.local_change(**dict.fromkeys(TIMING_FIELDS))
        self.assertEqual((restored.normal_wait_seconds,restored.burst_seconds,restored.auto_enabled),(80,4,True))
        self.assertTrue(all(v is None for v in restored.overrides.values()))

    def test_global_off_cannot_be_bypassed_by_per_person_true(self):
        self.local_change(auto_enabled=True)
        self.global_change(auto_enabled=False)
        self.assertFalse(self.store.reply_timing(self.one).auto_enabled)
        self.assertTrue(self.store.reply_timing(self.one).overrides['auto_enabled'])

    def test_bad_types_ranges_and_extra_fields_reject_before_writes(self):
        bad = ({},{'auto_enabled':1},{'auto_enabled':None},{'normal_wait_seconds':True},
               {'normal_wait_seconds':-1},{'normal_wait_seconds':3601},{'stealth_wait_seconds':1.5},
               {'burst_seconds':61},{'burst_seconds':float('nan')},{'signature_enabled':False})
        for changes in bad:
            with self.subTest(changes=changes), self.assertRaises(PersonalizationError):
                self.global_change(**changes)
        self.assertEqual(self.store.global_reply_timing(101).revision,0)

    def test_effective_compare_prevents_stale_inherited_defaults_even_with_same_raw_revision(self):
        old=self.store.reply_timing(self.one)
        self.store.configure_global(101,expected_revision=0,normal_wait_seconds=470)
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.configure_dialog_timing(self.one,expected_revision=old.revision,
                expected_global_revision=old.global_revision,expected_effective=old,changes={'burst_seconds':2})

    def test_global_change_invalidates_leases_and_global_cas_for_local_write(self):
        old=self.store.reply_timing(self.one)
        self.global_change(burst_seconds=3)
        self.assertFalse(self.store.reply_timing_current(old))
        with self.assertRaisesRegex(PersonalizationError,'stale'):
            self.store.configure_dialog_timing(self.one,expected_revision=0,expected_global_revision=0,
                                               changes={'normal_wait_seconds':0})

    def test_one_person_change_does_not_invalidate_other_person_or_connection(self):
        same = self.store.reply_timing(self.one)
        others = [self.store.reply_timing(k) for k in (self.two,self.other)]
        self.local_change(burst_seconds=1)
        self.assertFalse(self.store.reply_timing_current(same))
        self.assertTrue(all(self.store.reply_timing_current(item) for item in others))

    def test_off_keeps_personal_policy_and_owner_draft_authority(self):
        self.store.configure_global(101,expected_revision=0,enabled=True)
        policy=self.store.snapshot(self.one); draft=self.draft()
        self.global_change(auto_enabled=False)
        self.local_change(auto_enabled=False)
        self.assertTrue(self.store.policy_current(policy));self.assertTrue(self.store.is_current(draft))
        self.store.claim_send(draft)

    def test_owner_change_and_unknown_mutation_are_denied_without_access_expansion(self):
        for key in (DialogKey(999,'business-A',202),DialogKey(101,'business-A',404)):
            with self.assertRaises(PersonalizationError):
                self.local_change(key,normal_wait_seconds=0)
        old=self.store.reply_timing(self.one)
        fixture.storage.set_setting('owner_user_id','999')
        self.assertFalse(self.store.reply_timing_current(old))

    def test_restart_preserves_activation_boundary_and_override(self):
        self.global_change(normal_wait_seconds=0)
        self.now+=3
        selected=self.local_change(stealth_wait_seconds=7)
        restarted=PersonalizationStore(connect=self.store.connect,clock=lambda:self.now)
        self.assertEqual(restarted.reply_timing(self.one),selected)
        self.assertEqual(selected.activated_at,self.now)
