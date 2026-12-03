"""C16 private, exact-image release publication; all network/Docker calls mocked."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from scripts import publish_image


class ImagePublicationTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.folder=Path(temp.name)
        self.image='sha256:'+'a'*64
        self.digest='ghcr.io/example/secretary@sha256:'+'b'*64
        self.sha='c'*40
        self.env={'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REF':'refs/heads/fix/review',
            'GITHUB_REPOSITORY':'example/secretary','GITHUB_SHA':self.sha,'GITHUB_RUN_ID':'123',
            'GITHUB_RUN_ATTEMPT':'1','GITHUB_TOKEN':'synthetic-placeholder','GITHUB_ACTOR':'example',
            'GITHUB_STEP_SUMMARY':''}
        self.metadata={'schema_version':1,'platform':'linux/amd64','image_id':self.image,
            'repository':'example/secretary','commit_sha':self.sha,'run_id':'123','run_attempt':'1',
            'event':'workflow_dispatch'}
        for key,name in (('archive','runtime-image.tar'),('compose','compose.staging.yml')):
            raw=('synthetic '+name).encode();(self.folder/name).write_bytes(raw)
            self.metadata[key]={'name':name,'size_bytes':len(raw),'sha256':hashlib.sha256(raw).hexdigest()}
        (self.folder/'manifest.json').write_text(json.dumps(self.metadata))
        self.github=patch.object(publish_image,'_github',side_effect=self.api);self.github.start();self.addCleanup(self.github.stop)
        self.environment=patch.dict(os.environ,self.env);self.environment.start();self.addCleanup(self.environment.stop)

    def api(self,path,token,**kwargs):
        self.assertEqual(token,'synthetic-placeholder')
        if path.startswith('/repos/'):
            return {'private':True,'full_name':'example/secretary','owner':{'type':'User'}}
        return {'visibility':'private'}

    def command(self,*args,**kwargs):
        if args[:3]==('docker','image','inspect'):
            if args[4]=='{{json .RepoDigests}}':return json.dumps([self.digest])
            return self.image+' linux/amd64'
        return ''

    def test_ordinary_push_and_pr_never_publish(self):
        for event,ref in (('push','refs/heads/fix/review'),('pull_request','refs/pull/3/merge'),
                          ('push','refs/tags/release/v1')):
            with self.subTest(event=event,ref=ref),patch.dict(os.environ,{'GITHUB_EVENT_NAME':event,'GITHUB_REF':ref}),\
                    patch.object(publish_image,'_command') as command:
                with self.assertRaises(ValueError):publish_image.publish(self.folder)
                command.assert_not_called()
        self.assertTrue(publish_image.release_allowed('push','refs/heads/release/ready'))

    def test_same_tested_id_is_published_pulled_and_visibility_confirmed(self):
        with patch.object(publish_image,'_command',side_effect=self.command) as command:
            proof=publish_image.publish(self.folder)
        self.assertEqual(proof['registry_reference'],self.digest)
        self.assertTrue(proof['download_verified']);self.assertTrue(proof['private'])
        args=[call.args for call in command.call_args_list]
        self.assertIn(('docker','image','pull',self.digest),args)
        self.assertIn(('docker','image','tag',self.image,'ghcr.io/example/secretary:'+self.sha+'-123-1'),args)
        self.assertFalse(any('build' in call for call in args))
        self.assertTrue((self.folder/'registry-proof.json').exists())

    def test_public_package_refused_before_login_or_push(self):
        with patch.object(publish_image,'_github',side_effect=[self.api('/repos/', 'synthetic-placeholder'),
                {'visibility':'public'}]),patch.object(publish_image,'_command') as command:
            with self.assertRaises(ValueError):publish_image.publish(self.folder)
            command.assert_not_called()

    def test_public_repository_and_mismatched_commit_refused(self):
        with patch.object(publish_image,'_github',return_value={'private':False}),\
                patch.object(publish_image,'_command') as command:
            with self.assertRaises(ValueError):publish_image.publish(self.folder)
            command.assert_not_called()
        with patch.dict(os.environ,{'GITHUB_SHA':'d'*40}),patch.object(publish_image,'_command') as command:
            with self.assertRaises(ValueError):publish_image.publish(self.folder)
            command.assert_not_called()

    def test_download_mismatch_never_writes_success_proof(self):
        def mismatched(*args,**kwargs):
            if args[:3]==('docker','image','inspect') and args[-1]==self.digest:
                return 'sha256:'+'e'*64+' linux/amd64'
            return self.command(*args,**kwargs)
        with patch.object(publish_image,'_command',side_effect=mismatched) as command:
            with self.assertRaises(ValueError):publish_image.publish(self.folder)
        self.assertFalse((self.folder/'registry-proof.json').exists())
        self.assertIn(('docker','logout','ghcr.io'),[call.args for call in command.call_args_list])

    def test_archive_tamper_is_rejected_before_network(self):
        (self.folder/'runtime-image.tar').write_bytes(b'tampered')
        with patch.object(publish_image,'_github') as api:
            with self.assertRaises(ValueError):publish_image.publish(self.folder)
            api.assert_not_called()

    def test_workflow_no_long_lived_artifact_on_every_push(self):
        source=(Path(__file__).resolve().parents[1]/'.github/workflows/checks.yml').read_text()
        self.assertNotIn('actions/upload-artifact',source)
        self.assertIn("startsWith(github.ref, 'refs/heads/release/')",source)
        self.assertIn('packages: write',source)
