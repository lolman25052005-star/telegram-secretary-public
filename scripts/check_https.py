"""Independent Caddy/TLS probe. Takes a public Mini App URL, no credentials or cookies."""
import argparse
from urllib.parse import urlsplit
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, newurl):
        return None


def check(url):
    parsed = urlsplit(url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path != '/miniapp/'):
        raise ValueError('Use the exact public https://host/miniapp/ URL without credentials or query.')
    request = urllib.request.Request(url, headers={'User-Agent': 'Secretary-HTTPS-health/1'})
    # Standard verified certificate/hostname handling; never disable TLS verification.
    with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
        content = response.read(1_000_001)
        if (response.status != 200 or len(content) > 1_000_000
                or 'text/html' not in response.headers.get('Content-Type', '').lower()
                or b'app.mjs' not in content):
            raise ValueError('HTTPS endpoint did not return the Mini App shell.')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    args = parser.parse_args()
    try:
        check(args.url)
    except Exception:
        print('HTTPS/Mini App shell unavailable; check TLS, Caddy and upstream separately.')
        return 1
    print('HTTPS, certificate and Mini App shell checked. Authenticated API was not exercised.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
