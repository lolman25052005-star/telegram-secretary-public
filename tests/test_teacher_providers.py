"""Synthetic fixtures only. The mail transport never leaves the process."""
import base64
from email import policy
from email.parser import BytesParser
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from google_client import DRIVE_READONLY, GMAIL_SEND, REQUIRED_SCOPES, TOKEN_URL, GoogleClient, GoogleError
from google_runtime import parse_bundle
from teacher_directory import TeacherDirectory, Teacher, TeacherDirectoryUnavailable
from teacher_gmail import TeacherGmail, TeacherMailUnavailable, TeacherMailUncertain
from tests.test_google_runtime import bundle, IDENTITY_ENV, SYNTHETIC_ACCOUNT


BASE='https://www.sechenov.ru/univers/about_lecturer/'
PROFILE=BASE+'100/'
SEARCH=BASE+'search/'
ADDRESS='teacher-test@staff.sechenov.ru'
OWNER='owner@example.test'
DOC=('<h1>Примеров Тест Тестович</h1><p>Адрес электронной почты</p><a>'+ADDRESS+
     '</a><h3>Работает в следующих подразделениях</h3><a>Кафедра примеров</a><h4>Категория персонала</h4>')
FORM='<form method="get"><input name="teacher" placeholder="Поиск по ФИО или должности"></form>'


class DirectoryTests(unittest.TestCase):
    def test_bound_search_card_and_fresh_verification(self):
        records=[]
        def fetch(url, **kw):
            records.append(url)
            if url==PROFILE: return DOC
            if kw: return f'<a href="{PROFILE}">Примеров Тест Тестович</a><a href="https://example.test/1">Примеров</a>'
            return FORM
        directory=TeacherDirectory(fetch=fetch,roster=lambda:[])
        candidates=directory.lookup('Примеров')
        self.assertEqual(candidates,[Teacher('Примеров Тест Тестович','Кафедра примеров',ADDRESS,PROFILE)])
        self.assertTrue(directory.verify(candidates[0]))
        self.assertEqual(records,[SEARCH,SEARCH,PROFILE,PROFILE])

    def test_directory_declines_untrusted_form_or_generic_email_or_partial_set(self):
        for page in [FORM.replace('<form','<form action="https://other.test"'), '<p>заглушка</p>']:
            with self.assertRaises(TeacherDirectoryUnavailable):
                TeacherDirectory(fetch=lambda *a,**k:page).lookup('Примеров')
        for page in [DOC.replace('Адрес электронной почты','Техническая поддержка'),
                     DOC.replace(ADDRESS,'example@gmail.com')]:
            self.assertFalse(TeacherDirectory(fetch=lambda *a,**k:page).verify(
                Teacher('Примеров Тест Тестович','Кафедра примеров',ADDRESS,PROFILE)))

    def test_two_people_and_owner_entry_recheck(self):
        entries=[Teacher('Примеров Тест Первый','Кафедра А',ADDRESS,'owner:staff-directory'),
                 Teacher('Примеров Тест Второй','Кафедра Б',ADDRESS,'owner:staff-directory')]
        directory=TeacherDirectory(roster=lambda:list(entries))
        self.assertEqual(len(directory.lookup('Примеров')),2)
        known=entries.pop()
        self.assertFalse(directory.verify(known))


def message(mid, thread='aaa', *, outgoing=False, extra=None, text=None):
    headers={'From':OWNER if outgoing else ADDRESS,'To':ADDRESS if outgoing else OWNER,
             'Subject':'Порядок записи','Message-ID':'<sent@example.test>' if outgoing else '<reply@example.test>'}
    if not outgoing:
        headers.update({'In-Reply-To':'<sent@example.test>', 'Authentication-Results':
                        'mx.google.com; dmarc=pass (p=NONE) header.from=staff.sechenov.ru'})
    headers.update(extra or {})
    p={'headers':[{'name':k,'value':v} for k,v in headers.items()], 'mimeType':'text/plain'}
    if text: p['body']={'data':base64.urlsafe_b64encode(text.encode()).decode()}
    return {'id':mid,'threadId':thread,'internalDate':'1000' if outgoing else '2000','payload':p,
            'labelIds':['SENT'] if outgoing else ['INBOX']}


class MailTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app=object()
        self.client=SimpleNamespace(teacher_send_ready=True,_request=AsyncMock(),list_messages=AsyncMock())
        self.service=SimpleNamespace(account=SimpleNamespace(email=OWNER),client=self.client)
        self.mail=TeacherGmail(self.app)
        patcher=patch('teacher_gmail.current_service',return_value=self.service);patcher.start();self.addCleanup(patcher.stop)

    async def test_send_exact_recipient_and_single_writer(self):
        self.client._request.return_value={'id':'m1','threadId':'t1'}
        ref='test_case_12345678'
        sent=await self.mail.send(teacher_email=ADDRESS,subject='Тест',body='Один вопрос',
                                  request_id=ref,guard=lambda:True)
        self.assertEqual(sent.message_id,'m1')
        kw=self.client._request.await_args.kwargs
        self.assertTrue(kw['creating'] and kw['dispatch_guard']())
        msg=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(kw['payload']['raw']))
        self.assertEqual(msg['To'],ADDRESS);self.assertEqual(msg['From'],OWNER)
        self.assertEqual(msg['Message-ID'],self.mail.rfc_id(ref));self.assertNotIn('Cc',msg)
        self.assertIn(ref,msg['Subject'])
        self.client.teacher_send_ready=False
        self.assertFalse(kw['dispatch_guard']())
        with self.assertRaises(TeacherMailUnavailable):
            await self.mail.send(teacher_email=ADDRESS,subject='Тест',body='Один вопрос',request_id=ref,guard=lambda:True)

    async def test_send_no_retry_when_gmail_ambiguous(self):
        self.client._request.side_effect=GoogleError('uncertain_create')
        with self.assertRaises(TeacherMailUncertain):
            await self.mail.send(teacher_email=ADDRESS,subject='Тест',body='Текст',request_id='test_case_12345678',guard=lambda:True)
        self.assertEqual(self.client._request.await_count,1)

    async def test_only_direct_authenticated_reply_and_strip_quote(self):
        sent=message('origin',outgoing=True)
        legit=message('reply')
        bad=[message('bad'+str(i),extra=h) for i,h in enumerate([
            {'From':'someone@staff.sechenov.ru'}, {'Cc':'another@example.test'}, {'Reply-To':'different@example.test'},
            {'In-Reply-To':'<other@example.test>'},{'Authentication-Results':'other.test; dmarc=pass header.from=staff.sechenov.ru'},
            {'Auto-Submitted':'auto-replied'}, {'Subject':'Fwd: материалы'},
            {'Authentication-Results':'mx.google.com; dmarc=fail header.from=staff.sechenov.ru'}])]
        self.client._request.side_effect=[{'id':'aaa','messages':[sent,legit,*bad]}]
        replies=await self.mail.replies(teacher_email=ADDRESS,thread_id='aaa',sent_message_id='origin',sent_rfc_id='<sent@example.test>')
        self.assertEqual([r.text for r in replies if r.text],[])
        # Even a direct reply in this mixed-participant thread goes only to owner review.
        self.assertEqual([r.message_id for r in replies], ['reply','bad1','bad2','bad6'])
        self.assertEqual(self.client._request.await_count,1)

    async def test_only_pure_two_party_thread_reads_body_and_strips_signature(self):
        self.client._request.side_effect=[{'id':'aaa','messages':[message('origin',outgoing=True),message('reply')]},
            message('reply',text='Можно в четверг\n\nС уважением, преподаватель\nЛичный телефон\n> цитата')]
        replies=await self.mail.replies(teacher_email=ADDRESS,thread_id='aaa',sent_message_id='origin',sent_rfc_id='<sent@example.test>')
        self.assertEqual([x.text for x in replies], ['Можно в четверг'])
        self.assertEqual(self.client._request.await_count,2)

    async def test_different_sent_identity_never_reads_bodies(self):
        self.client._request.return_value={'id':'aaa','messages':[message('origin',outgoing=True),message('reply')]}
        out=await self.mail.replies(teacher_email=ADDRESS,thread_id='aaa',sent_message_id='origin',sent_rfc_id='<other@example.test>')
        self.assertEqual(out,[]); self.assertEqual(self.client._request.await_count,1)

    async def test_reconcile_matches_case_header_and_exact_teacher(self):
        ref='test_case_12345678'
        self.client.list_messages.return_value={'messages':[{'id':'m1'},{'id':'m2'}]}
        self.client._request.side_effect=[message('m1',outgoing=True),message('m2',outgoing=True,extra={
            'X-Secretary-Request':ref,'Subject':'Учёба [TS-'+ref+']'})]
        out=await self.mail.find_sent(request_id=ref,teacher_email=ADDRESS)
        self.assertEqual(out.message_id,'m2')


class OptionalScopeTests(unittest.IsolatedAsyncioTestCase):
    async def test_reduced_refresh_and_missing_scope_keep_reader_and_disable_provisioned_writes(self):
        allowed = REQUIRED_SCOPES | {GMAIL_SEND, DRIVE_READONLY}
        with patch.dict(os.environ, IDENTITY_ENV):
            credentials = parse_bundle(bundle(granted_scopes=sorted(allowed)))
        for actual in (None, REQUIRED_SCOPES, allowed):
            def route(request):
                if str(request.url) == TOKEN_URL:
                    token = {'access_token':'synthetic', 'token_type':'Bearer', 'expires_in':3600}
                    if actual is not None:
                        token['scope'] = ' '.join(actual)
                    return httpx.Response(200, json=token)
                self.assertTrue(request.url.path.endswith('/profile'))
                return httpx.Response(200, json={'emailAddress':SYNTHETIC_ACCOUNT, 'historyId':'100'})
            c = GoogleClient(credentials, transport=httpx.MockTransport(route))
            self.addAsyncCleanup(c.close)
            self.assertEqual((await c.verify_account())['emailAddress'], SYNTHETIC_ACCOUNT)
            self.assertIs(c.teacher_send_ready, actual == allowed)
            self.assertIs(c.study_drive_ready, actual == allowed)


if __name__=='__main__':
    unittest.main()
