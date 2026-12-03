"""Independent review regressions; synthetic inputs and mocked external I/O only."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

# Load the real HTTP boundary before the runtime fixture's isolated imports.
import test_public_file_source as public_fixture
from public_file_source import PublicFileSource, PublicFileError
import test_academic_integration as runtime_fixture
import academic_integration as bridge
from academic_collection import AcademicCollectionStore
import miniapp_voice
import video_note_audio

SOURCE = -1001888111001
RULE = {'groups':['701-151'], 'courses':['3'], 'subjects':['биохимия'], 'kinds':['экзамен']}
BODY = ('Объявление\nГруппа: 701-151\nКурс: 3\nПредмет: биохимия\nСобытие: экзамен'
        '\nДата: 15.10.2026\nВремя: 14:30\nАудитория: 202\nСтатус: назначено')


class RuntimeProbe(runtime_fixture.AcademicRuntimeTests):
    async def test_contextual_answer_is_blocked_after_source_delete(self):
        self.runtime.personalization = None
        with tempfile.TemporaryDirectory() as tmp:
            store = AcademicCollectionStore(Path(tmp)/'collection.sqlite', owner_id=101,
                owner_guard=lambda: True, private_guard=lambda _: True)
            store.configure(SOURCE, title='Synthetic', destination_id=101, enabled=True,
                rule=RULE, publishers=[900], after_id=0)
            store.grant(self.key(), source_ids=[SOURCE], groups=['701-151'], courses=['3'],
                expected_revision=store.status()['revision'])
            store.ack_memory(self.key(), store.pending_memory(self.key()))
            store.ingest(SOURCE, 1, sent_at='2026-10-10T12:00:00+03:00', text=BODY, sender_id=900)
            self.memory.ensure_dialog(self.key())
            self.memory.remember(self.key(), 900, 'assistant', 'Экзамен по биохимии 15 октября в 14:30.')
            entered, release = asyncio.Event(), asyncio.Event()
            observed = {}
            async def provider(request):
                observed['academic_context'] = request.academic_context
                observed['history_contains_academic_fact'] = any('биохимии' in text for _, text, _ in request.history)
                entered.set()
                await release.wait()
                answer = self.result()
                answer.suggested_reply = 'Экзамен 15 октября в 14:30.'
                return answer
            self.dialog_ai.side_effect = provider
            with patch.object(bridge, 'configured_store', return_value=store):
                self.runtime.academic_retrieval = lambda snapshot, text: bridge.build_academic_context(
                    snapshot, text, self.memory, lambda: True)
                await self.emit(self.event(901, text='Повтори, пожалуйста, эту дату'))
                await self.intake()
                self.advance(300)
                await asyncio.wait_for(entered.wait(), 5)
                store.delete(SOURCE, 1, at='2026-10-11T12:00:00+03:00')
                observed['pending_invalidation'] = store.pending_memory(self.key())
                release.set()
                await self.settle()
            observed['sent_replies'] = [call['text'] for call in self.replies()]
            self.assertEqual(observed['academic_context'], '')
            self.assertTrue(observed['history_contains_academic_fact'])
            self.assertIsNotNone(observed['pending_invalidation'])
            self.assertEqual(self.replies(), [])


class BoundariesProbe(unittest.IsolatedAsyncioTestCase):
    async def test_html_past_sniff_prefix_is_rejected(self):
        cases = [('document.txt', 'text/plain', b' ' * 4096),
                 ('document.pdf', 'application/pdf', b'%PDF-1.7\n' + b' ' * 4096)]
        for filename, mime, prefix in cases:
            body = prefix + b'<!doctype html><html><body><form>Login required</form></body></html>'
            public_fixture.PublicFileTests.install(self, [public_fixture.Response(
                headers={'Content-Type': mime}, chunks=(body,))])
            with self.subTest(filename=filename), self.assertRaises(PublicFileError):
                await PublicFileSource().fetch('https://example.com/' + filename)

    async def test_video_audio_path_requests_hard_limits(self):
        info = {'streams': [{'codec_type':'video', 'codec_name':'h264'},
                            {'codec_type':'audio', 'codec_name':'aac', 'channels':1, 'sample_rate':'16000'}],
                'format': {'duration':'1.0'}}
        process = AsyncMock(side_effect=[json.dumps(info).encode(), b'\0' * 32000])
        with patch.object(video_note_audio.shutil, 'which', side_effect=lambda name: 'C:/synthetic/' + name), \
                patch('mp4_preparation.prepare_mp4_async', AsyncMock(return_value=b'synthetic')), \
                patch.object(miniapp_voice, '_process', process):
            await video_note_audio.decode_video_note(b'synthetic', max_bytes=8*1024*1024, max_seconds=180)
        flags = [call.kwargs.get('video_limits', False) for call in process.await_args_list]
        self.assertEqual(flags, [True, True])


if __name__ == '__main__':
    unittest.main()
