"""Strict, bounded Telegram Desktop JSON upload; no filenames or paths consumed."""
from email.parser import BytesHeaderParser
from email.policy import default
import json
import re

from archive_history import MAX_IMPORT_BYTES
from miniapp_auth import MiniAppError


MAX_RECIPIENTS = 200
MAX_MULTIPART = MAX_IMPORT_BYTES + 65536


def parse_upload(raw, content_type):
    if type(raw) is not bytes or not 0 < len(raw) <= MAX_MULTIPART:
        raise MiniAppError('archive_size_limit', 413)
    if not isinstance(content_type, str) or len(content_type) > 300:
        raise MiniAppError('archive_invalid', 422)
    try:
        header = BytesHeaderParser(policy=default).parsebytes(('Content-Type: ' + content_type + '\r\n\r\n').encode('ascii'))
        boundary = header.get_boundary()
        if (header.defects or header.get_content_type() != 'multipart/form-data'
                or not isinstance(boundary, str) or not re.fullmatch(r'[A-Za-z0-9\-]{1,70}', boundary)):
            raise ValueError
        chunks = raw.split(b'--' + boundary.encode('ascii'))
        if len(chunks) != 5 or chunks[0] or chunks[-1] not in (b'--', b'--\r\n'):
            raise ValueError
        fields = {}
        for part in chunks[1:-1]:
            if not part.startswith(b'\r\n') or not part.endswith(b'\r\n'):
                raise ValueError
            heads, sep, payload = part[2:-2].partition(b'\r\n\r\n')
            if not sep or len(heads) > 2048:
                raise ValueError
            headers = BytesHeaderParser(policy=default).parsebytes(heads + b'\r\n\r\n')
            if headers.defects or any(key.lower() not in {'content-disposition', 'content-type'} for key in headers):
                raise ValueError
            if len(headers.get_all('Content-Disposition', [])) != 1 or len(headers.get_all('Content-Type', [])) > 1:
                raise ValueError
            disposition = headers['Content-Disposition']
            if disposition is None or disposition.defects:
                raise ValueError
            name = headers.get_param('name', header='content-disposition')
            if headers.get_content_disposition() != 'form-data' or name not in {'file', 'recipients', 'idempotency_key'} or name in fields:
                raise ValueError
            if name == 'file':
                if not 0 < len(payload) <= MAX_IMPORT_BYTES:
                    raise MiniAppError('archive_size_limit', 413)
                if headers.get_content_type() not in {'application/json', 'application/octet-stream', 'text/plain'}:
                    raise ValueError
                fields[name] = payload
            else:
                if headers.get_filename() is not None or len(payload) > (60000 if name == 'recipients' else 80):
                    raise ValueError
                fields[name] = payload.decode('utf-8', errors='strict')
        if set(fields) != {'file', 'recipients', 'idempotency_key'}:
            raise ValueError
        recipients = json.loads(fields['recipients'])
        if (not isinstance(recipients, list) or not 1 <= len(recipients) <= MAX_RECIPIENTS
                or any(not isinstance(value, str) or re.fullmatch(r'[A-Za-z0-9_-]{1,256}', value) is None for value in recipients)
                or len(set(recipients)) != len(recipients)
                or re.fullmatch(r'[A-Za-z0-9_-]{20,80}', fields['idempotency_key']) is None):
            raise ValueError
        return fields['file'], recipients, fields['idempotency_key']
    except MiniAppError:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, UnicodeError, RecursionError):
        raise MiniAppError('archive_invalid', 422) from None
