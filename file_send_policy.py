"""Owner file-send policy over SERVER-resolved provenance, never client claims.

The owner permits Telegram, Gmail and public files without a second approval.
Google Drive provenance, ambiguous provenance and unknown adapters fail closed.
This grants file delivery only, not fact disclosure, homework or decision rights.
"""
from urllib.parse import unquote, urlsplit


def is_google_drive_url(value):
    """Conservative Drive/Docs/content-origin classification; not a URL validator."""
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        host = (parsed.hostname or '').lower().rstrip('.')
    except ValueError:
        return False
    if any(host == domain or host.endswith('.' + domain)
           for domain in ('drive.google.com', 'docs.google.com', 'drive.usercontent.google.com')):
        return True
    # Google content hosts are shared by several products; absent provenance we
    # cannot prove an exported/downloaded file did not originate on Drive.
    if any(host == domain or host.endswith('.' + domain)
           for domain in ('googleusercontent.com', 'googledrive.com')):
        return True
    path = unquote(parsed.path).lower()
    return (host in {'www.googleapis.com', 'content.googleapis.com', 'drive.googleapis.com'}
            and (host == 'drive.googleapis.com'
                 or path.startswith(('/drive/', '/download/drive/', '/upload/drive/'))))


def requires_confirmation(item):
    """Only trusted adapter objects may enter here; unknown origin stays gated."""
    if not isinstance(item, dict) or item.get('source') not in {'telegram', 'gmail', 'public'}:
        return True
    if item.get('drive_origin') is not None and item.get('drive_origin') is not False:
        return True
    urls = []
    for key in ('url', 'source_url', 'original_url', 'final_url'):
        if key in item:
            urls.append(item[key])
    if 'origin_chain' in item:
        chain = item['origin_chain']
        if not isinstance(chain, (tuple, list)) or not 1 <= len(chain) <= 5:
            return True
        urls.extend(chain)
    if item['source'] == 'public' and not urls:
        return True
    for value in urls:
        if not isinstance(value, str) or not value or len(value) > 2048:
            return True
        try:
            parsed = urlsplit(value)
            if (parsed.scheme.lower() != 'https' or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None):
                return True
        except ValueError:
            return True
        if is_google_drive_url(value):
            return True
    return False
