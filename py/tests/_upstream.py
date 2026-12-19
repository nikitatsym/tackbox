"""Test doubles for upstream sources: a local HTTP server and fake executables."""

from __future__ import annotations

import hashlib
import os
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Upstream:
    """Serves `files` by URL path and counts the requests per path. A path in
    `hold` sends half its body and waits for `release` before the rest."""

    def __init__(self, files: dict[str, bytes], chunk_delay: float = 0.0):
        self.files = files
        self.chunk_delay = chunk_delay
        self.hits: dict[str, int] = {}
        self.hold: set[str] = set()
        self.release = threading.Event()
        self.started = threading.Event()
        self.base = ""

    def url(self, name: str) -> str:
        return f"{self.base}/{name}"


@contextmanager
def serve(files: dict[str, bytes], chunk_delay: float = 0.0):
    upstream = Upstream(files, chunk_delay)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the http.server hook name
            name = self.path.lstrip("/")
            upstream.hits[name] = upstream.hits.get(name, 0) + 1
            body = upstream.files.get(name)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            half = len(body) // 2
            for start in range(0, len(body), 4096):
                if name in upstream.hold and start >= half and not upstream.release.is_set():
                    upstream.started.set()
                    upstream.release.wait(60)
                self.wfile.write(body[start:start + 4096])
                if upstream.chunk_delay:
                    time.sleep(upstream.chunk_delay)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    upstream.base = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield upstream
    finally:
        upstream.release.set()
        server.shutdown()
        server.server_close()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fake_tool(directory: Path, name: str, version_line: str, log: Path) -> Path:
    """An executable `name` on any OS that appends its argv to `log` and prints
    `version_line`. Windows finds the .cmd through PATHEXT."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / f"{name}-fake.py"
    script.write_text(
        "import sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as out:\n"
        f"    out.write({name!r} + ' ' + ' '.join(sys.argv[1:]) + '\\n')\n"
        f"print({version_line!r})\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        exe = directory / f"{name}.cmd"
        exe.write_text(f'@"{sys.executable}" "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = directory / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    return exe
