"""Bounded local document worker. No filenames are used as paths or commands."""
import asyncio
import json
from pathlib import Path
import sys


async def read_document(data, *, filename=None, mime_type=None, query_terms=()):
    if type(data) is not bytes or not 0 < len(data) <= 8 * 1024 * 1024:
        raise ValueError('document_size_limit')
    from miniapp_voice import _process
    from document_intake import validate_query_terms
    validate_query_terms(query_terms)
    header = json.dumps({'filename': (filename or '')[:180],
                         'mime_type': (mime_type or '')[:100],
                         'query_terms': query_terms}, ensure_ascii=False).encode() + b'\n'
    # Separate process: a malformed parser input cannot monopolize the event loop.
    output = await _process(sys.executable, ['-I', str(Path(__file__).resolve()), '--worker'],
                            header + data, maximum=160000)
    result = json.loads(output)
    if (type(result) is not dict or result.get('status') not in {'ok', 'truncated', 'unsupported', 'rejected'}
            or not isinstance(result.get('text'), str) or len(result['text']) > 12000):
        raise ValueError('document_invalid_result')
    return result


def _worker():
    # Linux production also bounds address space and CPU, independently of input
    # byte size. Windows development uses the parent timeout and output bound.
    if sys.platform != 'win32':
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (192 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    # -I intentionally removes the script directory. Add only this fixed package
    # directory, never a document-supplied import/search path.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import dataclasses
    from document_intake import extract_document
    header = sys.stdin.buffer.readline(2049)
    if len(header) > 2048 or not header.endswith(b'\n'):
        raise ValueError('document_header_invalid')
    meta = json.loads(header)
    data = sys.stdin.buffer.read(8 * 1024 * 1024 + 1)
    result = extract_document(data, filename=meta.get('filename'), mime_type=meta.get('mime_type'),
                              query_terms=tuple(meta.get('query_terms', ())))
    sys.stdout.write(json.dumps(dataclasses.asdict(result), ensure_ascii=True))


if __name__ == '__main__':
    try:
        if sys.argv[1:] != ['--worker']:
            raise ValueError('document_worker_only')
        _worker()
    except Exception:
        # Never print document bytes, parsed text, filenames or parser exceptions.
        sys.exit(2)
