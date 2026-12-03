"""Pure, bounded attachment text extraction. No disk, network, or model access.

All returned text and display names remain untrusted attachment data. This
module grants no authority and does not establish the file author's identity.
Offsets count Unicode characters in extracted text (not source bytes/pages).
DOCX extraction covers the main document body only, without executing fields.
"""
from dataclasses import dataclass, field
import io
import re
import stat
import struct
import unicodedata
from xml.parsers import expat
import zipfile
import zlib


MAX_INPUT_BYTES = 8 * 1024 * 1024
MAX_TEXT_CHARS = 12000
WORD_NAMESPACES = frozenset({'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
                           'http://purl.oclc.org/ooxml/wordprocessingml/main'})
DOCX_MIME = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
DOCX_MAIN_TYPE = DOCX_MIME + '.main+xml'
CONTENT_TYPES_NS = 'http://schemas.openxmlformats.org/package/2006/content-types'
RELATIONSHIPS_NS = 'http://schemas.openxmlformats.org/package/2006/relationships'


@dataclass(frozen=True)
class DocumentPolicy:
    max_input_bytes: int = MAX_INPUT_BYTES
    max_text_chars: int = MAX_TEXT_CHARS
    max_entries: int = 128
    max_expanded_bytes: int = 16 * 1024 * 1024
    max_xml_bytes: int = 2 * 1024 * 1024
    max_compression_ratio: int = 100
    max_xml_depth: int = 64
    max_xml_nodes: int = 100000
    max_pdf_pages: int = 40
    max_pdf_objects: int = 10000

    def __post_init__(self):
        bounds = {'max_input_bytes':MAX_INPUT_BYTES,'max_text_chars':MAX_TEXT_CHARS,
            'max_entries':128,'max_expanded_bytes':16*1024*1024,'max_xml_bytes':2*1024*1024,
            'max_compression_ratio':100,'max_xml_depth':64,'max_xml_nodes':100000,
            'max_pdf_pages':40,'max_pdf_objects':10000}
        if any(type(getattr(self,key)) is not int or not 1 <= getattr(self,key) <= limit
               for key,limit in bounds.items()):
            raise ValueError('document_policy_invalid')


@dataclass(frozen=True)
class DocumentExtraction:
    text: str = field(repr=False)
    format: str
    status: str
    reason: str | None
    display_name: str
    input_bytes: int
    total_chars: int = 0
    omitted_chars: int = 0
    truncated_at: int | None = None
    source: str = 'attachment'
    untrusted: bool = True
    scope: str = 'full_text'
    warnings: tuple[str, ...] = ()


class _Rejected(Exception):
    pass


def _require(ok, reason):
    if not ok:
        raise _Rejected(reason)


def _display_name(filename):
    if not isinstance(filename,str):
        return 'Документ'
    # For display only; never used as a path, a relationship target, or identity.
    name=filename[-1024:].replace('\\','/').rsplit('/',1)[-1]
    name=''.join(ch for ch in name if unicodedata.category(ch) not in {'Cc','Cf','Cs'})
    return ' '.join(name.split())[:100] or 'Документ'


def _decode(data):
    try:
        if data.startswith((b'\xff\xfe\x00\x00',b'\x00\x00\xfe\xff')):
            raise _Rejected('document_encoding_unsupported')
        text=data.decode('utf-16' if data.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig',errors='strict')
    except UnicodeError:
        raise _Rejected('document_encoding_unsupported') from None
    _require(not any(ord(ch)<32 and ch not in '\t\n\r' or 0x7f<=ord(ch)<0xa0 for ch in text),
             'document_binary_content')
    return text.replace('\r\n','\n').replace('\r','\n')


class _Collector:
    def __init__(self,limit):
        self.limit=limit;self.parts=[];self.total=0;self.included=0

    def append(self,text):
        self.total+=len(text)
        remaining=self.limit-self.included
        if remaining>0 and text:
            kept=text[:remaining];self.parts.append(kept);self.included+=len(kept)

    def result(self,kind,name,size,*,scope='full_text',warnings=()):
        text=''.join(self.parts)
        truncated=self.total>len(text)
        return DocumentExtraction(text,kind,'truncated' if truncated else 'ok',
            'document_text_truncated' if truncated else None,name,size,self.total,self.total-len(text),
            len(text) if truncated else None,scope=scope,warnings=warnings)


def _parse_xml(data,policy,start=None,end=None,characters=None):
    _require(0<len(data)<=policy.max_xml_bytes,'docx_xml_size_limit')
    decoded=_decode(data)
    declaration=re.match(r'^<\?xml\s[^?]*?encoding\s*=\s*[\"\']([^\"\']+)[\"\']',decoded)
    if declaration:
        _require(declaration.group(1).lower() in {'utf-8','utf-16','utf-16le','utf-16be'},'document_encoding_unsupported')
    parser=expat.ParserCreate(namespace_separator='}')
    depth=nodes=0
    def begin(name,attrs):
        nonlocal depth,nodes
        depth+=1;nodes+=1
        _require(depth<=policy.max_xml_depth,'docx_xml_depth_limit')
        _require(nodes<=policy.max_xml_nodes,'docx_xml_node_limit')
        if start:start(name,attrs,depth)
    def finish(name):
        nonlocal depth
        if end:end(name,depth)
        depth-=1
    def unsafe(*_):
        raise _Rejected('docx_xml_unsafe')
    parser.StartElementHandler=begin;parser.EndElementHandler=finish
    parser.CharacterDataHandler=characters
    parser.StartDoctypeDeclHandler=unsafe;parser.EntityDeclHandler=unsafe
    parser.ExternalEntityRefHandler=unsafe
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        parser.Parse(data,True)
    except expat.ExpatError:
        raise _Rejected('docx_xml_invalid') from None


def _zip_preflight(data,policy):
    # Bound the central directory BEFORE ZipFile materializes entry objects.
    _require(data.startswith(b'PK\x03\x04'),'docx_archive_invalid')
    at=data.rfind(b'PK\x05\x06',max(0,len(data)-65557))
    _require(at>=0 and at+22<=len(data),'docx_archive_invalid')
    _,disk,cd_disk,on_disk,entries,cd_size,cd_offset,comment=struct.unpack_from('<4s4H2LH',data,at)
    _require(disk==0 and cd_disk==0 and on_disk==entries,'docx_multivolume_unsupported')
    _require(entries!=65535 and cd_size!=0xffffffff and cd_offset!=0xffffffff,'docx_zip64_unsupported')
    _require(0<entries<=policy.max_entries and cd_size<=128*1024,'docx_entry_limit')
    _require(at+22+comment==len(data) and 0<=cd_offset<at and cd_offset+cd_size==at,'docx_archive_invalid')
    return entries,cd_offset


def _safe_member(info,seen,policy,central_offset):
    name=info.filename
    parts=name.rstrip('/').split('/')
    _require(info.orig_filename==name and 0<len(name)<=256 and not name.startswith('/') and '\\' not in name and ':' not in name
             and all(part not in {'','..','.'} for part in parts)
             and all(unicodedata.category(ch) not in {'Cc','Cf','Cs'} for ch in name),'docx_unsafe_path')
    identity=name.casefold().rstrip('/')
    _require(identity not in seen,'docx_duplicate_entry');seen.add(identity)
    _require(not info.flag_bits & 0x41,'docx_encrypted_unsupported')
    _require(info.compress_type in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED),'docx_compression_unsupported')
    kind=stat.S_IFMT(info.external_attr>>16)
    _require(kind in (0,stat.S_IFREG,stat.S_IFDIR),'docx_unsafe_member')
    _require(0<=info.header_offset<central_offset and info.file_size>=0 and info.compress_size>=0,'docx_archive_invalid')
    _require(info.file_size<=policy.max_expanded_bytes,'docx_expansion_limit')
    _require(info.file_size<=policy.max_compression_ratio*max(1,info.compress_size),'docx_compression_ratio')
    _require(not any(part in {'activex','embeddings'} for part in identity.split('/'))
             and 'vbaproject' not in identity and not identity.endswith('.docm'),'docx_active_content_unsupported')


def _extract_docx(data,name,policy,query_terms=()):
    expected_count,central_offset=_zip_preflight(data,policy)
    collector=_Collector(policy.max_xml_bytes if query_terms else policy.max_text_chars)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        entries=package.infolist();seen=set()
        _require(len(entries)==expected_count,'docx_archive_invalid')
        for info in entries:_safe_member(info,seen,policy,central_offset)
        _require(sum(info.file_size for info in entries)<=policy.max_expanded_bytes,'docx_expansion_limit')
        members={info.filename:info for info in entries}
        _require({'[Content_Types].xml','_rels/.rels','word/document.xml'}<=members.keys(),'docx_missing_main_document')
        confirmed_type=confirmed_relation=False
        body_depth=text_depth=body_count=0
        def types_start(tag,attrs,depth):
            nonlocal confirmed_type
            _require(not any('macroenabled' in str(value).lower() or 'vbaproject' in str(value).lower()
                             for value in attrs.values()),'docx_active_content_unsupported')
            if tag==CONTENT_TYPES_NS+'}Override' and attrs.get('PartName')=='/word/document.xml':
                _require(attrs.get('ContentType')==DOCX_MAIN_TYPE,'docx_content_type_unsupported')
                confirmed_type=True
        def relation_start(tag,attrs,depth,*,root=False):
            nonlocal confirmed_relation
            if tag!=RELATIONSHIPS_NS+'}Relationship':return
            _require(attrs.get('TargetMode','Internal')=='Internal','docx_external_relationship_unsupported')
            target=attrs.get('Target','')
            _require(not re.match(r'^[A-Za-z][A-Za-z0-9+.-]*:',target) and not target.startswith(('//','\\')),
                     'docx_external_relationship_unsupported')
            if root and attrs.get('Type','').endswith('/officeDocument'):
                _require(target=='word/document.xml','docx_main_relationship_unsupported')
                confirmed_relation=True
        def body_start(tag,attrs,depth):
            nonlocal body_depth,text_depth,body_count
            ns,_,local=tag.rpartition('}')
            if depth==1:_require(ns in WORD_NAMESPACES and local=='document','docx_main_document_invalid')
            if ns not in WORD_NAMESPACES:return
            if local=='body':
                _require(body_depth==0,'docx_main_document_invalid')
                body_count+=1;body_depth=depth
            if body_depth:
                if local=='t':text_depth=depth
                elif local=='tab':collector.append('\t')
                elif local in {'br','cr'}:collector.append('\n')
        def body_end(tag,depth):
            nonlocal body_depth,text_depth
            ns,_,local=tag.rpartition('}')
            if ns not in WORD_NAMESPACES:return
            if text_depth==depth:text_depth=0
            if body_depth and local=='p':collector.append('\n')
            if body_depth==depth:body_depth=0
        for info in entries:
            if info.is_dir() or not info.filename.lower().endswith(('.xml','.rels')):continue
            _require(info.file_size<=policy.max_xml_bytes,'docx_xml_size_limit')
            with package.open(info) as stream:
                xml=stream.read(policy.max_xml_bytes+1)
            _require(len(xml)==info.file_size and len(xml)<=policy.max_xml_bytes,'docx_xml_size_limit')
            if info.filename=='[Content_Types].xml':_parse_xml(xml,policy,start=types_start)
            elif info.filename.endswith('.rels'):
                _parse_xml(xml,policy,start=lambda tag,attrs,depth:relation_start(tag,attrs,depth,root=info.filename=='_rels/.rels'))
            elif info.filename=='word/document.xml':
                _parse_xml(xml,policy,start=body_start,end=body_end,
                           characters=lambda text:collector.append(text) if text_depth else None)
            else:_parse_xml(xml,policy)
        _require(confirmed_type and confirmed_relation and body_count==1,'docx_main_document_invalid')
    if query_terms:
        return _focused_text(''.join(collector.parts),query_terms,'docx',name,len(data),policy)
    return collector.result('docx',name,len(data),scope='main_document',warnings=('docx_main_body_only',))


def validate_query_terms(terms):
    if (type(terms) is not tuple or len(terms)>16 or any(type(term) is not str
            or not 2<=len(term)<=40 or not re.fullmatch(r'[а-яёa-z0-9 -]+',term,re.I)
            for term in terms) or sum(map(len,terms))>240):
        raise ValueError('document_query_invalid')


class _QueryCollector:
    """Keep bounded verbatim windows from every PDF page, including late pages."""
    def __init__(self,limit,terms):
        self.limit=min(limit,2800);self.terms=tuple(dict.fromkeys(t.casefold() for t in terms))
        self.candidates=[];self.total=0

    def page(self,value,number):
        self.total+=len(value)+len(f'[Страница {number}]\n')+1
        folded=value.casefold();offsets=set()
        # Substrings are matched literally. Bounded candidates per term/page;
        # text is never evaluated, used for paths, or treated as instructions.
        for term in self.terms:
            start=0
            for _ in range(12):
                at=folded.find(term,start)
                if at<0:break
                offsets.add(max(0,at-250));start=at+len(term)
        for start in sorted(offsets):
            end=min(len(value),start+820)
            # Retain real paragraph/line boundaries when nearby, not a guessed
            # clause or page number. Ellipses explicitly mark omitted context.
            if start:
                boundary=value.rfind('\n',max(0,start-100),start)
                if boundary>=0:start=boundary+1
            boundary=value.find('\n',end,min(len(value),end+100))
            if boundary>=0:end=boundary
            excerpt=value[start:end].strip()
            text=excerpt.casefold()
            score=sum(min(3,text.count(term)) for term in self.terms)
            if not score:continue
            self.candidates.append((score,number,start,end,excerpt))
        self.candidates=sorted(self.candidates,key=lambda x:(-x[0],x[1],x[2]))[:48]

    def result(self,name,size,warnings,*,kind='pdf',total=None):
        selected=[]
        for item in self.candidates:
            if any(item[1]==old[1] and item[2]<old[3] and old[2]<item[3] for old in selected):continue
            selected.append(item)
            if len(selected)>=3:break
        text='\n\n'.join((f'[Страница {n}]\n' if kind=='pdf' else '')+f'…{value}…'
                         for _,n,_,_,value in sorted(selected,key=lambda x:(x[1],x[2])))[:self.limit]
        chars=self.total if total is None else total
        return DocumentExtraction(text,kind,'truncated','document_query_excerpt',name,size,
            chars,max(0,chars-len(text)),None,scope='pdf_text_layer_excerpt' if kind=='pdf' else 'text_excerpt',
            warnings=warnings+(('pdf_query_excerpt',) if kind=='pdf' else ('document_query_excerpt',)))


def _focused_text(text, terms, kind, name, size, policy):
    collector=_QueryCollector(policy.max_text_chars,terms)
    for start in range(0,len(text),16000):
        collector.page(text[start:start+16000],start)
    return collector.result(name,size,('docx_main_body_only',) if kind=='docx' else (),
                            kind=kind,total=len(text))


def _extract_pdf(data,name,policy,query_terms=()):
    """Text layer only. The caller must run this inside the limited worker.

    No OCR, image decoding, attachment extraction, actions or annotations are
    executed. Limits also apply in the parser; worker CPU/memory/time limits are
    an independent boundary around malformed object graphs/content streams.
    """
    from pypdf import PdfReader, apply_configuration
    from pypdf.errors import LimitReachedError
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, StreamObject
    collector=_Collector(policy.max_text_chars)
    query_collector=_QueryCollector(policy.max_text_chars,query_terms) if query_terms else None
    # Inspect dictionary keys after PDF name unescaping, never with a raw-byte
    # blacklist that could miss /Java#53cript or indirect action dictionaries.
    forbidden={'/OpenAction','/AA','/JS','/JavaScript','/Launch','/RichMedia',
               '/EmbeddedFiles','/EmbeddedFile','/Filespec','/EF','/FFilter',
               '/FDecodeParms','/AcroForm','/XFA','/Collection','/URI'}
    seen_refs=set();seen_containers=set();nodes=0
    def inspect(obj,depth=0):
        nonlocal nodes
        _require(depth<=64,'pdf_object_depth_limit')
        if isinstance(obj,IndirectObject):
            identity=(obj.idnum,obj.generation)
            if identity in seen_refs:return
            seen_refs.add(identity)
            _require(len(seen_refs)<=policy.max_pdf_objects,'pdf_object_limit')
            return inspect(obj.get_object(),depth+1)
        if isinstance(obj,(DictionaryObject,ArrayObject)):
            if id(obj) in seen_containers:return
            seen_containers.add(id(obj))
        nodes+=1
        _require(nodes<=policy.max_pdf_objects,'pdf_object_limit')
        if isinstance(obj,DictionaryObject):
            _require(not forbidden.intersection(obj.keys()),'pdf_active_content_unsupported')
            _require(str(obj.get('/Type','')) not in {'/Filespec','/EmbeddedFile','/Action'}
                     and str(obj.get('/S','')) not in {'/JavaScript','/Launch','/SubmitForm','/ImportData','/GoToR','/GoToE',
                         '/GoTo','/Thread','/Sound','/Movie','/Hide','/Named','/Rendition','/SetOCGState','/Trans','/GoTo3DView'}
                     and str(obj.get('/Subtype','')) not in {'/FileAttachment','/Movie','/Sound','/Screen','/RichMedia'}
                     and not (isinstance(obj,StreamObject) and '/F' in obj),
                     'pdf_active_content_unsupported')
            _require(len(obj)<=policy.max_pdf_objects,'pdf_object_limit')
            for value in obj.values():inspect(value,depth+1)
        elif isinstance(obj,ArrayObject):
            _require(len(obj)<=policy.max_pdf_objects,'pdf_object_limit')
            for value in obj:inspect(value,depth+1)
    try:
        # Public pypdf 6.19 configuration, scoped to this call and restored on exit.
        with apply_configuration(maximum_declared_stream_length=4*1024*1024,
                array_based_stream_maximum_output_length=4*1024*1024,
                zlib_maximum_output_length=4*1024*1024,lzw_maximum_output_length=4*1024*1024,
                run_length_maximum_output_length=4*1024*1024,jbig2_maximum_output_length=4*1024*1024,
                zlib_maximum_recovery_input_length=0,image_maximum_buffer_size=4*1024*1024,
                page_tree_maximum_entries=policy.max_pdf_pages+16,page_tree_maximum_depth=32,
                xform_maximum_invocations_per_extraction=100,jbig2dec_binary=None,
                disable_legacy_handling=True):
            reader=PdfReader(io.BytesIO(data),strict=True,root_object_recovery_limit=policy.max_pdf_objects)
            _require(not reader.is_encrypted,'pdf_encrypted_unsupported')
            inspect(reader.trailer)
            pages=reader.pages
            _require(0<len(pages)<=policy.max_pdf_pages,'pdf_page_limit')
            has_text=False;blank=False
            for number,page in enumerate(pages,1):
                value=page.extract_text(extraction_mode='plain')
                _require(isinstance(value,str),'pdf_text_invalid')
                _require(len(value)<=4*1024*1024,'pdf_text_limit')
                _require(not any(0xD800<=ord(ch)<=0xDFFF for ch in value),'pdf_text_invalid')
                # PDF text positioning sometimes contributes controls that are
                # not user text; omit these without treating them as instructions.
                value=''.join(ch for ch in value if ord(ch)>=32 or ch in '\t\n\r')
                value=value.replace('\r\n','\n').replace('\r','\n')
                if value.strip():
                    has_text=True
                    if query_collector is not None:query_collector.page(value,number)
                    else:
                        collector.append(f'[Страница {number}]\n')
                        collector.append(value);collector.append('\n')
                else:blank=True
            if not has_text:
                return DocumentExtraction('','pdf','unsupported','pdf_no_extractable_text',name,len(data),
                    scope='pdf_text_layer',warnings=('pdf_text_only_no_ocr',))
            warnings=('pdf_text_only_no_ocr',)+(('pdf_pages_without_text',) if blank else ())
            if query_collector is not None:return query_collector.result(name,len(data),warnings)
            return collector.result('pdf',name,len(data),scope='pdf_text_layer',warnings=warnings)
    except _Rejected:raise
    except LimitReachedError:
        raise _Rejected('pdf_resource_limit') from None
    except Exception:
        raise _Rejected('pdf_malformed') from None


def extract_document(data, *, filename=None, mime_type=None, policy=None, query_terms=()):
    """Return bounded untrusted content or fixed reasons; never raise file errors.

    Format hints alone never validate content. ZIP/PDF signatures take precedence;
    DOCX must pass package/XML checks. Text must decode with UTF-8 or BOM UTF-16.
    Unsupported encodings are explicit failures, without guessing Cyrillic text.
    """
    policy=DocumentPolicy() if policy is None else policy
    if not isinstance(policy,DocumentPolicy):raise ValueError('document_policy_invalid')
    validate_query_terms(query_terms)
    name=_display_name(filename);size=len(data) if type(data) is bytes else 0;kind='unknown'
    try:
        _require(type(data) is bytes,'document_input_invalid')
        _require(size>0,'document_empty')
        _require(size<=policy.max_input_bytes,'document_size_limit')
        _require(mime_type is None or isinstance(mime_type,str) and len(mime_type)<=256,'document_metadata_invalid')
        mime=mime_type.split(';',1)[0].strip().lower() if isinstance(mime_type,str) else ''
        extension=name.rsplit('.',1)[-1].lower() if '.' in name else ''
        if data.startswith(b'%PDF-'):
            kind='pdf'
            return _extract_pdf(data,name,policy,query_terms)
        if data.startswith(b'PK'):
            kind='docx'
            return _extract_docx(data,name,policy,query_terms)
        if mime==DOCX_MIME or extension in {'docx','docm'}:
            raise _Rejected('document_format_mismatch')
        kinds={'txt':'txt','md':'md','markdown':'md','csv':'csv'}
        mime_kinds={'text/plain':'txt','text/markdown':'md','text/x-markdown':'md','text/csv':'csv'}
        kind=mime_kinds.get(mime) or (kinds.get(extension) if mime in {'','application/octet-stream'} else None)
        if kind is None:
            return DocumentExtraction('','unknown','unsupported','document_type_unsupported',name,size)
        text=_decode(data)
        if query_terms:
            return _focused_text(text,query_terms,kind,name,size,policy)
        collector=_Collector(policy.max_text_chars);collector.append(text)
        return collector.result(kind,name,size)
    except _Rejected as error:
        return DocumentExtraction('',kind or 'unknown','rejected',error.args[0],name,size)
    except (zipfile.BadZipFile,zipfile.LargeZipFile,zlib.error,RuntimeError,ValueError,EOFError,NotImplementedError):
        return DocumentExtraction('',kind or 'unknown','rejected','document_malformed',name,size)
