"""Loopback-only static preview. It never imports bot modules or reads secrets."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit
import argparse

ROOT = Path(__file__).resolve().parent
FILES = {
    "/miniapp/index.html": ("index.html", "text/html; charset=utf-8"),
    "/miniapp/style.css": ("style.css", "text/css; charset=utf-8"),
    "/miniapp/app.mjs": ("app.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/api.mjs": ("api.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/voice.mjs": ("voice.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/personalization.mjs": ("personalization.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/timing.mjs": ("timing.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/contacts.mjs": ("contacts.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/academic.mjs": ("academic.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/exports.mjs": ("exports.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/assistant.mjs": ("assistant.mjs", "text/javascript; charset=utf-8"),
    "/miniapp/demo.mjs": ("demo.mjs", "text/javascript; charset=utf-8"),
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.client_address[0] != "127.0.0.1":
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        if path in {"/", "/miniapp", "/miniapp/"}:
            path = "/miniapp/index.html"
        selected = FILES.get(path)
        if selected is None:
            self.send_error(404)
            return
        body = (ROOT / selected[0]).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", selected[1])
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self' https://telegram.org; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'self'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8778)
    options = parser.parse_args()
    if not 1024 <= options.port <= 65535:
        parser.error("Use a non-privileged port.")
    server = ThreadingHTTPServer(("127.0.0.1", options.port), Handler)
    print(f"Synthetic preview: http://127.0.0.1:{options.port}/miniapp/?demo=1", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
