"""N11/H10 coverage of fabricated formats and independent pinned policy use."""
from pathlib import Path
import re
import tempfile
import tomllib
import unittest
from unittest.mock import patch
from scripts import check


class SecretPolicyTests(unittest.TestCase):
    def test_required_synthetic_credential_formats_match_specific_rules(self):
        policy=tomllib.loads((Path(__file__).resolve().parents[1]/'.gitleaks.toml').read_text())
        rules={item['id']:re.compile(item['regex']) for item in policy['rules']}
        values={'secretary-xai-key':'xai-'+'Q8m7N6p5R4s3T2u1'*4,
                'secretary-google-refresh-token':'1//0'+'a9B8c7D6e5F4g3H2'*5,
                'secretary-google-access-token':'ya29.'+'A1b2C3d4E5f6G7h8'*5,
                'secretary-google-client-secret':'GOCSPX-'+'A1b2C3d4E5f6G7h8'*2}
        for name,value in values.items():
            with self.subTest(rule=name):self.assertIsNotNone(rules[name].search(value))

    def test_candidate_policy_cannot_replace_pinned_policy_or_its_history_scan(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);binary=root/'.tools'/('gitleaks.exe' if check.sys.platform=='win32' else 'gitleaks')
            binary.parent.mkdir();binary.touch()
            captured=[]
            def run(command,**kwargs):
                cfg=Path(command[command.index('--config')+1]).read_bytes()
                captured.append((command,cfg))
            with patch.object(check,'ROOT',root),patch.object(check,'files',return_value=[('.gitleaks.toml',b'candidate')]),\
                    patch.object(check,'git',return_value=b'trusted') as git,patch.object(check.subprocess,'run',side_effect=run):
                (root/'.gitleaks.toml').write_bytes(b'candidate')
                check.security(history=True,trusted_revision='a'*40)
            git.assert_called_once_with('show','a'*40+':.gitleaks.toml')
            trusted=[command for command,config in captured if config==b'trusted']
            self.assertEqual(len(trusted),2)
            self.assertEqual({command[1] for command in trusted},{'dir','git'})
            self.assertTrue(all('--ignore-gitleaks-allow' in command for command in trusted))

    def test_mutable_policy_reference_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root=Path(td);binary=root/'.tools'/('gitleaks.exe' if check.sys.platform=='win32' else 'gitleaks')
            binary.parent.mkdir();binary.touch()
            with patch.object(check,'ROOT',root),patch.object(check,'files',return_value=[]):
                with self.assertRaises(RuntimeError):check.security(trusted_revision='main')
