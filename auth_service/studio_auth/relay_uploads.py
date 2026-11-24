"""Schedule upstream reference transfers across the relay's isolated worker processes."""

import io
import re
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from functools import wraps
from urllib.parse import urlsplit
from uuid import uuid4

from requests.adapters import HTTPAdapter


@contextmanager
def ticket_lease(path):
    try:
        with closing(sqlite3.connect(path)) as lease:
            lease.execute("BEGIN EXCLUSIVE")
            yield
    finally:
        try:
            path.unlink(missing_ok=True)
        except PermissionError:
            pass  # A Windows waiter still has it open; job retention will remove it.


def upload_kind(request):
    method = request.method
    path = urlsplit(request.url).path.lower()
    # A signed PUT can have an arbitrary object path and no image extension.
    if method == "PUT" or (method in ("GET", "POST") and re.search(r"/presign[^/]*(?:/|$)", path)):
        return "separate"
    if method != "POST":
        return None
    if re.search(r"/(?:upload[^/]*|assets|files|media)(?:/|$)", path):
        return "separate"
    content_type = request.headers.get("Content-Type", "").lower()
    if "multipart/form-data" in content_type:
        # Some adapters use multipart even for scalar form fields.
        body = request.body
        if not isinstance(body, bytes) or b'filename="' in body:
            return "with_body"
    if content_type.startswith(("image/", "application/octet-stream")):
        return "with_body"
    if "json" in content_type and isinstance(request.body, (bytes, str)):
        markers = ('"data:image/', '"inline_data"', '"inlineData"', '"data_b64"', '"image_base64"')
        for marker in markers:
            if (marker.encode() if isinstance(request.body, bytes) else marker) in request.body:
                return "with_body"
    return None


class UploadQueue:
    def __init__(self, folder):
        self.folder = folder
        self.waited = 0.0
        self.preparing = ContextVar("preparing_reference", default=False)

    def network_clock(self):
        return time.monotonic() - self.waited

    @contextmanager
    def reference(self, cancel=None):
        # Adapters can group a signed ticket with the PUT that consumes it.
        with self.turn():
            token = self.preparing.set(True)
            try:
                yield
            finally:
                self.preparing.reset(token)

    @contextmanager
    def turn(self):
        start = time.monotonic()
        # Each turn has its own OS-backed lease, including when a job uploads several
        # images. A worker killed while waiting or sending releases its lock on exit.
        lease_name = "upload-" + uuid4().hex + ".sqlite3"
        root = self.folder.parent
        with ticket_lease(self.folder / lease_name), closing(
            sqlite3.connect(root / "reference-queue.sqlite3", timeout=30)
        ) as queue:
            with queue:
                queue.execute("BEGIN IMMEDIATE")
                queue.execute("CREATE TABLE IF NOT EXISTS waiting (ticket INTEGER PRIMARY KEY AUTOINCREMENT,"
                              " job TEXT NOT NULL, lease TEXT NOT NULL)")
                ticket = queue.execute("INSERT INTO waiting(job,lease) VALUES (?,?)",
                                       (self.folder.name, lease_name)).lastrowid
                ahead = queue.execute("SELECT job,lease FROM waiting WHERE ticket<? ORDER BY ticket",
                                      (ticket,)).fetchall()
            try:
                for job, name in ahead:
                    predecessor = root / job / name
                    try:
                        with closing(sqlite3.connect(predecessor.resolve().as_uri() + "?mode=rw",
                                                     uri=True, timeout=3600)) as barrier:
                            barrier.execute("BEGIN EXCLUSIVE")
                    except sqlite3.OperationalError:
                        if predecessor.exists():
                            raise
                with queue:
                    queue.execute("DELETE FROM waiting WHERE ticket<?", (ticket,))
                self.waited += time.monotonic() - start
                yield
            finally:
                with queue:
                    queue.execute("DELETE FROM waiting WHERE ticket=?", (ticket,))

    @contextmanager
    def transport(self):
        # A worker runs a single task. Install at the prepared-request boundary so
        # both the common HTTP session and providers using requests directly participate.
        send = HTTPAdapter.send

        @wraps(send)
        def scheduled(adapter, request, *args, **kwargs):
            if self.preparing.get():
                return send(adapter, request, *args, **kwargs)
            kind = upload_kind(request)
            if kind is None:
                return send(adapter, request, *args, **kwargs)
            with ExitStack() as slot:
                slot.enter_context(self.turn())
                body = request.body
                if kind == "with_body" and isinstance(body, str) and body.isascii():
                    body = body.encode("ascii")
                if kind == "with_body" and isinstance(body, bytes):
                    # Preserve headers, exact bytes and the original request for redirects.
                    # urllib3 consumes the body to EOF before it waits for response headers.
                    request = request.copy()
                    request.body = QueuedBody(body, slot, self)
                return send(adapter, request, *args, **kwargs)

        HTTPAdapter.send = scheduled
        try:
            yield
        finally:
            HTTPAdapter.send = send


class QueuedBody(io.BytesIO):
    def __init__(self, body, slot, queue):
        super().__init__(body)
        self.slot = slot
        self.queue = queue
        self.released = False

    def read(self, size=-1):
        data = super().read(size)
        if size != 0:
            if data and self.released:  # A transport retry rewound this body.
                self.slot.enter_context(self.queue.turn())
                self.released = False
            elif not data and not self.released:
                self.slot.close()
                self.released = True
        return data
