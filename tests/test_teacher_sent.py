"""Sent-folder verification against synthetic Gmail/IMAP transports."""
from contextlib import nullcontext
from datetime import datetime, timezone
from email.message import EmailMessage
import unittest
from unittest.mock import Mock, patch

from teacher_sent import Account, Check, account, imap_check, open_imap, matches_question, question_evidence, sent_folder
import test_teacher_providers as provider_tests
from test_teacher_providers import message, ADDRESS, OWNER


QUESTION='Когда будет пересдача по анатомии?'


class ManualGmail(unittest.IsolatedAsyncioTestCase):
    setUp=provider_tests.MailTests.setUp
    async def test_exact_question_from_owner_and_teacher_only(self):
        self.client.list_messages.return_value={'messages':[{'id':'m1'}]}
        manual=message('m1',outgoing=True,extra={'Subject':'Консультация'},text='Добрый день!\n'+QUESTION)
        now=datetime.now(timezone.utc)
        manual['internalDate']=str(int(now.timestamp()*1000)-1000)
        self.client._request.return_value=manual
        self.assertEqual((await self.mail._manual_gmail(self.service,ADDRESS,QUESTION)).status,'matched')
        self.assertEqual(self.client.list_messages.await_args.kwargs['label_id'],'SENT')
        self.assertNotIn(QUESTION,self.client.list_messages.await_args.kwargs['query'])
        for extra,status in (({'Cc':OWNER},'possible'),({'X-Secretary-Request':'foreign-case'},'no_match'),
                             ({'Bcc':OWNER},'no_match'),({'Subject':'Re: '+QUESTION},'possible'),
                             ({'References':'<test@example.test>'},'possible')):
            self.client._request.return_value=dict(message('m1',outgoing=True,extra=extra,text=QUESTION),
                                                    internalDate=manual['internalDate'])
            self.assertEqual((await self.mail._manual_gmail(self.service,ADDRESS,QUESTION)).status,status)
        self.client._request.return_value=dict(message('m1',outgoing=True,extra={'Subject':'Re: '+QUESTION},
                    text='Спасибо!\n> '+QUESTION),internalDate=manual['internalDate'])
        self.assertEqual((await self.mail._manual_gmail(self.service,ADDRESS,QUESTION)).status,'no_match')
        self.client._request.return_value=dict(manual,internalDate='1000')
        self.assertEqual((await self.mail._manual_gmail(self.service,ADDRESS,QUESTION)).status,'no_match')
        self.client.list_messages.return_value={'messages':[], 'nextPageToken':'more'}
        self.assertEqual((await self.mail._manual_gmail(self.service,ADDRESS,QUESTION)).status,'incomplete')

    async def test_read_only_scopes_and_disconnected_folders(self):
        self.client.teacher_send_ready=False
        self.client.list_messages.return_value={'messages':[]}
        with patch('teacher_sent.load_account',side_effect=FileNotFoundError):
            rows=await self.mail.check_manual_sent(teacher_email=ADDRESS,question=QUESTION)
        self.assertEqual(rows,[Check('Gmail','no_match'),Check('Учебная почта','disconnected'),Check('Яндекс','disconnected')])
        self.client._request.assert_not_awaited()


class ImapTests(unittest.TestCase):
    def test_provider_login_is_distinct_from_full_own_address(self):
        with patch('teacher_sent.imaplib.IMAP4_SSL') as factory,patch('teacher_sent.sent_folder'):
            for source,address,login in (('yandex','example@ya.ru','example'),
                                          ('university','example@student.sechenov.ru','example@student.sechenov.ru')):
                open_imap(source,Account(address,'synthetic'))
                factory.return_value.login.assert_called_with(login,'synthetic')

    def test_read_only_selection_and_conflicting_special_use(self):
        conn=Mock()
        conn.list.return_value=('OK',[b'(\\Sent) "/" "Sent Items"',b'() "/" "INBOX"'])
        conn.select.return_value=('OK',[])
        sent_folder(conn)
        conn.select.assert_called_once_with(b'"Sent Items"',readonly=True)
        conn.list.return_value=('OK',[b'(\\Sent) "/" "a"',b'(\\Sent) "/" "b"'])
        with self.assertRaises(ValueError):sent_folder(conn)

    def test_verified_metadata_before_body_with_partial_limit(self):
        owner='owner@ya.ru'
        msg=EmailMessage()
        msg['From']=owner;msg['To']=ADDRESS;msg['Subject']='Учёба'
        msg.set_content('Здравствуйте!\n'+QUESTION)
        raw=msg.as_bytes()
        def fetch(command,*parts):
            if command=='SEARCH':return 'OK',[b'18 19']
            params=parts[-1]
            if 'HEADER.FIELDS' in params:
                stamp=datetime.now(timezone.utc).strftime('%d-%b-%Y %H:%M:%S +0000')
                return 'OK',[(('INTERNALDATE "'+stamp+'" BODY[]').encode(),raw.split(b'\n\n')[0]+b'\n\n')]
            return 'OK',[(f'(RFC822.SIZE {len(raw)} BODY[]'.encode(),raw)]
        conn=Mock();conn.uid.side_effect=fetch
        with patch('teacher_sent.load_account',return_value=Account(owner,'synthetic')), \
                patch('teacher_sent.open_imap',return_value=nullcontext(conn)):
            self.assertEqual(imap_check('yandex',ADDRESS,QUESTION),Check('Яндекс','matched'))
            msg['Cc']='another@example.test'
            raw=msg.as_bytes()
            conn.uid.reset_mock()
            self.assertEqual(imap_check('yandex',ADDRESS,QUESTION).status,'possible')
            msg['X-Secretary-Request']='another-case'
            raw=msg.as_bytes()
            conn.uid.reset_mock()
            self.assertEqual(imap_check('yandex',ADDRESS,QUESTION).status,'no_match')
            self.assertTrue(all('RFC822.SIZE' not in str(call) for call in conn.uid.call_args_list))
            conn.uid.side_effect=None;conn.uid.return_value=('NO',[])
            self.assertEqual(imap_check('yandex',ADDRESS,QUESTION).status,'incomplete')

    def test_search_only_approved_organized_question_and_fixed_providers(self):
        self.assertFalse(matches_question('Учёба','пересдача анатомии',QUESTION))
        self.assertFalse(matches_question('', 'Когда будет пересдача по гигиене?',QUESTION))
        self.assertTrue(matches_question('Пересдача','Скажите, пожалуйста, когда будет пересдача по анатомии?',QUESTION))
        with self.assertRaises(ValueError):account('university',{'address':'test@attacker.test','password':'fake'})

    def test_similar_wording_never_proves_a_send_and_respects_course_dates_and_privacy(self):
        wording='Подскажите, пожалуйста, в какое время можно отработать пропущенное занятие по анатомии?'
        self.assertEqual(question_evidence('Учёба',wording,'Когда будет отработка?'),'possible')
        self.assertEqual(question_evidence('Учёба',wording,'Когда будет отработка по гигиене?'),'no_match')
        for header in ('Для группы 701','На втором курсе','В пятницу','Номер телефона'):
            self.assertEqual(question_evidence(header,wording,'Когда будет отработка?'),'no_match')
        self.assertEqual(question_evidence('Учёба','Где можно отработать пропущенное занятие?','Когда будет отработка?'),'no_match')

    def test_owner_group_in_identity_lines_sends_exact_topic_to_review(self):
        from teacher_correspondence import SIGNATURE
        for body in ('Я староста группы 701-151.\n'+QUESTION,
                     QUESTION+'\nС уважением, Виктор Герасимов, 701-151',
                     QUESTION+'\r\n'+SIGNATURE.replace('\n','\r\n')):
            self.assertEqual(question_evidence('Учёба',body,QUESTION),'possible')
            for other in ('В пятницу', 'Для группы 701-152', 'Номер телефона'):
                self.assertEqual(question_evidence(other,body,QUESTION),'possible')
            self.assertEqual(question_evidence('По гигиене',body,QUESTION),'no_match')
        for body in ('Наша группа спрашивает: '+QUESTION, QUESTION+'\nНапишите до 20 ноября.',
                     QUESTION+'\nЯ староста группы 701-152.',QUESTION+'\nТелефон: 8 000 000 00 00'):
            self.assertEqual(question_evidence('Учёба',body,QUESTION),'possible',body)
