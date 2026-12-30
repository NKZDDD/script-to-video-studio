"""Exercise scheduling in isolated relay workers; no network calls or provider credentials."""
import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest
import requests

from studio_auth import provider_routes, relay_api
from studio_auth.relay_uploads import UploadQueue, upload_kind


ADAPTER = """
from pathlib import Path
from io import BytesIO
import time
import requests
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.response import HTTPResponse
from PIL import Image
from .base import Provider
from .cangyuan import CangyuanProvider

def upstream(pool, method, url, **kwargs):
    response = b'{}'
    if url.endswith('/v1/images/uploads'):
        Path('ticket-request').touch()
        while Path('hold-signature').exists():
            time.sleep(.025)
        response = b'{"headers":{}, "url":"https://fixture.test/ref", "upload_url":"https://fixture.test/object"}'
    if method == 'PUT':
        index = len(list(Path.cwd().glob('uploaded-*'))) + 1
        Path('uploading').touch()
        while Path('hold-upload').exists():
            time.sleep(.025)
        if Path('reject-upload').exists():
            raise ValueError('mock upload rejected')
        Path(f'uploaded-{index}').touch()
    return HTTPResponse(status=200, body=BytesIO(response), preload_content=False)

HTTPConnectionPool.urlopen = upstream
class Example(Provider):
    id = 'provider-a'
    def generate_image(self, task, dest, **kwargs):
        for ref in task.refs:
            requests.put(ref, data=b'fixture')
        requests.post('https://example.test/generate', json={'refs': task.refs})
        Path('generating').touch()
        while Path('hold-generation').exists():
            time.sleep(.025)
        Image.effect_noise((128, 128), 50).save(dest, 'PNG')
class Other(Example):
    id = 'provider-b'
class NativeCY(CangyuanProvider):
    def generate_image(self, task, dest, **kwargs):
        assert self._native_reference_urls(task.refs, kwargs['log'], None) == ['https://fixture.test/ref']
        Image.effect_noise((128, 128), 50).save(dest, 'PNG')
"""


def until(check):
    deadline = time.monotonic() + 30
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail("timed out waiting for relay worker test state")
        time.sleep(.04)


@pytest.fixture
def workers(tmp_path):
    runtime = provider_routes.runtime()
    core = tmp_path / "core"
    (core / "providers").mkdir(parents=True)
    for name in ("accounts", "apiutil", "reference_images", "model_catalog", "store", "local_timing",
                 "providers/base", "providers/cangyuan"):
        shutil.copyfile(runtime / (name + ".py"), core / (name + ".py"))
    (core / "providers/queue_test.py").write_text(ADAPTER, encoding="utf8")
    running = []

    def start(name, *flags, refs=True, provider="Example"):
        folder = tmp_path / name
        folder.mkdir()
        for flag in flags:
            (folder / flag).touch()
        images = ["https://example.test/a", "https://example.test/b"] if refs else []
        if provider == "NativeCY":
            images = ["data:image/png;base64,iVBORw0KGgo="]
        (folder / "payload").write_text(json.dumps(dict(prompt="test", model="doubao-seedream-5-5-261028",
                                                       refs=images)), encoding="utf8")
        proc = subprocess.Popen([sys.executable, "-I", str(relay_api.WORKER), str(core)],
                                stdin=subprocess.PIPE, cwd=folder)
        running.append(proc)
        proc.stdin.write(json.dumps(dict(kind="image", base="", credential="fixture", entry={
            "id": {"Example": "provider-a", "Other": "provider-b", "NativeCY": "cangyuan"}[provider],
            "class": provider, "module": "queue_test"})).encode())
        proc.stdin.close()
        return folder, proc

    yield start
    for proc in running:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


def queued(folder):
    db = folder.parent / "reference-queue.sqlite3"
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as con:
        return bool(con.execute("SELECT 1 FROM waiting WHERE job=?", (folder.name,)).fetchone())


def ready(folder, proc):
    assert proc.wait(timeout=30) == 0
    return json.loads((folder / "reply.json").read_text("utf8"))["state"] == "ready"


def test_fifo_across_providers_allows_overlapping_generation(workers):
    first, proc1 = workers("first", "hold-upload", "hold-generation")
    until(lambda: (first / "uploading").exists())
    second, proc2 = workers("second", "hold-upload", provider="Other")
    until(lambda: queued(second))
    third, proc3 = workers("third")
    until(lambda: queued(third))
    prompt_only, proc4 = workers("prompt-only", refs=False)
    assert ready(prompt_only, proc4)
    time.sleep(10.1)  # Longer than the CY HTTP connect timeout.
    assert not (second / "uploading").exists() and not (third / "uploading").exists()
    (first / "hold-upload").unlink()
    until(lambda: (second / "uploading").exists())
    assert (first / "uploaded-1").exists()
    assert not (third / "uploading").exists()
    (second / "hold-upload").unlink()
    assert ready(second, proc2) and ready(third, proc3)
    assert proc1.poll() is None
    (first / "hold-generation").unlink()
    assert ready(first, proc1)
    for folder in (first, second, third):
        assert (folder / "uploaded-2").exists()
    events = [json.loads(line) for line in (second / "upstream-events.jsonl").read_text().splitlines()]
    assert events[0]["stage"] == "references" and events[0]["duration_ms"] < 10000
    assert not queued(first) and not queued(second) and not queued(third)


def test_native_cy_finishes_signed_put_before_next_provider(workers):
    first, cy = workers("native", "hold-signature", "hold-upload", provider="NativeCY")
    until(lambda: (first / "ticket-request").exists())
    second, other = workers("other", provider="Other")
    until(lambda: queued(second))
    (first / "hold-signature").unlink()
    until(lambda: (first / "uploading").exists())
    assert not (second / "uploading").exists()
    (first / "hold-upload").unlink()
    assert ready(first, cy) and ready(second, other)


@pytest.mark.parametrize("crash", [False, True])
def test_upload_failure_or_killed_workers_do_not_block_queue(workers, crash):
    first, proc1 = workers("first", "hold-upload", "reject-upload")
    until(lambda: (first / "uploading").exists())
    middle, proc2 = workers("middle")
    until(lambda: queued(middle))
    last, proc3 = workers("last")
    until(lambda: queued(last))
    proc2.kill()
    proc2.wait(timeout=10)
    assert not (last / "uploading").exists()
    if crash:
        proc1.kill()
        proc1.wait(timeout=10)
    else:
        (first / "hold-upload").unlink()
        assert not ready(first, proc1)
    assert ready(last, proc3)
    assert not queued(first) and not queued(middle) and not queued(last)


@pytest.mark.parametrize("payload", [
    dict(files={"image": ("ref.png", b"x" * (8 * 1024 * 1024), "image/png")}),
    dict(json={"contents": [{"parts": [{"inline_data": {"data": "YWJj", "mime_type": "image/png"}}]}]}),
    dict(json={"images": ["data:image/png;base64,YWJj"]}),
])
def test_body_releases_before_synchronous_generation_response(tmp_path, payload):
    job = tmp_path / "job"
    job.mkdir()
    received, release = Event(), Event()
    observed = {}

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            observed["bytes"] = self.rfile.read(int(self.headers["Content-Length"]))
            received.set()
            release.wait(15)
            self.send_response(200)
            self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Endpoint)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with requests.Session() as session, UploadQueue(job).transport(), ThreadPoolExecutor(1) as pool:
            session.trust_env = False
            req = session.prepare_request(requests.Request("POST", f"http://127.0.0.1:{server.server_port}/generate", **payload))
            original = req.body
            assert upload_kind(req) == "with_body"
            result = pool.submit(session.send, req, timeout=12)
            try:
                assert received.wait(8)
                until(lambda: not queued(job))
                assert not result.done() and observed["bytes"] == original
            finally:
                release.set()
            assert result.result().status_code == 200 and req.body is original
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("method, path, options, kind", [
    ("POST", "/v1/images/uploads", {"json": {"content_md5": "abc"}}, "separate"),
    ("PUT", "/signed/object", {"data": b"image"}, "separate"),
    ("POST", "/v1/media", {"files": {"file": ("a.jpg", b"image")}}, "separate"),
    ("POST", "/generate", {"json": {"images": ["https://storage.example/ref"]}}, None),
    ("GET", "/uploads/generated.png", {}, None),
    ("GET", "/status", {}, None),
])
def test_upload_detection(method, path, options, kind):
    req = requests.Request(method, "https://example.test" + path, **options).prepare()
    assert upload_kind(req) == kind
