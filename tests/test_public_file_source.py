"""No sockets: synthetic DNS and HTTP exercise the outbound boundary."""
import asyncio
import socket
import unittest
from unittest.mock import AsyncMock, patch

import aiohttp
from multidict import CIMultiDict

from public_file_source import PublicFileSource, PublicFileError, _PinnedResolver, _resolve, _url

PDF=b'%PDF-1.7\n%%EOF\n'
PUBLIC='93.184.216.34'
PUBLIC6='2606:4700:4700::1111'


def answers(*addresses):
    return [(socket.AF_INET6 if ':' in value else socket.AF_INET,socket.SOCK_STREAM,socket.IPPROTO_TCP,'',
        (value,443,0,0) if ':' in value else (value,443)) for value in addresses]


class Body:
    def __init__(self,chunks): self.chunks=chunks; self.reads=0
    async def iter_chunked(self,size):
        assert size==64*1024
        for chunk in self.chunks:
            self.reads+=1
            await asyncio.sleep(0)
            yield chunk


class Response:
    def __init__(self,*,status=200,headers=(),chunks=(PDF,)):
        self.status=status; self.headers=CIMultiDict(headers); self.content=Body(chunks); self.closed=False
    async def __aenter__(self): return self
    async def __aexit__(self,*args): self.closed=True


class PublicFileTests(unittest.IsolatedAsyncioTestCase):
    def install(self, responses, *, dns=None):
        self.connectors=[]; self.sessions=[]; self.requests=[]; self.responses=responses
        self.dns=AsyncMock(side_effect=dns or [answers(PUBLIC)]*10)
        self.patch=patch.object(asyncio.get_running_loop(),'getaddrinfo',self.dns)
        self.patch.start(); self.addCleanup(self.patch.stop)
        owner=self
        class Connector:
            def __init__(self,**kw):
                self.kw=kw; self.closed=False; owner.connectors.append(self)
        class Session:
            def __init__(self,**kw): self.kw=kw; self.closed=False; owner.sessions.append(self)
            async def __aenter__(self): return self
            async def __aexit__(self,*args): self.closed=True; self.kw['connector'].closed=True
            def get(self,url,**kw):
                owner.requests.append((url,kw))
                return owner.responses[len(owner.requests)-1]
        for name,value in (('TCPConnector',Connector),('ClientSession',Session)):
            active=patch('public_file_source.aiohttp.'+name,value)
            active.start(); self.addCleanup(active.stop)

    async def test_bounded_fetch_has_no_auth_cookie_proxy_or_decompression(self):
        response=Response(headers={'Content-Type':'application/pdf','Content-Length':str(len(PDF))})
        self.install([response])
        result=await PublicFileSource().fetch('https://EXAMPLE.com:443/a.pdf')
        self.assertEqual(result,{'filename':'a.pdf','mime_type':'application/pdf','data':PDF,
                                'source_url':'https://example.com/a.pdf','origin_chain':('https://example.com/a.pdf',)})
        self.assertEqual(self.requests,[('https://example.com/a.pdf',{'allow_redirects':False,'proxy':None,'auth':None})])
        options=self.sessions[0].kw
        self.assertFalse(options['trust_env']); self.assertFalse(options['auto_decompress'])
        self.assertIsInstance(options['cookie_jar'],aiohttp.DummyCookieJar)
        self.assertEqual(options['headers'],{'Accept-Encoding':'identity'})
        self.assertEqual(options['timeout'].total,20)
        self.assertFalse(self.connectors[0].kw['use_dns_cache'])
        self.assertTrue(self.connectors[0].kw['ssl'])
        self.assertTrue(response.closed and self.sessions[0].closed and self.connectors[0].closed)

    async def test_official_allowlist_blocks_redirect_before_dns_or_http(self):
        self.install([Response(status=302,headers={'Location':'https://evil.example/file.pdf'})])
        with self.assertRaisesRegex(PublicFileError,'host_blocked'):
            await PublicFileSource().fetch('https://example.com/a',allowed_hosts=frozenset({'example.com'}))
        self.assertEqual(len(self.requests),1); self.assertEqual(self.dns.await_count,1)

    async def test_business_drive_guard_blocks_first_origin_before_dns(self):
        self.install([])
        with self.assertRaisesRegex(PublicFileError, 'drive_confirmation'):
            await PublicFileSource().fetch('https://drive.google.com/file/123', block_drive=True)
        self.assertEqual(self.requests, [])
        self.dns.assert_not_awaited()

    async def test_business_drive_guard_blocks_redirect_before_contacting_drive(self):
        self.install([Response(status=302, headers={'Location': 'https://doc-00.googleusercontent.com/file'})])
        with self.assertRaisesRegex(PublicFileError, 'drive_confirmation'):
            await PublicFileSource().fetch('https://example.com/start', block_drive=True)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.dns.await_count, 1)

    async def test_owner_fetch_retains_drive_hop_when_final_host_is_public(self):
        self.install([Response(status=302, headers={'Location': 'https://drive.google.com/file/123'}),
            Response(status=302, headers={'Location': 'https://example.com/final.pdf'}), Response()])
        result = await PublicFileSource().fetch('https://example.com/start')
        self.assertEqual(result['origin_chain'], ('https://example.com/start',
            'https://drive.google.com/file/123', 'https://example.com/final.pdf'))
        self.assertEqual(result['source_url'], 'https://example.com/final.pdf')

    async def test_official_allowlist_requires_exact_valid_hosts(self):
        self.install([Response()])
        for hosts in (frozenset(), 'example.com', ('example.com/secret',), ('EXAMPLE.com',)):
            with self.assertRaises(PublicFileError):
                await PublicFileSource().fetch('https://example.com/a',allowed_hosts=hosts)
        with self.assertRaisesRegex(PublicFileError,'host_blocked'):
            await PublicFileSource().fetch('https://sub.example.com/a',allowed_hosts=('example.com',))
        self.assertEqual(self.requests,[]); self.assertEqual(self.dns.await_count,0)

    async def test_html_index_is_explicit_allowlisted_read_never_default_file_delivery(self):
        html=b'<html><body>Official document index</body></html>'
        self.install([Response(headers={'Content-Type':'text/html'},chunks=(html,))])
        with self.assertRaises(PublicFileError):
            await PublicFileSource().fetch('https://example.com/index',allow_html_index=True)
        self.assertEqual(self.requests,[])
        result=await PublicFileSource().fetch('https://example.com/index',
            allowed_hosts=('example.com',),allow_html_index=True)
        self.assertEqual(result['data'],html)

    async def test_connector_only_uses_validated_pins_despite_changed_dns(self):
        self.install([Response()],dns=[answers(PUBLIC),answers('127.0.0.1')])
        await PublicFileSource().fetch('https://example.com/file')
        resolver=self.connectors[0].kw['resolver']
        first=await resolver.resolve('example.com',443,socket.AF_UNSPEC)
        second=await resolver.resolve('example.com',443,socket.AF_UNSPEC)
        self.assertEqual([item['host'] for item in first],[PUBLIC])
        self.assertEqual(first,second); self.assertEqual(self.dns.await_count,1)
        self.assertEqual(first[0]['hostname'],'example.com')
        self.assertEqual(first[0]['flags'],socket.AI_NUMERICHOST|socket.AI_NUMERICSERV)

    async def test_real_aiohttp_connector_reaches_socket_boundary_with_only_checked_ip(self):
        # Exercise the actual installed resolver/connector stack, but interrupt
        # before socket creation. No network connection is ever made.
        dns=AsyncMock(side_effect=[answers(PUBLIC),answers('127.0.0.1')])
        captured=[]
        async def stop(**kwargs):
            captured.extend(info[4] for info in kwargs['addr_infos'])
            raise OSError('synthetic no-network stop')
        socket_boundary=AsyncMock(side_effect=stop)
        with patch.object(asyncio.get_running_loop(),'getaddrinfo',dns), \
             patch('aiohttp.connector.aiohappyeyeballs.start_connection',socket_boundary), \
             self.assertRaisesRegex(PublicFileError,'unavailable'):
            await PublicFileSource().fetch('https://example.com/a.pdf')
        self.assertEqual(dns.await_count,1)
        self.assertEqual(socket_boundary.await_count,1)
        self.assertEqual(captured,[(PUBLIC,443)])

    async def test_private_reserved_metadata_mapped_and_transition_ips_blocked(self):
        for address in ('127.0.0.1','10.0.0.1','172.16.0.1','192.168.1.1','169.254.169.254',
            '100.100.100.200','0.0.0.0','255.255.255.255','192.0.2.1','224.0.0.1',
            '::1','fe80::1','fc00::1','2001:db8::1','ff02::1','::ffff:127.0.0.1',
            '::ffff:93.184.216.34','64:ff9b::a00:1','2002:0a00:0001::1'):
            with self.subTest(address=address),self.assertRaises(PublicFileError):
                await _PinnedResolver('example.com',[address]).resolve('example.com',443)
        self.install([Response()],dns=[answers('169.254.169.254')])
        with self.assertRaisesRegex(PublicFileError,'address_blocked'):
            await PublicFileSource().fetch('https://example.com/file')
        self.assertEqual(self.requests,[])

    async def test_mixed_public_private_dns_fails_before_http(self):
        self.install([Response()],dns=[answers(PUBLIC,'10.0.0.1')])
        with self.assertRaisesRegex(PublicFileError,'address_blocked'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(self.requests,[])

    async def test_global_ipv6_and_literal_ips_have_valid_pins(self):
        self.install([Response()],dns=[answers(PUBLIC,PUBLIC6)])
        await PublicFileSource().fetch('https://example.com/a')
        pins=await self.connectors[0].kw['resolver'].resolve('example.com',443,socket.AF_UNSPEC)
        self.assertEqual([p['host'] for p in pins],[PUBLIC,PUBLIC6])
        self.assertEqual(await _resolve(PUBLIC),(PUBLIC,))
        self.assertEqual(await _resolve(PUBLIC6),(PUBLIC6,))
        self.assertEqual(_url('https://['+PUBLIC6+']/a'),'https://['+PUBLIC6+']/a')

    async def test_pinned_resolver_refuses_other_host_port_and_family(self):
        resolver=_PinnedResolver('example.com',[PUBLIC])
        for host,port,family in (('evil.example',443,socket.AF_INET),('example.com',80,socket.AF_INET),
                                 ('example.com',443,socket.AF_INET6)):
            with self.assertRaisesRegex(PublicFileError,'address_blocked'):
                await resolver.resolve(host,port,family)

    async def test_invalid_urls_credentials_query_fragments_and_token_paths(self):
        self.install([Response()])
        for url in ('http://example.com/a','file:///etc/passwd','ftp://example.com/a',
            'https://user:pass@example.com/a','https://example.com:8443/a',
            'https://localhost/a','https://metadata.google.internal/a','https://x.local/a',
            'https://example.com/a?token=secret','https://example.com/a#secret',
            'https://example.com/a?','https://example.com/a#','https://example.com/token/secret',
            'https://example.com/'+'a'*48,'https://example.com/a%0D%0Aheader',
            'https://example.com/a%250dheader','https://example.com/a%3ftoken',
            'https://example.com/a%253ftoken','https://example.com/a%zz',' https://example.com/a',
            'https://example.com/a\n','https://example.com\\@evil.com/a',
            'https://127.1/a','https://2130706433/a','https://0x7f.0.0.1/a',
            'https://[fe80::1%25eth0]/a','https://example.com./a'):
            with self.subTest(url=url),self.assertRaises(PublicFileError):
                await PublicFileSource().fetch(url)
        self.assertEqual(self.requests,[]); self.assertEqual(self.dns.await_count,0)

    async def test_redirect_revalidates_same_host_dns_rebinding(self):
        self.install([Response(status=302,headers={'Location':'/b'}),Response()],
            dns=[answers(PUBLIC),answers('10.0.0.1')])
        with self.assertRaisesRegex(PublicFileError,'address_blocked'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(len(self.requests),1); self.assertEqual(self.dns.await_count,2)
        self.assertTrue(self.responses[0].closed)

    async def test_redirect_to_private_or_credential_url_never_requests_target(self):
        for location in ('https://127.0.0.1/file','https://[::1]/file',
                         'https://example.com/file?token=secret','http://example.com/file',
                         '\nhttps://example.com/file','https://user:pass@example.com/file'):
            with self.subTest(location=location):
                self.install([Response(status=302,headers={'Location':location}),Response()])
                with self.assertRaises(PublicFileError): await PublicFileSource().fetch('https://example.com/a')
                self.assertEqual(len(self.requests),1)

    async def test_relative_public_redirect_succeeds_without_cookies(self):
        self.install([Response(status=302,headers={'Location':'../b.pdf','Set-Cookie':'secret=x'}),Response()])
        result=await PublicFileSource().fetch('https://example.com/dir/a')
        self.assertEqual(result['source_url'],'https://example.com/b.pdf')
        self.assertEqual(len(self.sessions),2)
        self.assertTrue(all(isinstance(s.kw['cookie_jar'],aiohttp.DummyCookieJar) for s in self.sessions))

    async def test_redirect_loop_and_limit_stop_at_four_hops(self):
        self.install([Response(status=302,headers={'Location':'/a'})])
        with self.assertRaisesRegex(PublicFileError,'redirect_blocked'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(len(self.requests),1)
        self.install([Response(status=302,headers={'Location':'/'+str(n)}) for n in range(5)])
        with self.assertRaisesRegex(PublicFileError,'redirect_blocked'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(len(self.requests),4)

    async def test_stream_limit_stops_early_without_length_header(self):
        response=Response(chunks=(b'123',b'45',b'NEVER READ'))
        self.install([response])
        with self.assertRaisesRegex(PublicFileError,'too_large'):
            await PublicFileSource().fetch('https://example.com/a',4)
        self.assertEqual(response.content.reads,2)
        self.assertTrue(response.closed and self.sessions[0].closed)

    async def test_content_length_limit_rejects_before_body(self):
        response=Response(headers={'Content-Length':'99999999'})
        self.install([response])
        with self.assertRaisesRegex(PublicFileError,'too_large'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(response.content.reads,0)

    async def test_encoding_lengths_and_duplicate_headers_fail_closed(self):
        cases=[({'Content-Encoding':'gzip'},'encoding_blocked'),
               ({'Content-Length':'-4'},'malformed'),({'Content-Length':'5'},'malformed'),
               ([('Content-Length','4'),('Content-Length','4')],'malformed'),
               ({'Content-Type':'invalid'},'malformed'),({'Content-Disposition':'x'*4097},'malformed')]
        for headers,code in cases:
            with self.subTest(headers=headers):
                self.install([Response(headers=headers)])
                with self.assertRaisesRegex(PublicFileError,code):
                    await PublicFileSource().fetch('https://example.com/a')

    async def test_untrusted_filename_is_normalized_bounded_and_never_executed(self):
        self.install([Response(headers={'Content-Disposition':"attachment; filename*=UTF-8''..%2F..%2F%D0%A4%D0%B0%D0%B9%D0%BB.pdf"})])
        result=await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(result['filename'],'Файл.pdf')
        self.assertEqual(result['mime_type'],'application/octet-stream')
        self.install([Response(headers={'Content-Disposition':'attachment; filename="'+'x'*200+'"'})])
        self.assertEqual(len((await PublicFileSource().fetch('https://example.com/a'))['filename']),160)

    async def test_status_and_dns_failures_are_redacted(self):
        self.install([Response(status=403,chunks=(b'SECRET',))])
        with self.assertRaises(PublicFileError) as caught:
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(str(caught.exception),'public_file_http_error')
        self.assertEqual(self.responses[0].content.reads,0)
        self.dns.side_effect=RuntimeError('PRIVATE SECRET DNS')
        with self.assertRaises(PublicFileError) as caught:
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(str(caught.exception),'public_file_unavailable')

    async def test_invalid_limits_do_not_contact_network(self):
        self.install([Response()])
        for maximum in (0,-1,True,8*1024*1024+1):
            with self.assertRaisesRegex(PublicFileError,'invalid_limit'):
                await PublicFileSource().fetch('https://example.com/a',maximum)
        self.assertEqual(self.dns.await_count,0)

    async def test_overall_timeout_includes_dns_and_semaphore_queue(self):
        self.install([Response()])
        async def wait(*args,**kwargs): await asyncio.Event().wait()
        self.dns.side_effect=wait
        with patch('public_file_source.TOTAL_SECONDS',.02),self.assertRaisesRegex(PublicFileError,'timeout'):
            await PublicFileSource().fetch('https://example.com/a')
        self.assertEqual(self.requests,[])
        source=PublicFileSource()
        await source._slots.acquire(); await source._slots.acquire()
        with patch('public_file_source.TOTAL_SECONDS',.02),self.assertRaisesRegex(PublicFileError,'timeout'):
            await source.fetch('https://example.com/a')
        self.assertEqual(self.dns.await_count,1)

    async def test_cancel_propagates_instead_of_faking_failure_or_retry(self):
        self.install([Response()])
        entered=asyncio.Event()
        async def wait(*args,**kwargs): entered.set(); await asyncio.Event().wait()
        self.dns.side_effect=wait
        task=asyncio.create_task(PublicFileSource().fetch('https://example.com/a'))
        await entered.wait(); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual(self.requests,[])


if __name__=='__main__': unittest.main()
