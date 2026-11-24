import json
import ssl
from uuid import uuid4

import pytest
import requests

from studio_auth.relay_trace import UpstreamTrace
from studio_auth import quota, relay_diagnostics
from test_admin import env, login
from test_quota import adjust, info


def test_download_tls_after_headers_keeps_http_status_and_task_spool(tmp_path, monkeypatch):
    trace = UpstreamTrace(tmp_path)
    trace.submitted = True

    def interrupted(*args, **kwargs):
        response = requests.Response()
        response.status_code = 200
        response.headers["x-request-id"] = "sk-do-not-log"

        def chunks(*args, **kwargs):
            yield b"partial"
            raise ssl.SSLEOFError("private-url-in-error")
        response.iter_content = chunks
        return response

    monkeypatch.setattr(requests.Session, "send", interrupted)
    with trace.transport(), pytest.raises(ssl.SSLEOFError):
        list(requests.get("https://cdn.invalid/private?signature=secret", stream=True).iter_content())
    text = trace.path.read_text()
    row = json.loads(text)
    assert (row["stage"], row["status"], row["category"]) == ("download", 200, "tls")
    assert all(value not in text for value in ("private", "secret", "sk-do-not-log", "cdn.invalid"))


def test_telemetry_io_failure_preserves_provider_result(tmp_path, monkeypatch):
    trace = UpstreamTrace(tmp_path / "missing-folder")
    response = requests.Response()
    response.status_code = 204
    monkeypatch.setattr(requests.Session, "send", lambda *a, **kw: response)
    original = requests.Session.request
    with trace.transport():
        assert requests.put("https://fixture.invalid/obj", data=b"image") is response
    assert requests.Session.request is original


def test_restarted_collector_replays_partial_events_without_touching_quota(env, tmp_path):
    client, auth, _ = env
    login(client)
    assert adjust(client, "customer", 2).is_success
    job = str(uuid4())
    with auth.store.connect(write=True) as db:
        uid = db.execute("SELECT id FROM users WHERE username='customer'").fetchone()[0]
        quota.reserve(db, uid, "batch", job, auth.now())
        db.execute("INSERT INTO relay_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (job, uid, "batch", "fixture", str(uuid4()), str(uuid4()), "api_key",
                    "model", "image", "running", "a"*64, auth.now()))
    before = info(client, "customer")["remaining"]
    assert before == 1
    item = dict(event_id=str(uuid4()), at=auth.now(), attempts=1, status=400,
                duration_ms=15, stage="submit", category="http")
    spool = tmp_path / "upstream-events.jsonl"
    spool.write_text(json.dumps(item), encoding="ascii")
    relay_diagnostics.flush(auth, job, tmp_path)
    with auth.store.connect() as db:
        assert not db.execute("SELECT 1 FROM request_diagnostics WHERE source='relay'").fetchone()
    with spool.open("ab") as out:
        out.write(b"\n")
    relay_diagnostics.flush(auth, job, tmp_path)
    # Simulate a cursor loss. The same event ID is safe to import again.
    with auth.store.connect(write=True) as db:
        db.execute("DELETE FROM relay_diagnostic_offsets WHERE job=?", (job,))
    relay_diagnostics.flush(auth, job, tmp_path)
    with auth.store.connect() as db:
        assert db.execute("SELECT count(*) FROM request_diagnostics WHERE source='relay'").fetchone()[0] == 1
        assert not db.execute("SELECT 1 FROM batch_usage_errors WHERE event_id=?", (job,)).fetchone()
        assert db.execute("SELECT state FROM quota_attempts WHERE event_id=?", (job,)).fetchone()[0] == "held"
    assert info(client, "customer")["remaining"] == before
