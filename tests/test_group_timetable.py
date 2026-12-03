"""Private-group timetable routing and atomic semester replacement, synthetic inputs."""
import copy
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from group_schedule_install import publish, parse_snapshot
from group_schedule_source import MOSCOW
from group_timetable import direct_timetable, timetable_for, teachers_for


class Directory:
    revision = 1
    allow = True

    def academic_membership(self, owner, chat, categories):
        return self.revision, categories if self.allow and (owner, chat) == (10, 20) else ()


class GroupTimetableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'group.json'
        self.env = patch.dict(os.environ, STUDY_GROUP_TIMETABLE=str(self.path), STUDY_OWN_GROUP_CATEGORY_ID='group')
        self.env.start()
        self.addCleanup(self.env.stop)
        self.directory = Directory()
        self.key = SimpleNamespace(owner_id=10, chat_id=20)
        self.moment = datetime(2026, 11, 8, 22, tzinfo=MOSCOW)
        self.raw = {'semester': {'start': '2026-10-13', 'end':'2027-01-21'},
                    'source': {'label': 'ЛКО', 'updated_at': '2026-10-13T10:00:00+03:00'},
                    'lessons': [{'id':'one','date':'2026-11-09','start':'09:00','end':'10:30',
                                 'group':'Наша группа','title':'Патофизиология','type':'Экзамен',
                                 'teacher':'Синтетиков И.И.','room':'405','address':'Учебный корпус 2'}]}
        self.path.write_text(json.dumps(self.raw),encoding='utf-8')

    def answer(self, query):
        return timetable_for(self.key, query, self.directory, moment=self.moment)

    def test_tomorrow_in_moscow_and_revocation(self):
        answer = self.answer('Можешь подсказать, какие завтра пары?')
        self.assertTrue(answer.standalone)
        for part in ('09.11.2026','09:00','405','Синтетиков','Учебный корпус 2','ЛКО','13.10.2026'):
            self.assertIn(part, answer.text)
        self.assertTrue(answer.current())
        self.directory.revision += 1
        self.assertFalse(answer.current())

    def test_wrong_group_and_personal_calendar_are_never_used(self):
        self.assertIsNone(self.answer('Ты завтра свободен в 11?'))
        self.assertIsNone(self.answer('Какое расписание группы 701-152 на завтра?'))
        self.assertIsNone(self.answer('Когда экзамен по философии?'))
        self.directory.allow = False
        self.assertIsNone(self.answer('Какие завтра пары?'))

    def test_colloquial_and_elliptical_group_questions(self):
        for phrase in ('Что у нас завтра по парам?', 'Какие пары завтра?', 'Завтра что по парам?',
                       'Что завтра по учебе?', 'Что по учёбе у нас на 9 ноября?',
                       'Бро, подскажи, что завтра по парам?', 'Завтра по парам?', 'Что по парам 09.11.2026?'):
            with self.subTest(phrase=phrase):
                result=direct_timetable(self.key,phrase,self.directory,moment=self.moment)
                self.assertTrue(result.standalone)
                self.assertIn('Синтетиков',result.text)
                self.assertIn('09.11.2026',result.text)
        self.assertIn('08.11.2026',self.answer('По парам?').text)

    def test_first_pair_keeps_parallel_subgroups_and_excludes_later_lessons(self):
        row=self.raw['lessons'][0]
        self.raw['lessons'] += [dict(row,id='two',start='11:00',end='12:30',room='999'),
                                dict(row,id='parallel',room='406',subgroup='2')]
        self.path.write_text(json.dumps(self.raw),encoding='utf-8')
        text=direct_timetable(self.key,'Во сколько завтра первая пара?',self.directory,moment=self.moment).text
        self.assertIn('09:00',text)
        self.assertIn('405',text)
        self.assertIn('406',text)
        self.assertNotIn('999',text)

    def test_revoked_student_access_stops_a_prepared_timetable(self):
        phrase='Что у нас завтра по парам?'
        result=direct_timetable(self.key,phrase,self.directory,moment=self.moment)
        self.assertIn('расписанию группы 701-151',result.text)
        self.assertIn('405',result.text)
        self.assertTrue(result.current())
        self.directory.allow=False
        self.assertFalse(result.current())
        question=direct_timetable(self.key,phrase,self.directory,moment=self.moment)
        self.assertIn('номер группы',question.text)
        self.assertNotIn('405',question.text)

    def test_other_groups_or_personal_meetings_do_not_use_lko(self):
        for phrase in ('Что у группы 701-152 завтра по парам?', 'Какие пары у другой группы завтра?'):
            with self.subTest(phrase=phrase):
                result=direct_timetable(self.key,phrase,self.directory,moment=self.moment)
                self.assertNotIn('405',result.text)
                self.assertNotIn('нашей группы',result.text)
        self.assertIsNone(direct_timetable(self.key,'Ты свободен завтра в 11?',self.directory,moment=self.moment))
        self.assertIsNone(direct_timetable(self.key,'Можем после пары встретиться завтра?',self.directory,moment=self.moment))
        self.assertIsNone(direct_timetable(self.key,'Что завтра подготовить по учёбе?',self.directory,moment=self.moment))
        self.assertIsNone(direct_timetable(self.key,'Что по учёбе?',self.directory,moment=self.moment))
        self.assertIsNone(direct_timetable(self.key,'Ты завтра свободен после пар?',self.directory,moment=self.moment))

    def test_verified_simple_answer_available_when_personalization_is_off(self):
        from academic_conversation import ScheduleReference
        from personalization_runtime import PersonalizedRuntimeMixin
        result=SimpleNamespace(suggested_reply='Передам вопрос',requires_owner_decision=True)
        source=self.answer('Какие завтра пары?')
        rendered=PersonalizedRuntimeMixin._ordinary_conversation_result(
            result,'Какие завтра пары?',schedule_reference=ScheduleReference(source.text,False))
        self.assertIn('405',rendered.suggested_reply)
        self.assertFalse(rendered.requires_owner_decision)

    def test_exam_and_boundaries(self):
        result = self.answer('Когда экзамен по патофизиологии?')
        self.assertIn('09.11.2026', result.text)
        self.assertIn('нет расписания', self.answer('Какое расписание на 15.02.2027?').text)
        self.assertIn('не указано', self.answer('Какие сегодня пары?').text)
        self.assertIn('19.01.2027', self.answer('Какое расписание на 19 января?').text)
        self.assertIn('Синтетиков', self.answer('Кто ведет патфиз?').text)
        self.assertIsNone(self.answer('Какие пары 30.02?'))

    def test_current_and_future_terms_can_coexist(self):
        next_term = copy.deepcopy(self.raw)
        next_term['semester'] = {'start':'2027-02-01','end':'2027-06-20'}
        next_term['lessons'][0].update(date='2027-02-02',room='777')
        self.path.write_text(json.dumps({'schema':'group-schedule-v1','snapshots':[self.raw,next_term]}),encoding='utf-8')
        self.assertIn('405', self.answer('Какие завтра пары?').text)
        self.assertIn('777', self.answer('Какие пары 02.02.2027?').text)

    def test_teacher_inference_is_limited_to_same_group_and_subject(self):
        today = datetime.now(MOSCOW).date()
        self.raw['semester']={'start':(today-timedelta(days=1)).isoformat(),'end':(today+timedelta(days=2)).isoformat()}
        self.raw['lessons'][0]['date']=today.isoformat()
        self.path.write_text(json.dumps(self.raw),encoding='utf-8')
        with patch('group_timetable.ContactDirectory',return_value=self.directory):
            self.assertEqual(teachers_for(self.key,'Напиши преподу по патфизу'),('Синтетиков И.И.',))
            self.assertEqual(teachers_for(self.key,'по гигиене'),())
            self.directory.allow=False
            self.assertEqual(teachers_for(self.key,'по патфизу'),())

    def test_empty_or_other_group_snapshot_rejected(self):
        for rows in ([], [dict(self.raw['lessons'][0],group='Иная группа')]):
            with self.assertRaises(ValueError):
                parse_snapshot(dict(self.raw,lessons=rows))

    @unittest.skipUnless(os.name=='posix','publisher runs in Linux container')
    def test_atomic_replacement_preserves_valid_snapshot(self):
        def put(data, digest=None):
            payload=json.dumps(data).encode()
            return publish(self.path,payload,digest or hashlib.sha256(payload).hexdigest())
        self.assertEqual(put(self.raw),'already installed')
        baseline=self.path.read_bytes()
        for broken in (dict(self.raw,lessons=[]), dict(self.raw,semester={'start':'2026-11-02','end':'2026-11-09'})):
            with self.assertRaises(ValueError):
                put(broken)
            self.assertEqual(self.path.read_bytes(),baseline)
        with self.assertRaises(ValueError):
            put(self.raw,'bad')
        update=copy.deepcopy(self.raw)
        update['lessons'][0]['room']='508'
        update['source']['updated_at']='2026-10-14T10:00:00+03:00'
        self.assertIn('installed',put(update))
        self.assertIn('508',self.answer('Какие завтра пары?').text)
        with self.assertRaises(ValueError):
            put(self.raw)
