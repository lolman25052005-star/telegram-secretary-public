"""Real Telegram Business update path with synthetic student, Gmail and directory."""
from contextlib import closing
import os
import sqlite3
import unittest
from unittest.mock import Mock,patch

from contact_directory import ContactDirectory
from privacy_vault import PrivacyVault
import test_personalized_runtime as fixture
from test_teacher_correspondence import Mail,QUESTION,TEACHER,GRANT,CONFIRM
from teacher_correspondence import TeacherCorrespondence
from teacher_cases import TeacherCases


class TeacherBusinessTests(unittest.IsolatedAsyncioTestCase):
    new_runtime=fixture.PersonalizedRuntimeTests.new_runtime
    cleanup_runtime=fixture.PersonalizedRuntimeTests.cleanup_runtime
    result=fixture.PersonalizedRuntimeTests.result
    event=fixture.PersonalizedRuntimeTests.event
    emit=fixture.PersonalizedRuntimeTests.emit
    intake=fixture.PersonalizedRuntimeTests.intake
    settle=fixture.PersonalizedRuntimeTests.settle
    wait_until=fixture.PersonalizedRuntimeTests.wait_until
    replies=fixture.PersonalizedRuntimeTests.replies
    notices=fixture.PersonalizedRuntimeTests.notices
    advance=fixture.PersonalizedRuntimeTests.advance
    key=fixture.PersonalizedRuntimeTests.key
    change=fixture.PersonalizedRuntimeTests.change
    flush=fixture.PersonalizedRuntimeTests.flush

    async def asyncSetUp(self):
        await fixture.PersonalizedRuntimeTests.asyncSetUp(self)
        connect=lambda:sqlite3.connect(fixture.storage.DB_PATH)
        self.directory=ContactDirectory(connect)
        with closing(connect()) as db, db:
            self.directory._schema(db)
            db.execute('INSERT INTO contact_directory_policy VALUES(101,0)')
            db.execute('INSERT INTO contact_categories VALUES(?,?,?,?)',(101,GRANT,'Мои студенты','мои студенты'))
            db.execute('INSERT INTO contact_directory VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (101,'a'*32,202,'Test','test',None,None,None,0,1))
            db.execute('INSERT INTO contact_category_members VALUES(?,?,?)',(101,GRANT,'a'*32))
        for patcher in (patch.dict(os.environ,{'SECRETARY_TEACHER_MAIL':'1','STUDENT_SERVICE_CATEGORY_IDS':GRANT,
                                               'SECRETARY_TEACHER_CATEGORY_IDS':GRANT}),
                        patch('student_scope.ContactDirectory',return_value=self.directory)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.mail=Mail()
        directory=Mock(ready=True)
        directory.lookup.return_value=[TEACHER]
        directory.verify.return_value=True
        self.runtime.privacy=PrivacyVault()
        self.runtime.teacher_route=TeacherCorrespondence(directory,self.mail,cases=TeacherCases(connect),
                                                  teachers_for=lambda k,t:('Громов А. П.',))

    async def test_individual_student_reviews_then_sends_once(self):
        for i,text in enumerate(('Можешь написать преподу по топке?',QUESTION,CONFIRM),1):
            await self.emit(self.event(i,text));await self.flush()
        self.assertEqual(len(self.mail.writes),1)
        self.assertEqual(self.mail.writes[0][0],TEACHER.email)
        bodies=[v['text'] for v in self.replies()]
        self.assertIn(TEACHER.full_name,bodies[0])
        self.assertIn(QUESTION,bodies[1])
        self.assertIn('Письмо отправлено',bodies[2])
        case=self.runtime.teacher_route.cases.latest(self.key())
        self.assertIn('TS-'+case['id'],bodies[2])
        self.assertTrue(any('TS-'+case['id'] in n.get('text','') and '#sent/' in n['text']
                            for n in self.notices()))
        self.dialog_ai.assert_not_awaited()

    async def test_preemptive_confirmation_in_initial_batch_cannot_send(self):
        await self.emit(self.event(1,'Можешь написать преподу по топке?'));await self.intake()
        await self.emit(self.event(2,QUESTION));await self.intake()
        await self.emit(self.event(3,CONFIRM));await self.flush()
        self.assertEqual(self.mail.writes,[])
        self.assertIn(QUESTION,self.replies()[0]['text'])
        await self.emit(self.event(4,CONFIRM));await self.flush()
        self.assertEqual(len(self.mail.writes),1)

    async def test_student_loses_category_before_confirmation(self):
        await self.emit(self.event(1,'Вопрос преподавателю: '+QUESTION));await self.flush()
        with closing(sqlite3.connect(fixture.storage.DB_PATH)) as db,db:
            db.execute('DELETE FROM contact_category_members WHERE category_id=?',(GRANT,))
        await self.emit(self.event(2,CONFIRM));await self.flush()
        self.assertEqual(self.mail.writes,[])

    async def test_unprivileged_chat_cannot_open_a_case(self):
        await self.emit(self.event(1,'Вопрос преподавателю: '+QUESTION,chat_id=303));await self.flush()
        self.assertEqual(self.mail.writes,[])
        self.runtime.teacher_route.directory.lookup.assert_not_called()
