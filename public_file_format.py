"""File identity checks, not a claim that a document is authentic or malware-free."""
from pathlib import PurePosixPath
import re


def validate_public_format(data, filename, mime):
    from public_file_source import PublicFileError
    def require(ok):
        if not ok:
            raise PublicFileError('public_file_format_mismatch')
    require(type(data) is bytes and bool(data))
    # A login/error page must never acquire a PDF/document name or authority.
    # Fetch already bounds total bytes. Scan that bounded payload linearly so
    # padding or a forged binary header cannot move HTML past a sniff window.
    require(mime not in {'text/html', 'application/xhtml+xml', 'image/svg+xml'})
    require(not re.search(br'<(?:!doctype\s+html|html\b|head\b|body\b|script\b|svg\b)', data, re.I))
    formats = [
        ('pdf', {'.pdf'}, {'application/pdf'}, data.startswith(b'%PDF-')),
        ('png', {'.png'}, {'image/png'}, data.startswith(b'\x89PNG\r\n\x1a\n')),
        ('jpeg', {'.jpg', '.jpeg'}, {'image/jpeg'}, data.startswith(b'\xff\xd8\xff')),
        ('gif', {'.gif'}, {'image/gif'}, data.startswith((b'GIF87a', b'GIF89a'))),
        ('webp', {'.webp'}, {'image/webp'}, data[:4] == b'RIFF' and data[8:12] == b'WEBP'),
        ('zip', {'.zip', '.docx', '.xlsx', '.pptx', '.odt', '.ods', '.odp'},
         {'application/zip', 'application/x-zip-compressed',
          'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
          'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
          'application/vnd.openxmlformats-officedocument.presentationml.presentation',
          'application/vnd.oasis.opendocument.text', 'application/vnd.oasis.opendocument.spreadsheet',
          'application/vnd.oasis.opendocument.presentation'}, data.startswith((b'PK\x03\x04', b'PK\x05\x06'))),
        ('office', {'.doc', '.xls', '.ppt'}, {'application/msword', 'application/vnd.ms-excel',
          'application/vnd.ms-powerpoint'}, data.startswith(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1')),
        ('mp4', {'.mp4', '.m4a', '.mov'}, {'video/mp4', 'audio/mp4', 'video/quicktime'}, data[4:8] == b'ftyp'),
        ('ogg', {'.ogg', '.opus'}, {'audio/ogg', 'application/ogg'}, data.startswith(b'OggS')),
        ('mp3', {'.mp3'}, {'audio/mpeg'}, data.startswith(b'ID3') or data[:2] in (b'\xff\xfb', b'\xff\xf3', b'\xff\xf2')),
        ('rtf', {'.rtf'}, {'application/rtf', 'text/rtf'}, data.startswith(b'{\\rtf')),
    ]
    extension = PurePosixPath(filename).suffix.lower()
    actual = next((entry for entry in formats if entry[3]), None)
    expected = next((entry for entry in formats if extension in entry[1]), None)
    typed = next((entry for entry in formats if mime in entry[2]), None)
    if expected or typed:
        require(actual is not None and (not expected or actual[0] == expected[0])
                and (not typed or actual[0] == typed[0]))
    if actual:
        require(mime == 'application/octet-stream' or mime in actual[2])
        # Unknown download names are retained; misleading known extensions are not.
        require(not extension or extension in actual[1])
        return
    require(extension in {'', '.txt', '.csv', '.md', '.json'}
            and mime in {'application/octet-stream', 'text/plain', 'text/csv', 'text/markdown', 'application/json'})
    try:
        text = data.decode('utf-8-sig')
    except UnicodeError:
        require(False)
    require(not any(ord(char) < 32 and char not in '\t\n\r' for char in text))
