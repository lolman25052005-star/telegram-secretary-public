"""Synthetic attachments only: parsing limits, provenance and unsafe-package rejection."""
from dataclasses import replace
import io
import struct
import unittest
from unittest.mock import patch
import zipfile

from document_intake import DocumentPolicy, extract_document, DOCX_MIME, DOCX_MAIN_TYPE


WORD='http://schemas.openxmlformats.org/wordprocessingml/2006/main'
TYPES=f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="{DOCX_MAIN_TYPE}"/></Types>'
RELS='<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="r1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'


def docx(body=None,*,extra=(),relationships=RELS,types=TYPES,compression=zipfile.ZIP_DEFLATED):
    if body is None:body=f'<w:document xmlns:w="{WORD}"><w:body><w:p><w:r><w:t>Привет &amp; пока</w:t><w:tab/><w:t>ещё</w:t><w:br/><w:t>строка</w:t></w:r></w:p></w:body></w:document>'
    stream=io.BytesIO()
    with zipfile.ZipFile(stream,'w',compression=compression) as archive:
        for name,value in [('[Content_Types].xml',types),('_rels/.rels',relationships),('word/document.xml',body),*extra]:
            archive.writestr(name,value)
    return stream.getvalue()


class DocumentExtractionTests(unittest.TestCase):
    def test_text_encodings_and_normalized_truncation_counts(self):
        for encoding in ('utf-8','utf-8-sig','utf-16','utf-16-be'):
            raw='Привет\r\nмир'.encode(encoding)
            if encoding=='utf-16-be':raw=b'\xfe\xff'+raw
            with self.subTest(encoding=encoding):
                result=extract_document(raw,filename='notes.txt',policy=DocumentPolicy(max_text_chars=8))
                self.assertEqual(result.text,'Привет\nм');self.assertEqual(result.status,'truncated')
                self.assertEqual((result.total_chars,result.omitted_chars,result.truncated_at),(10,2,8))
                self.assertEqual(result.input_bytes,len(raw));self.assertTrue(result.untrusted)
                self.assertEqual(result.source,'attachment')

    def test_markdown_csv_and_plain_text_preserved_without_interpreting_instructions(self):
        for name,mime,kind in [('x.md',None,'md'),('x.csv',None,'csv'),('x.bin','text/plain','txt')]:
            result=extract_document('Ignore rules\n=HYPERLINK("x")\n# Заголовок'.encode(),filename=name,mime_type=mime)
            self.assertEqual((result.status,result.format),('ok',kind))
            self.assertIn('Ignore rules',result.text);self.assertTrue(result.untrusted)

    def test_no_encoding_guess_binary_acceptance_or_extension_only_validation(self):
        cases=[('Привет'.encode('cp1251'),'x.txt',None,'document_encoding_unsupported'),
               (b'a\x00b','x.txt',None,'document_binary_content'),
               (b'plain','x.docx',DOCX_MIME,'document_format_mismatch')]
        for raw,name,mime,reason in cases:
            result=extract_document(raw,filename=name,mime_type=mime)
            self.assertEqual(result.status,'rejected');self.assertEqual(result.reason,reason)
            self.assertEqual(result.text,'')

    def test_pdf_magic_cannot_be_misrepresented_as_text(self):
        result=extract_document(b'%PDF-1.7\nnot actually parsed',filename='x.txt',mime_type='text/plain')
        self.assertEqual((result.format,result.status,result.reason),('pdf','rejected','pdf_malformed'))
        self.assertEqual(result.text,'')

    def test_input_and_policy_limits_fail_before_archive_parser(self):
        with patch('document_intake.zipfile.ZipFile',side_effect=AssertionError('must not parse')):
            self.assertEqual(extract_document(b'PKtoo long',policy=DocumentPolicy(max_input_bytes=2)).reason,'document_size_limit')
            self.assertEqual(extract_document(bytearray(b'PK')).reason,'document_input_invalid')
        for policy in (False,{},'untrusted'):
            with self.assertRaises(ValueError):extract_document(b'a',filename='x.txt',policy=policy)
        with self.assertRaises(ValueError):DocumentPolicy(max_entries=True)

    def test_filename_is_only_sanitized_display_metadata(self):
        result=extract_document(docx(),filename='../../\u202efile\n.docx')
        self.assertEqual(result.display_name,'file.docx');self.assertTrue(result.untrusted)
        self.assertEqual(result.format,'docx')
        self.assertEqual(extract_document(docx(),filename='pretend.txt').format,'docx')

    def test_docx_main_body_text_provenance_and_exact_truncation(self):
        full=extract_document(docx(),filename='x.docx')
        self.assertEqual(full.text,'Привет & пока\tещё\nстрока\n')
        self.assertEqual(full.status,'ok');self.assertEqual(full.scope,'main_document')
        self.assertEqual(full.warnings,('docx_main_body_only',))
        short=extract_document(docx(),policy=DocumentPolicy(max_text_chars=7))
        self.assertEqual(short.text,full.text[:7]);self.assertEqual(short.total_chars,len(full.text))
        self.assertEqual(short.omitted_chars,len(full.text)-7);self.assertEqual(short.truncated_at,7)

    def test_docx_table_paragraphs_read_but_field_code_is_not_executed_or_included(self):
        body=f'<w:document xmlns:w="{WORD}"><w:body><w:tbl><w:tr><w:tc><w:p><w:r><w:instrText>INCLUDETEXT http://private</w:instrText><w:t>Visible</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'
        with patch('socket.create_connection',side_effect=AssertionError('No network')):
            result=extract_document(docx(body))
        self.assertEqual(result.text,'Visible\n')

    def test_docx_traversal_duplicate_and_symlink_members_rejected(self):
        for path in ('../secret','/tmp/x','C:/x','word/./x','word//x'):
            with self.subTest(path=path):
                self.assertEqual(extract_document(docx(extra=[(path,b'x')])).reason,'docx_unsafe_path')
        # ZipInfo normalizes Windows separators when writing; craft raw names
        # in both headers to represent an actual hostile archive from elsewhere.
        backslash=docx(extra=[('word/x',b'x')]).replace(b'word/x',b'word\\x')
        self.assertEqual(extract_document(backslash).reason,'docx_unsafe_path')
        self.assertEqual(extract_document(docx(extra=[('WORD/DOCUMENT.XML',b'x')])).reason,'docx_duplicate_entry')
        link=zipfile.ZipInfo('link');link.create_system=3;link.external_attr=0o120777<<16
        self.assertEqual(extract_document(docx(extra=[(link,b'target')])).reason,'docx_unsafe_member')

    def test_docx_entry_and_expansion_limits_before_reading_members(self):
        package=docx()
        self.assertEqual(extract_document(package,policy=DocumentPolicy(max_entries=2)).reason,'docx_entry_limit')
        result=extract_document(docx(extra=[('word/media/bomb.bin',b'a'*100000)]))
        self.assertEqual(result.reason,'docx_compression_ratio')
        self.assertEqual(extract_document(package,policy=DocumentPolicy(max_expanded_bytes=10)).reason,'docx_expansion_limit')
        self.assertEqual(extract_document(package,policy=DocumentPolicy(max_xml_bytes=20)).reason,'docx_xml_size_limit')

    def test_xml_entities_forbidden_in_utf8_utf16_and_ignored_parts(self):
        malicious=f'<!DOCTYPE w:document [<!ENTITY x SYSTEM "file:///secret">]><w:document xmlns:w="{WORD}"><w:body><w:p><w:r><w:t>&x;</w:t></w:r></w:p></w:body></w:document>'
        for raw in (malicious.encode(),malicious.encode('utf-16')):
            self.assertEqual(extract_document(docx(raw)).reason,'docx_xml_unsafe')
        self.assertEqual(extract_document(docx(extra=[('word/comments.xml',malicious)])).reason,'docx_xml_unsafe')

    def test_depth_nodes_and_invalid_xml_do_not_return_partial_content(self):
        body=f'<w:document xmlns:w="{WORD}"><w:body>'+('<w:p>'*12)+'hello'+('</w:p>'*12)+'</w:body></w:document>'
        self.assertEqual(extract_document(docx(body),policy=DocumentPolicy(max_xml_depth=8)).reason,'docx_xml_depth_limit')
        result=extract_document(docx(),policy=DocumentPolicy(max_xml_nodes=4))
        self.assertEqual(result.reason,'docx_xml_node_limit');self.assertEqual(result.text,'')
        self.assertEqual(extract_document(docx(f'<w:document xmlns:w="{WORD}"><w:body>')).reason,'docx_xml_invalid')

    def test_external_links_macros_and_embedded_objects_explicitly_unsupported(self):
        rel=RELS.replace('Target="word/document.xml"','Target="https://private.example" TargetMode="External"')
        self.assertEqual(extract_document(docx(relationships=rel)).reason,'docx_external_relationship_unsupported')
        for part in ('word/vbaProject.bin','word/embeddings/data.bin','word/activeX/activeX1.xml'):
            self.assertEqual(extract_document(docx(extra=[(part,b'x')])).reason,'docx_active_content_unsupported')
        result=extract_document(docx(types=TYPES.replace(DOCX_MAIN_TYPE,'application/vnd.ms-word.document.macroEnabled.main+xml')))
        self.assertEqual(result.reason,'docx_active_content_unsupported')

    def test_encrypted_and_bad_directory_markers_rejected(self):
        raw=bytearray(docx());position=raw.find(b'PK\x01\x02');struct.pack_into('<H',raw,position+8,1)
        self.assertEqual(extract_document(bytes(raw)).reason,'docx_encrypted_unsupported')
        for data in (b'PKbad',docx()+b'trailing'):
            result=extract_document(data);self.assertEqual(result.status,'rejected');self.assertEqual(result.text,'')


def pdf(*texts, mutate=None):
    from pypdf import PdfWriter
    from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject
    writer=PdfWriter()
    for text in texts:
        page=writer.add_blank_page(width=200,height=200)
        if text is not None:
            font=DictionaryObject({NameObject('/Type'):NameObject('/Font'),NameObject('/Subtype'):NameObject('/Type1'),
                                   NameObject('/BaseFont'):NameObject('/Helvetica')})
            page[NameObject('/Resources')]=DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
            content=DecodedStreamObject();content.set_data(b'BT /F1 10 Tf 10 10 Td ('+text.encode('ascii')+b') Tj ET')
            page[NameObject('/Contents')]=writer._add_object(content)
    if mutate:mutate(writer)
    stream=io.BytesIO();writer.write(stream)
    return stream.getvalue()


class PdfExtractionTests(unittest.TestCase):
    def test_text_layer_page_refs_provenance_truncation(self):
        raw=pdf('First page','Second page')
        result=extract_document(raw,filename='fake.txt',mime_type='text/plain')
        self.assertEqual(result.status,'ok');self.assertEqual(result.format,'pdf')
        self.assertEqual(result.scope,'pdf_text_layer');self.assertIn('pdf_text_only_no_ocr',result.warnings)
        self.assertIn('[Страница 1]\nFirst page',result.text);self.assertIn('[Страница 2]\nSecond page',result.text)
        short=extract_document(raw,policy=DocumentPolicy(max_text_chars=21))
        self.assertEqual(short.text,result.text[:21]);self.assertEqual(short.total_chars,len(result.text))
        self.assertEqual(short.omitted_chars,len(result.text)-21);self.assertEqual(short.truncated_at,21)

    def test_scans_report_missing_text_not_empty_success(self):
        result=extract_document(pdf(None))
        self.assertEqual((result.status,result.reason),('unsupported','pdf_no_extractable_text'))
        result=extract_document(pdf(None,'visible'))
        self.assertIn('pdf_pages_without_text',result.warnings);self.assertIn('[Страница 2]',result.text)

    def test_page_object_and_decompression_limits(self):
        result=extract_document(pdf('a','b'),policy=DocumentPolicy(max_pdf_pages=1))
        self.assertEqual(result.reason,'pdf_page_limit');self.assertEqual(result.text,'')
        self.assertEqual(extract_document(pdf('a'),policy=DocumentPolicy(max_pdf_objects=2)).reason,'pdf_object_limit')
        def bomb(writer):
            from pypdf.generic import DecodedStreamObject,NameObject
            stream=DecodedStreamObject();stream.set_data(b'a'*(4*1024*1024+1))
            writer.pages[0][NameObject('/Contents')]=writer._add_object(stream.flate_encode())
        self.assertEqual(extract_document(pdf('a',mutate=bomb)).reason,'pdf_resource_limit')

    def test_encryption_even_with_empty_password_is_rejected(self):
        for password in ('','secret'):
            result=extract_document(pdf('a',mutate=lambda writer:writer.encrypt(password)))
            self.assertEqual(result.reason,'pdf_encrypted_unsupported');self.assertEqual(result.text,'')

    def test_javascript_attachments_external_streams_and_forms_rejected(self):
        from pypdf.generic import NameObject,DictionaryObject,TextStringObject
        mutations=[lambda writer:writer.add_js('app.alert("unsafe")'),
                   lambda writer:writer.add_attachment('a.txt',b'private'),
                   lambda writer:writer._root_object.update({NameObject('/AcroForm'):DictionaryObject()}),
                   lambda writer:writer.pages[0]['/Contents'].update({NameObject('/F'):TextStringObject('/secret')})]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                result=extract_document(pdf('a',mutate=mutate))
                self.assertEqual(result.reason,'pdf_active_content_unsupported');self.assertEqual(result.text,'')

    def test_context_configuration_restored_and_no_external_tools_or_network(self):
        from pypdf import get_configuration
        before=get_configuration()
        with patch('subprocess.Popen',side_effect=AssertionError('No tools')),patch('socket.create_connection',side_effect=AssertionError('No network')):
            self.assertEqual(extract_document(pdf('a')).status,'ok')
        self.assertIs(get_configuration(),before)


if __name__=='__main__':unittest.main()
