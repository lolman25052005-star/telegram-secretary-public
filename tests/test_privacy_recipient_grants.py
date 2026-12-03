from test_privacy_vault import PrivacyVaultTests
from privacy_vault import PrivacyError


class RecipientGrantTests(PrivacyVaultTests):
    def test_group_alone_never_opens_facts_then_explicit_selection_and_revoke(self):
        fact = self.fact(ids=())
        self.enable(trusted_group='my_students')
        self.assertEqual(self.vault.snapshot(self.one).facts, ())
        self.enable(trusted_group='my_students', allowed_fact_ids=[fact])
        lease = self.vault.snapshot(self.one)
        self.assertEqual([f.fact_id for f in lease.facts], [fact])
        self.assertFalse(self.vault.snapshot(self.two).facts)
        self.enable(trusted_group='other_students', allowed_fact_ids=[])
        self.assertFalse(self.vault.is_current(lease))
        self.assertFalse(self.vault.snapshot(self.one).facts)

    def test_foreign_fact_rejected_atomically(self):
        fact = self.fact()
        revision = self.revision()
        foreign, _ = self.vault.put_fact(101,'connection-B',label='Other',text='Other',level='selected',
                                        expected_revision=revision)
        revision = self.revision()
        with self.assertRaises(PrivacyError):
            self.enable(allowed_fact_ids=[fact,foreign])
        self.assertEqual(revision, self.revision())
        self.assertFalse(self.vault.snapshot(self.one).stealth)

    def test_omitted_selection_preserves_grants(self):
        fact = self.fact()
        self.enable(trusted_group='personal')
        self.assertEqual([f.fact_id for f in self.vault.snapshot(self.one).facts], [fact])

    def test_public_fact_cannot_be_submitted_as_private_grant(self):
        fact = self.fact(level='public', ids=())
        with self.assertRaises(PrivacyError):
            self.enable(allowed_fact_ids=[fact])
