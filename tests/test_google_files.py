"""Only synthetic mail and mock transports: no network, credentials or mailbox."""
import asyncio
import base64
import copy
import unittest
from unittest.mock import patch

import httpx

from google_client import GoogleClient, GoogleCredentials, REQUIRED_SCOPES, MAX_RESPONSE_BYTES
from google_files import GoogleFileSource, GoogleFileError, MAX_ATTACHMENT_BYTES, MAX_INLINE_ATTACHMENT_BYTES


def encoded(value):
    return base64.urlsafe_b64encode(value).decode().rstrip('=')


def part(name='Schedule.pdf', data=b'file', external='attachment_1'):
    body = {'size':len(data)}
    body.update({'attachmentId':external} if external else {'data':encoded(data)})
    return {'mimeType':'application/pdf','filename':name,'body':body}


def message(*parts):
    return {'id':'message_1','payload':{'mimeType':'multipart/mixed','filename':'',
        'parts':list(parts or [part()]),'body':{},
        'headers':[{'name':'Subject','value':'PRIVATE MAIL SUBJECT'}]}}


class GoogleFileTests(unittest.IsolatedAsyncioTestCase):
    async def source(self, *, mail=None, attachment=None, handler=None, verify=True):
        self.requests=[]
        async def route(request):
            if request.url.path.endswith('/profile'):
                return httpx.Response(200,json={'emailAddress':'owner@example.test','historyId':'1'})
            self.requests.append(request)
            if handler:
                result=handler(request)
                return await result if hasattr(result,'__await__') else result
            if request.url.path.endswith('/attachments/attachment_1'):
                return httpx.Response(200,json=attachment or {'size':4,'data':encoded(b'file')})
            if request.url.path.endswith('/messages'):
                return httpx.Response(200,json={'messages':[{'id':'message_1'}]})
            return httpx.Response(200,json=mail or message())
        client=GoogleClient(GoogleCredentials(client_id='synthetic-client',client_secret='synthetic-secret',
            refresh_token='synthetic-refresh',expected_account='owner@example.test',granted_scopes=REQUIRED_SCOPES),
            transport=httpx.MockTransport(route),access_token='synthetic-access',access_token_lifetime=3600)
        self.addAsyncCleanup(client.close)
        if verify:
            await client.verify_account()
        return GoogleFileSource(client)

    async def test_search_projects_only_attachment_metadata_and_fixed_urls(self):
        source=await self.source()
        cards=await source.search('Schedule')
        self.assertEqual(cards,[{'source':'gmail','message_id':'message_1','attachment_id':'attachment_1',
            'filename':'Schedule.pdf','mime_type':'application/pdf','declared_bytes':4,'inline':False,'readable':True}])
        self.assertNotIn('PRIVATE',repr(cards))
        self.assertEqual([r.method for r in self.requests],['GET','GET'])
        self.assertTrue(all(r.url.host=='gmail.googleapis.com' for r in self.requests))
        self.assertEqual(self.requests[0].url.params['q'],'has:attachment filename:"Schedule"')
        self.assertEqual(self.requests[1].url.params['fields'],'id,payload')

    async def test_external_read_revalidates_exact_message_attachment_and_size(self):
        source=await self.source()
        self.assertEqual(await source.read('message_1','attachment_1'),b'file')
        self.assertEqual(len(self.requests),2)
        self.assertEqual(self.requests[-1].url.params['fields'],'size,data')

    async def test_inline_nested_and_root_files_use_no_attachment_endpoint(self):
        for mail,selector in ((message(part(external=None)),'inline:0'),
                              ({'id':'message_1','payload':part(external=None)},'inline:root')):
            with self.subTest(selector=selector):
                source=await self.source(mail=mail)
                cards=await source.search()
                self.assertEqual(cards[0]['attachment_id'],selector)
                self.assertEqual(await source.read('message_1',selector),b'file')
                self.assertFalse(any('/attachments/' in r.url.path for r in self.requests))

    async def test_query_operators_are_quoted_and_locally_literal_matched(self):
        source=await self.source()
        query='" OR from:private has:drive \\ '
        self.assertEqual(await source.search(query),[])
        self.assertEqual(self.requests[0].url.params['q'],
            'has:attachment filename:"\\" OR from:private has:drive \\\\"')
        self.assertEqual(await source.search('schedule'),(await source.search())[0:1])

    async def test_sanitizes_filename_without_returning_path_or_controls(self):
        source=await self.source(mail=message(part(name='C:\\secret\\../\u202eevil\n .pdf')))
        self.assertEqual((await source.search())[0]['filename'],'evil .pdf')

    async def test_invalid_identifiers_queries_limits_make_no_request(self):
        source=await self.source()
        for value in ('https://evil.test/file','../secret','bad/id','',None,'x'*129):
            with self.subTest(value=value),self.assertRaises(GoogleFileError):
                await source.read(value,'attachment_1')
        for value in ('https://evil.test','../x','inline:../../x','inline:100','inline:0.0.0.0.0.0.0.0.0',None):
            with self.subTest(value=value),self.assertRaises(GoogleFileError):
                await source.read('message_1',value)
        for query,limit in (('x\nfrom:a',20),('x'*101,20),('',21),('',True)):
            with self.assertRaises(GoogleFileError):
                await source.search(query,limit)
        for maximum in (0,True,8*1024*1024+1):
            with self.assertRaises(GoogleFileError):
                await source.read('message_1','attachment_1',maximum)
        self.assertEqual(self.requests,[])

    async def test_missing_attachment_and_message_identity_fail_closed(self):
        source=await self.source()
        with self.assertRaisesRegex(GoogleFileError,'not_found'):
            await source.read('message_1','unknown')
        self.assertEqual(len(self.requests),1)
        source=await self.source(mail={**message(),'id':'wrong_message'})
        with self.assertRaisesRegex(GoogleFileError,'malformed'):
            await source.search()

    async def test_verified_account_required_and_closed_client_rejected(self):
        source=await self.source(verify=False)
        with self.assertRaisesRegex(GoogleFileError,'account_unverified'):
            await source.search()
        self.assertEqual(self.requests,[])
        source=await self.source()
        await source.client.close()
        with self.assertRaisesRegex(GoogleFileError,'client_closed'):
            await source.read('message_1','attachment_1')
        self.assertEqual(self.requests,[])

    async def test_provider_errors_and_redirects_do_not_leak_body_or_follow_url(self):
        for status in (302,403,500):
            source=await self.source(handler=lambda request:httpx.Response(status,
                headers={'Location':'https://private.example/SECRET'},json={'error':'PRIVATE ERROR'}))
            with self.assertRaises(GoogleFileError) as caught:
                await source.search()
            self.assertNotIn('PRIVATE',str(caught.exception)); self.assertNotIn('SECRET',str(caught.exception))
            self.assertEqual(len(self.requests),1)

    async def test_base64_and_declared_size_must_match_and_be_canonical(self):
        for response in ({'size':3,'data':encoded(b'file')},{'size':4,'data':'!!!!'},
                         {'size':4,'data':'Zh=='},{'size':4,'data':encoded(b'files')},
                         {'size':True,'data':'Zg'}, {'size':4,'data':'ZmlsZR'}):
            source=await self.source(attachment=response)
            with self.subTest(response=response),self.assertRaisesRegex(GoogleFileError,'malformed'):
                await source.read('message_1','attachment_1')

    async def test_caller_and_transport_size_limits_are_preserved(self):
        source=await self.source()
        with self.assertRaisesRegex(GoogleFileError,'too_large'):
            await source.read('message_1','attachment_1',3)
        self.assertEqual(len(self.requests),1)
        large=part(); large['body']['size']=MAX_ATTACHMENT_BYTES+1
        source=await self.source(mail=message(large))
        self.assertFalse((await source.search())[0]['readable'])
        before=len(self.requests)
        with self.assertRaisesRegex(GoogleFileError,'too_large'):
            await source.read('message_1','attachment_1')
        self.assertEqual(len(self.requests),before+1)
        source=await self.source(handler=lambda request:httpx.Response(200,content=b'x'*(MAX_RESPONSE_BYTES+1)))
        with self.assertRaisesRegex(GoogleFileError,'response_too_large'):
            await source.search()

    async def test_large_inline_can_list_but_cannot_read_under_existing_cap(self):
        source=await self.source(mail=message(part(data=b'x'*(MAX_INLINE_ATTACHMENT_BYTES+1),external=None)))
        self.assertFalse((await source.search())[0]['readable'])
        with self.assertRaisesRegex(GoogleFileError,'too_large'):
            await source.read('message_1','inline:0')

    async def test_mime_bounds_duplicate_ids_and_invalid_sizes_fail_closed(self):
        variants=[]
        variants.append(message(*[part(external='a'+str(i)) for i in range(41)]))
        variants.append(message(part(),part()))
        variants.append(message(*[{'mimeType':'text/plain'} for _ in range(101)]))
        nested=part()
        for _ in range(10): nested={'mimeType':'multipart/mixed','parts':[nested]}
        variants.append({'id':'message_1','payload':nested})
        for field,value in (('size',-1),('size',True),('size',2**32)):
            invalid=part(); invalid['body'][field]=value; variants.append(message(invalid))
        invalid=part(); invalid['headers']=[{'name':'x','value':'x'*4097}]; variants.append(message(invalid))
        invalid=part(external=None); invalid['body']['data']='bad!'; variants.append(message(invalid))
        for mail in variants:
            source=await self.source(mail=mail)
            with self.subTest(mail_kind=len(str(mail))),self.assertRaises(GoogleFileError):
                await source.search()

    async def test_nested_attached_email_is_not_recursively_searched(self):
        eml=part(name='letter.eml',external='email_attachment'); eml['mimeType']='message/rfc822'
        eml['parts']=[part(name='private-inner.pdf')]
        source=await self.source(mail=message(eml))
        self.assertEqual([f['filename'] for f in await source.search()],['letter.eml'])

    async def test_search_result_and_message_counts_are_bounded(self):
        source=await self.source(mail=message(*[part(name=str(i)+'.pdf',external='a'+str(i)) for i in range(30)]))
        self.assertEqual(len(await source.search(limit=3)),3)
        source=await self.source(handler=lambda request:httpx.Response(200,
            json={'messages':[{'id':'a'+str(i)} for i in range(21)]}))
        with self.assertRaisesRegex(GoogleFileError,'malformed'):
            await source.search()
        self.assertEqual(len(self.requests),1)

    async def test_timeout_and_cancellation_do_not_spawn_background_calls(self):
        async def slow(request):
            await asyncio.Event().wait()
        source=await self.source(handler=slow)
        with patch('google_files.SEARCH_SECONDS',.02),self.assertRaisesRegex(GoogleFileError,'request_timeout'):
            await source.search()
        self.assertEqual(len(self.requests),1)
        task=asyncio.create_task(source.search())
        await asyncio.sleep(.01); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task

    async def test_exact_lookup_matches_raw_nfc_casefold_full_filename_only(self):
        source=await self.source(mail=message(
            part('Йога STRASSE.pdf',external='a1'),
            part('prefix Йога STRASSE.pdf',external='a2'),
            part('Йога STRASSE.pdf.bak',external='a3')))
        result=await source.find_exact('И\u0306ога straße.PDF')
        self.assertTrue(result['complete'])
        self.assertEqual([card['attachment_id'] for card in result['items']],['a1'])
        self.assertEqual(result['items'][0]['filename'],'Йога STRASSE.pdf')
        self.assertNotIn('PRIVATE',repr(result))
        self.assertEqual(set(result['items'][0]),{'source','message_id','attachment_id',
            'filename','mime_type','declared_bytes','inline','readable'})

    async def test_exact_lookup_rejects_sanitized_or_truncated_raw_match(self):
        for raw,query in [('folder/Schedule.pdf','Schedule.pdf'),
                          ('\u202eSchedule.pdf','Schedule.pdf'),
                          ('Schedule.pdf ','Schedule.pdf'),
                          ('a'*161,'a'*160)]:
            source=await self.source(mail=message(part(raw)))
            result=await source.find_exact(query)
            self.assertEqual(result,{'items':[],'complete':True})

    async def test_exact_lookup_query_operators_stay_quoted_and_not_substrings(self):
        filename='" OR from:private.pdf'
        source=await self.source(mail=message(part(filename)))
        result=await source.find_exact(filename)
        self.assertEqual(len(result['items']),1)
        self.assertEqual(self.requests[0].url.params['q'],
            'has:attachment filename:"\\" OR from:private.pdf"')
        source=await self.source(mail=message(part('other '+filename)))
        self.assertEqual((await source.find_exact(filename))['items'],[])

    async def test_exact_lookup_does_not_truncate_long_valid_filename(self):
        filename='x'*156+'.pdf'
        source=await self.source(mail=message(part(filename)))
        result=await source.find_exact(filename)
        self.assertEqual(result['items'][0]['filename'],filename)
        self.assertEqual(self.requests[0].url.params['q'],'has:attachment filename:"'+filename+'"')

    async def test_exact_lookup_invalid_input_makes_no_request(self):
        source=await self.source()
        for name in ('',None,'x'*161,'../Schedule.pdf','C:\\Schedule.pdf',
                     'Schedule.pdf\n','\u202eSchedule.pdf','Schedule.pdf ',
                     'two  spaces.pdf','.', '..'):
            with self.subTest(name=repr(name)),self.assertRaisesRegex(GoogleFileError,'^google_file_invalid$'):
                await source.find_exact(name)
        self.assertEqual(self.requests,[])

    async def test_exact_lookup_page_token_or_message_cap_means_incomplete(self):
        for count,token in ((1,{'nextPageToken':'next-private-token'}),
                            (1,{'nextPageToken':''}),(20,{})):
            def handler(request):
                if request.url.path.endswith('/messages'):
                    return httpx.Response(200,json={'messages':[{'id':'m'+str(i)} for i in range(count)],**token})
                mid=request.url.path.rsplit('/',1)[-1]
                return httpx.Response(200,json={**message(part('Schedule.pdf' if mid=='m0' else 'different.pdf')),'id':mid})
            source=await self.source(handler=handler)
            result=await source.find_exact('Schedule.pdf')
            self.assertFalse(result['complete'])
            self.assertEqual(len(result['items']),1)
            self.assertEqual(len(self.requests),count+1)
            self.assertTrue(all('pageToken' not in req.url.params for req in self.requests))

    async def test_exact_lookup_stops_at_two_duplicates_without_choosing_newest(self):
        def handler(request):
            if request.url.path.endswith('/messages'):
                return httpx.Response(200,json={'messages':[{'id':'m'+str(i)} for i in range(5)]})
            mid=request.url.path.rsplit('/',1)[-1]
            return httpx.Response(200,json={**message(),'id':mid})
        source=await self.source(handler=handler)
        result=await source.find_exact('Schedule.pdf')
        self.assertEqual([card['message_id'] for card in result['items']],['m0','m1'])
        self.assertFalse(result['complete'])
        self.assertEqual(len(self.requests),3)
        source=await self.source(mail=message(part(external='a1'),part(external='a2'),part(external='a3')))
        self.assertEqual(len((await source.find_exact('Schedule.pdf'))['items']),2)

    async def test_exact_lookup_preserves_unreadable_size_and_account_guards(self):
        large=part(); large['body']['size']=MAX_ATTACHMENT_BYTES+1
        source=await self.source(mail=message(large))
        result=await source.find_exact('Schedule.pdf')
        self.assertTrue(result['complete'])
        self.assertFalse(result['items'][0]['readable'])
        self.assertEqual(len(self.requests),2)
        source=await self.source(verify=False)
        with self.assertRaisesRegex(GoogleFileError,'account_unverified'):
            await source.find_exact('Schedule.pdf')
        self.assertEqual(self.requests,[])

    async def test_exact_lookup_malformed_list_mime_timeout_fail_closed(self):
        for listing in ({'messages':[{'id':'same'},{'id':'same'}]},
                        {'messages':[{'id':'m'+str(i)} for i in range(21)]},
                        {'messages':[{'id':'../invalid'}]}):
            source=await self.source(handler=lambda request:httpx.Response(200,json=listing))
            with self.assertRaises(GoogleFileError):
                await source.find_exact('Schedule.pdf')
            self.assertEqual(len(self.requests),1)
        source=await self.source(mail=message(part(),part()))
        with self.assertRaisesRegex(GoogleFileError,'malformed'):
            await source.find_exact('Schedule.pdf')
        async def slow(request):
            await asyncio.Event().wait()
        source=await self.source(handler=slow)
        with patch('google_files.SEARCH_SECONDS',.02),self.assertRaisesRegex(GoogleFileError,'request_timeout'):
            await source.find_exact('Schedule.pdf')
        self.assertEqual(len(self.requests),1)
        task=asyncio.create_task(source.find_exact('Schedule.pdf'))
        await asyncio.sleep(.01); task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


if __name__=='__main__':
    unittest.main()
