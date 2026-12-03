import unittest
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from unittest.mock import patch
from academic_evaluation import evaluate
from academic_collection import MSK
from academic_retrieval import retrieve_organisational


class RetrievalEvaluationTests(unittest.TestCase):
    def test_review_bundle_entrypoint_runs_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory)
            source = bundle / 'source'
            synthetic = bundle / 'synthetic_data'
            source.mkdir(); synthetic.mkdir()
            project = Path(__file__).resolve().parents[1]
            for name in ('academic_collection.py', 'academic_retrieval.py', 'academic_knowledge.py',
                         'reply_style.py'):
                shutil.copyfile(project / name, source / name)
            script = synthetic / 'academic_evaluation.py'
            shutil.copyfile(project / script.name, script)
            environment = os.environ.copy()
            environment.pop('PYTHONPATH', None)
            environment['PYTHONDONTWRITEBYTECODE'] = '1'
            completed = subprocess.run([sys.executable, '-X', 'utf8', str(script)],
                cwd=bundle, env=environment, text=True, encoding='utf-8',
                capture_output=True, timeout=60, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            metrics = json.loads(completed.stdout)['metrics']
            self.assertGreaterEqual(metrics['case_count'], 80)
            self.assertGreaterEqual(metrics['recall_at_5'], .9)

    def test_at_least_80_cases_retrieval_and_abstention(self):
        result=evaluate();metrics=result['metrics']
        self.assertGreaterEqual(metrics['case_count'],80)
        self.assertGreaterEqual(metrics['recall_at_5'],.9)
        self.assertNotIn('model_calls',metrics)
        self.assertTrue(metrics['bounded_context_pass'])
        for case in result['cases']:
            with self.subTest(case=case['id'],question=case['question']):
                self.assertTrue(case['status_pass'],case)
                self.assertTrue(case['retrieval_pass'],case)

    def test_two_thousand_candidates_decode_once_and_work_deadline_is_fail_closed(self):
        fact={'group':'701-151','course':'3','day':'2026-10-12','kind':'экзамен','subject':'биохимия',
              'hour':'12:00','room':'201','status':'scheduled'}
        rows=tuple({'fact_json':json.dumps(fact),'event_key':'same','sent_at':'2026-10-11T10:00:00+03:00',
            'message_id':i+1,'source_id':-100123,'source_hash':'a'*64,'origin_link':''} for i in range(2000))
        class Store:
            def facts(self,ids):return 1,rows
            def status(self):return {'epoch':1}
        options={'source_ids':[-100123],'allowed_groups':['701-151'],'owner_guard':lambda:True,'now':datetime(2026,10,11,tzinfo=MSK)}
        with patch('academic_retrieval.json.loads',wraps=json.loads) as loads:
            result=retrieve_organisational(Store(),'Когда экзамен по биохимии?',**options)
            self.assertEqual(result['status'],'evidence')
            self.assertEqual(loads.call_count,2000)
        with patch('academic_retrieval.time.monotonic',side_effect=[0,1]):
            stopped=retrieve_organisational(Store(),'Когда экзамен по биохимии?',**options)
            self.assertEqual(stopped['status'],'search_limit')
            self.assertEqual(stopped['results'],())
