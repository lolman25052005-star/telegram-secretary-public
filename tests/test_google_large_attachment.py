"""Separate Gmail attachment bound; all HTTP uses synthetic MockTransport."""
import asyncio
import base64
import json
import unittest
from unittest.mock import patch

import httpx

from google_client import (GoogleClient,GoogleError,GMAIL_URL,TOKEN_URL,MAX_ATTACHMENT_BYTES,MAX_RESPONSE_BYTES)
from google_files import GoogleFileSource,GoogleFileError,MAX_INLINE_ATTACHMENT_BYTES
from test_google_client import credentials,PROFILE,START,END


def encoded(data):return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


class Chunks(httpx.AsyncByteStream):
    def __init__(self,data):self.data=data;self.read=0;self.closed=False
    async def __aiter__(self):
        for start in range(0,len(self.data),4096):
            chunk=self.data[start:start+4096];self.read+=len(chunk);yield chunk
    async def aclose(self):self.closed=True


class GoogleLargeAttachmentTests(unittest.IsolatedAsyncioTestCase):
    async def client(self,handler,*,verify=True):
        self.requests=[]
        async def route(request):
            if request.url.path.endswith('/profile'):return httpx.Response(200,json=PROFILE)
            self.requests.append(request)
            response=handler(request)
            return await response if hasattr(response,'__await__') else response
        client=GoogleClient(credentials(),transport=httpx.MockTransport(route),
            access_token='synthetic-access',access_token_lifetime=3600)
        self.addAsyncCleanup(client.close)
        if verify:await client.verify_account()
        return client

    async def test_full_eight_mib_external_attachment_adapter_and_fixed_endpoint(self):
        raw=b'x'*MAX_ATTACHMENT_BYTES
        stream=Chunks(json.dumps({'size':len(raw),'data':encoded(raw)}).encode())
        def route(request):
            if '/attachments/' in request.url.path:return httpx.Response(200,stream=stream)
            if request.url.path.endswith('/messages'):return httpx.Response(200,json={'messages':[{'id':'mail_1'}]})
            return httpx.Response(200,json={'id':'mail_1','payload':{'mimeType':'text/plain','filename':'big.txt',
                'body':{'size':len(raw),'attachmentId':'attachment_1'}}})
        client=await self.client(route);source=GoogleFileSource(client)
        self.assertTrue((await source.search())[0]['readable'])
        self.assertEqual(await source.read('mail_1','attachment_1'),raw)
        self.assertTrue(stream.closed)
        request=self.requests[-1]
        self.assertEqual(str(request.url),GMAIL_URL+'/messages/mail_1/attachments/attachment_1?fields=size%2Cdata')
        self.assertEqual(request.headers['Accept-Encoding'],'identity')
        self.assertEqual(request.headers['Authorization'],'Bearer synthetic-access')
        self.assertTrue(all(r.url.host=='gmail.googleapis.com' for r in self.requests))

    async def test_declared_and_decoded_sizes_base64_and_canonical_bits_must_match(self):
        cases=[{'size':4,'data':encoded(b'wrong size')},{'size':3,'data':encoded(b'file')},
               {'size':True,'data':'Zg'},{'size':1,'data':'Zh=='},{'size':1,'data':'+w=='},
               {'size':1,'data':'!!!!'},{'size':1,'data':''}]
        for body in cases:
            client=await self.client(lambda request:httpx.Response(200,json=body))
            with self.assertRaisesRegex(GoogleError,'malformed_response'):
                await client.get_attachment_data('mail_1','attachment_1',4 if body.get('size') in (3,4) else 1)
        client=await self.client(lambda request:httpx.Response(200,json={'size':0,'data':''}))
        self.assertEqual(await client.get_attachment_data('mail_1','attachment_1',0),b'')

    async def test_wire_size_is_derived_from_declared_length_even_without_content_length(self):
        maximum=4+8192
        stream=Chunks(b'x'*(maximum+20000))
        client=await self.client(lambda request:httpx.Response(200,stream=stream))
        with self.assertRaisesRegex(GoogleError,'response_too_large'):
            await client.get_attachment_data('mail_1','attachment_1',1)
        self.assertTrue(stream.closed);self.assertLessEqual(stream.read,maximum+16384)
        stream=Chunks(b'not read')
        client=await self.client(lambda request:httpx.Response(200,stream=stream,headers={'Content-Length':str(maximum+1)}))
        with self.assertRaisesRegex(GoogleError,'response_too_large'):
            await client.get_attachment_data('mail_1','attachment_1',1)
        self.assertEqual(stream.read,0);self.assertTrue(stream.closed)

    async def test_redirect_or_error_never_follows_url_or_leaks_credentials_and_body(self):
        for status in (302,403,404,429,500):
            client=await self.client(lambda request:httpx.Response(status,headers={'Location':'https://evil.example/PRIVATE'},
                json={'error':'PRIVATE_BODY synthetic-access'}))
            with self.assertRaises(GoogleError) as caught:await client.get_attachment_data('mail_1','attachment_1',1)
            self.assertNotIn('PRIVATE',str(caught.exception));self.assertNotIn('synthetic-access',str(caught.exception))
            self.assertEqual(len(self.requests),1);self.assertEqual(self.requests[0].url.host,'gmail.googleapis.com')

    async def test_invalid_ids_sizes_and_unverified_account_never_send_request(self):
        client=await self.client(lambda request:self.fail('Unexpected HTTP'))
        for bad in ('https://evil.example','../path','bad/id','id?x=1','id#fragment','id%2Fnext','',None,'x'*2049):
            with self.assertRaisesRegex(GoogleError,'invalid_input'):await client.get_attachment_data('mail_1',bad,1)
        for size in (-1,True,MAX_ATTACHMENT_BYTES+1,1.0):
            with self.assertRaisesRegex(GoogleError,'invalid_input'):await client.get_attachment_data('mail_1','attachment_1',size)
        for mid in ('../path','x'*129):
            with self.assertRaisesRegex(GoogleError,'invalid_input'):await client.get_attachment_data(mid,'attachment_1',1)
        self.assertEqual(self.requests,[])
        client=await self.client(lambda request:self.fail('Unexpected HTTP'),verify=False)
        with self.assertRaisesRegex(GoogleError,'account_unverified'):await client.get_attachment_data('mail_1','attachment_1',1)

    async def test_single_401_refresh_stays_in_scope_and_token_request_has_no_bearer(self):
        def route(request):
            if str(request.url)==TOKEN_URL:
                self.assertNotIn('Authorization',request.headers)
                return httpx.Response(200,json={'access_token':'replacement','token_type':'Bearer','expires_in':3600})
            if request.headers['Authorization']=='Bearer synthetic-access':return httpx.Response(401)
            return httpx.Response(200,json={'size':4,'data':encoded(b'file')})
        client=await self.client(route)
        self.assertEqual(await client.get_attachment_data('mail_1','attachment_1',4),b'file')
        self.assertEqual(len(self.requests),3)
        self.assertEqual([r.url.host for r in self.requests],['gmail.googleapis.com','oauth2.googleapis.com','gmail.googleapis.com'])

    async def test_second_401_and_uncertain_network_error_never_retry_further(self):
        def route(request):
            if str(request.url)==TOKEN_URL:return httpx.Response(200,json={'access_token':'replacement','token_type':'Bearer','expires_in':3600})
            return httpx.Response(401)
        client=await self.client(route)
        with self.assertRaisesRegex(GoogleError,'unauthorized'):await client.get_attachment_data('mail_1','attachment_1',1)
        self.assertEqual(len(self.requests),3)
        def failure(request):raise httpx.ReadError('PRIVATE transport details',request=request)
        client=await self.client(failure)
        with self.assertRaisesRegex(GoogleError,'^network_error$'):await client.get_attachment_data('mail_1','attachment_1',1)
        self.assertEqual(len(self.requests),1)

    async def test_default_metadata_calendar_and_refresh_wire_caps_remain_512k(self):
        self.assertEqual(MAX_RESPONSE_BYTES,524288)
        client=await self.client(lambda request:httpx.Response(200,content=b'x'*(MAX_RESPONSE_BYTES+1)))
        for call in (client.get_message('mail_1'),client.list_events(START,END)):
            with self.assertRaisesRegex(GoogleError,'response_too_large'):await call
        client._expires=0
        with self.assertRaisesRegex(GoogleError,'response_too_large'):await client.get_attachment_data('mail_1','attachment_1',MAX_ATTACHMENT_BYTES)
        self.assertEqual(str(self.requests[-1].url),TOKEN_URL)

    async def test_large_inline_stays_explicitly_unreadable_and_uses_no_attachment_endpoint(self):
        data=b'x'*(MAX_INLINE_ATTACHMENT_BYTES+1)
        def route(request):
            if request.url.path.endswith('/messages'):return httpx.Response(200,json={'messages':[{'id':'mail_1'}]})
            return httpx.Response(200,json={'id':'mail_1','payload':{'mimeType':'text/plain','filename':'inline.txt',
                'body':{'size':len(data),'data':encoded(data)}}})
        source=GoogleFileSource(await self.client(route))
        self.assertFalse((await source.search())[0]['readable'])
        with self.assertRaisesRegex(GoogleFileError,'inline_too_large'):await source.read('mail_1','inline:root')
        self.assertFalse(any('/attachments/' in r.url.path for r in self.requests))

    async def test_readable_large_files_still_respect_caller_limit_before_download(self):
        def route(request):return httpx.Response(200,json={'id':'mail_1','payload':{'mimeType':'text/plain','filename':'file.txt',
            'body':{'size':400000,'attachmentId':'attachment_1'}}})
        source=GoogleFileSource(await self.client(route))
        with self.assertRaisesRegex(GoogleFileError,'too_large'):await source.read('mail_1','attachment_1',1024)
        self.assertEqual(len(self.requests),1)

    async def test_attachment_slot_serializes_memory_without_blocking_small_mail_reads(self):
        started,release=asyncio.Event(),asyncio.Event();active=0;peak=0
        async def route(request):
            nonlocal active,peak
            if '/attachments/' not in request.url.path:return httpx.Response(200,json={'messages':[]})
            active+=1;peak=max(peak,active);started.set()
            try:await release.wait();return httpx.Response(200,json={'size':1,'data':encoded(b'x')})
            finally:active-=1
        client=await self.client(route)
        first=asyncio.create_task(client.get_attachment_data('mail_1','attachment_1',1))
        second=asyncio.create_task(client.get_attachment_data('mail_1','attachment_2',1))
        try:
            await asyncio.wait_for(started.wait(),2)
            self.assertEqual(await asyncio.wait_for(client.list_messages(),2),{'messages':[]})
        finally:release.set()
        self.assertEqual(await asyncio.gather(first,second),[b'x',b'x']);self.assertEqual(peak,1)

    async def test_close_or_revocation_during_response_prevents_returning_bytes(self):
        client=None
        def route(request):
            client._disabled='account_mismatch'
            return httpx.Response(200,json={'size':1,'data':encoded(b'x')})
        client=await self.client(route)
        with self.assertRaisesRegex(GoogleError,'account_mismatch'):await client.get_attachment_data('mail_1','attachment_1',1)
        await client.close()
        with self.assertRaisesRegex(GoogleError,'client_closed'):await client.get_attachment_data('mail_1','attachment_1',1)
        self.assertEqual(len(self.requests),1)


if __name__=='__main__':unittest.main()
