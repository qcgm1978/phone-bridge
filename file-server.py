#!/usr/bin/env python3
"""Local static file server for life-agent.html file links.

Serves the filesystem root over http://127.0.0.1:8796 so the assistant
page can open absolute local paths (/Users/..., /tmp/..., ~/...) in a new
browser tab. Blocks hidden files/dirs (any path segment starting with '.')
so things like ~/.ssh and ~/.config are not exposed. Localhost only.

/__raw?p=<abs path> serves a file as text/plain without the real
extension in the URL, so Tampermonkey etc. don't hijack .user.js URLs.
"""
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse, parse_qs

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8796

SEARCH_DIRS = [
    "/Users/dickphilipp/Documents/xx/xx",
    "/Users/dickphilipp/Documents/xx/xx/src",
    "/Users/dickphilipp/Documents/phone-bridge",
    "/Users/dickphilipp/Documents/tampermonkey-scripts",
]
SEARCH_ROOT = "/Users/dickphilipp/Documents"
SEARCH_MAX_DEPTH = 3


def find_local(token):
    """Resolve a bare/relative path token to an existing file."""
    token = token.lstrip("/")
    candidates = [os.path.join(d, token) for d in SEARCH_DIRS]
    for c in candidates:
        if os.path.isfile(c):
            return c
    # shallow fallback: locate basename under ~/Documents (depth <= 3)
    base = os.path.basename(token)
    for root, dirs, files in os.walk(SEARCH_ROOT):
        depth = root[len(SEARCH_ROOT):].count(os.sep)
        if depth >= SEARCH_MAX_DEPTH:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if base in files:
            found = os.path.join(root, base)
            if token == base or found.endswith(token.replace("/", os.sep)):
                return found
    return None


def safe_fs_path(url_path):
    fs_path = os.path.normpath(os.path.join("/", unquote(url_path).lstrip("/")))
    parts = fs_path.split(os.sep)
    if not fs_path.startswith("/") or any(seg.startswith(".") for seg in parts if seg):
        return None
    return fs_path


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        p = safe_fs_path(path.split("?", 1)[0])
        return p if p else "/\0blocked"

    def do_GET(self):
        if self.path.startswith("/__raw"):
            self.handle_raw()
            return
        if self.path.startswith("/__find"):
            self.handle_find()
            return
        super().do_GET()

    def handle_find(self):
        p = parse_qs(urlparse(self.path).query).get("p", [""])[0]
        if not p:
            self.send_error(404)
            return
        found = find_local(p)
        if not found:
            self.send_error(404)
            return
        if found.endswith((".user.js", ".user.css")):
            location = "/__raw?p=" + found
        else:
            location = found
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_raw(self):
        p = parse_qs(urlparse(self.path).query).get("p", [""])[0]
        fs_path = safe_fs_path(p)
        if not fs_path or not os.path.isfile(fs_path):
            self.send_error(404)
            return
        try:
            with open(fs_path, "rb") as f:
                data = f.read()
        except OSError:
            self.send_error(403)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_head(self):
        if "\0" in self.translate_path(self.path):
            self.send_error(403, "Forbidden")
            return None
        return super().send_head()

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"serving / at http://127.0.0.1:{PORT}", flush=True)
    server.serve_forever()
