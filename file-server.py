#!/usr/bin/env python3
"""Local static file server for life-agent.html file links.

Serves the filesystem root over http://127.0.0.1:8796 so the assistant
page can open absolute local paths (/Users/..., /tmp/..., ~/...) in a new
browser tab. Blocks hidden files/dirs (any path segment starting with '.')
so things like ~/.ssh and ~/.config are not exposed. Localhost only.
"""
import os
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8796


class Handler(SimpleHTTPRequestHandler):
    def translate_path(self, path):
        path = unquote(path.split("?", 1)[0].split("#", 1)[0])
        fs_path = os.path.normpath(os.path.join("/", path.lstrip("/")))
        parts = fs_path.split(os.sep)
        if not fs_path.startswith("/") or any(
            seg.startswith(".") for seg in parts if seg
        ):
            return "/\0blocked"
        return fs_path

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
