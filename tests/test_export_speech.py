"""The Desktop account label cannot turn generated or forwarded text into owner style."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from archive_profiles import _ledger_schema
from dialog_memory import DialogKey
from dialog_request import DialogRequest
import export_speech as speech
from personalization import policy_prompt_data, personalization_instructions
from personalization_runtime import PersonalizedRuntimeMixin
import test_personalization as fixture


class ExportSpeechTests(unittest.TestCase):
    setUp = fixture.PersonalizationTests.setUp

    def prepare(self):
        self.store.configure_global(101, expected_revision=0, enabled=True)
        with closing(self.store.connect()) as db, db:
            _ledger_schema(db)
        chats = []
        for cid in range(204, 210):
            key = DialogKey(101, 'business-A', cid)
            self.memory.ensure_dialog(key)
            messages = []
            for mid in range(1, 8):
                text = f'Можно уточнить ваши условия {mid} для частного контакта?'
                self.store.observe_owner_style(key, mid, text)
                messages.append(dict(type='message', id=mid, from_id='user101', text=text, date_unixtime='1793700000'))
            chats.append(dict(type='personal_chat',id=cid,messages=messages))
        with closing(self.store.connect()) as db:
            owner, rows = speech.inventory(db)
        index = dict(owner=owner, sources=[list(r[:5]) for r in rows])
        return chats, index

    def build(self, chats, index):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'result.json'
            path.write_text(json.dumps({'personal_information':{'user_id':101}, 'chats':{'list':chats}}),
                            encoding='utf-8')
            return speech.build(path,index)

    def test_holdout_provenance_and_runtime_wire(self):
        chats, index = self.prepare()
        m = chats[0]['messages']
        m[0]['forwarded_from'] = 'Synthetic'
        m[1]['via_business_bot'] = 'Synthetic'
        m[2]['text_entities'] = [{'type':'blockquote','text':m[2]['text']}]
        m[3]['text'] += ' changed'
        m[4]['from_id'] = 'user204'
        m.append(dict(type='message',id=90,from_id='user101',text='Неподтверждённая запись без метки',
                      date_unixtime='1793700000'))
        pkg, report = self.build(chats, index)
        self.assertEqual(report['verified_manual'], 37)
        self.assertEqual(report['holdout_chats'], 1)
        self.assertEqual(report['training_turns']+report['holdout_turns'], 37)
        self.assertEqual(len({r[0] for r in pkg['samples']}), 5)
        self.assertNotIn('частного контакта',json.dumps(pkg,ensure_ascii=False))

        with closing(self.store.connect()) as db, db:
            n = speech.install(db,pkg)
            self.assertEqual(n, len(pkg['samples']))
            self.assertEqual(speech.install(db,pkg), n)
        policy = self.store.snapshot(self.one)
        wire = policy_prompt_data(policy)
        self.assertEqual(wire['verified_registers']['business']['question'], 100)
        self.assertEqual(wire['verified_registers']['business']['words'], 8)
        self.assertIn('Предложить вариант через «можно…»',wire['verified_registers']['business']['forms'])
        self.assertEqual(set(wire['calibrated_moves']), {'business','friendly','formal','organizer'})
        self.assertNotIn('частного контакта', json.dumps(wire, ensure_ascii=False))
        self.assertEqual(wire['special_state'], 'off')
        self.assertIn('verified_registers', personalization_instructions(wire))
        runtime = PersonalizedRuntimeMixin()
        runtime.personalization = self.store
        for stealth in (False,True):
            revision = self.store.global_settings(101).revision
            self.store.configure_global(101, expected_revision=revision, global_stealth=stealth,
                                        signature_enabled=not stealth)
            current = self.store.snapshot(self.one)
            req = runtime._personal_request(DialogRequest('Когда удобно?'),self.memory.snapshot(self.one),current,None)
            sent = json.loads(req.personalization)
            self.assertEqual(req.stealth,stealth)
            self.assertEqual(sent['verified_registers'], wire['verified_registers'])
            self.assertNotIn('частного контакта',req.payload())
        self.assertNotIn('verified_registers', policy_prompt_data(self.store.snapshot(self.other)))
        self.store.configure_adaptation(self.one, enabled=False,expected_revision=self.store.snapshot(self.one).revision)
        self.assertNotIn('verified_registers',policy_prompt_data(self.store.snapshot(self.one)))

    def test_edited_revoked_and_cleared_sources_never_remain_in_inference(self):
        chats,index = self.prepare()
        pkg,_ = self.build(chats,index)
        with closing(self.store.connect()) as db,db:
            speech.install(db,pkg)
            before = speech.profile(db,self.one,'auto')
            self.assertTrue(before)
            chat,mid,*_ = pkg['samples'][0]
            db.execute('DELETE FROM owner_speech_observations WHERE chat_id=? AND message_id=?',(chat,mid))
            self.assertIsNone(db.execute('SELECT 1 FROM export_speech_observations WHERE chat_id=? AND message_id=?',
                                         (chat,mid)).fetchone())
            db.execute('UPDATE dialog_memory SET excluded=1 WHERE chat_id=?',(chat,))
            db.execute('UPDATE dialog_memory SET excluded=0,control_revision=control_revision+1 WHERE chat_id=?',(chat,))
            self.assertLess(speech.install(db,pkg),len(pkg['samples']))
            self.assertIsNone(db.execute('SELECT 1 FROM export_speech_observations WHERE chat_id=?',(chat,)).fetchone())

    def test_prefer_an_established_dialogue_and_keep_longer_turns_visible(self):
        chats, _ = self.prepare()
        key = DialogKey(101, 'business-A', 204)
        for mid in range(20, 50):
            text = 'Уточню вопрос' if mid < 44 else 'Можно уточнить один вопрос по условиям синтетического примера?'
            self.store.observe_owner_style(key, mid, text)
            chats[0]['messages'].append(dict(type='message', id=mid, from_id='user101',
                text=text, date_unixtime='1793700000'))
        with closing(self.store.connect()) as db, db:
            owner, sources = speech.inventory(db)
            package, _ = self.build(chats[:1], dict(owner=owner, sources=[r[:5] for r in sources]))
            speech.install(db, package)
            local = speech.profile(db, key, 'business')['business']
            self.assertEqual((local['scope'], local['words']), ('dialogue', 2))
            self.assertGreater(local['words_p90'], local['words'])
            self.assertEqual(speech.profile(db, self.one, 'business'), {})
            self.assertNotIn('синтетического примера', json.dumps(local, ensure_ascii=False))

    def test_all_six_calibrated_registers_fit_with_both_history_sources(self):
        for style in (*speech.STYLES, 'auto'):
            with self.subTest(style=style):
                rules = personalization_instructions(dict(style=style, verified_registers={style: {}},
                                                          history_speech={'samples': 20}))
                self.assertIn('words_p90', rules)
                self.assertLessEqual(len(rules), 1600)
