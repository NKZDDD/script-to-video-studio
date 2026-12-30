import base64
import hashlib
import json
import shutil
import time
from uuid import uuid4

import pytest
from studio_auth import provider_routes, relay_api
from test_admin import PASSWORD, login, post
from test_admin import env as env  # noqa: PLC0414 - expose the existing pytest fixture
from test_provisioning import DEVICE, verify

# Installed only in the temporary test deployment. No external service or Key.
ADAPTER = """
from pathlib import Path
from PIL import Image
from .base import Provider

class Demo(Provider):
    id = 'julun'
    default_base_url = 'https://example.test'
    supports = ('image','video')
    def catalog_rows(self):
        assert self.session.api_key == 'mock-credential'
        return [{'id':'fixture','type':'image','supported_image_sizes':['4K']}]
    def generate_image(self, task, dest, **kwargs):
        assert self.session.api_key == 'mock-credential'
        assert task.refs[0].startswith('data:image/png;base64,')
        with Path('submitted-count').open('a') as file:
            file.write('1')
        import io
        import requests
        from unittest.mock import patch
        image = io.BytesIO()
        Image.effect_noise((128,128),50).save(image, 'PNG')
        def send(session, req, **options):
            resp = requests.Response()
            resp.status_code = 200
            resp.headers['x-request-id'] = 'upstream-test-id'
            resp._content = image.getvalue() if '/private-image' in req.url else b'{}'
            resp._content_consumed = True
            return resp
        with patch.object(requests.Session, 'send', send):
            self.session.request('POST', '/v1/images/uploads', json_body={'secret': 'omit-me'}, submit=False)
            requests.put('https://example.test/file?signature=omit-me', data=b'image')
            self.session.request('POST', '/v1/images/generations', json_body={'prompt':'omit-me'})
            self.session.request('GET', '/v1/tasks/opaque')
            self.session.save_item('https://example.test/private-image?signature=omit-me', dest)
    def generate_video(self, task, dest, **kwargs):
        header = bytes.fromhex('000000186674797069736f6d0000020069736f6d69736f32')
        Path(dest).write_bytes(header + bytes(2048))
"""


def client(c, name, app):
    headers = {"X-Studio-Flavor": "batch" if app == "batch" else "all"}
    response = c.post(
        "/api/v1/auth/login",
        headers=headers,
        json={"username": name, "password": PASSWORD, "device_id": DEVICE},
    )
    assert response.status_code == 200, response.text
    return dict(headers, Authorization="Bearer " + response.json()["access_token"])


@pytest.fixture
def deployed(env, tmp_path, monkeypatch):
    c, auth, _ = env
    original = provider_routes.runtime()
    runtime = tmp_path / "core"
    (runtime / "providers").mkdir(parents=True)
    for name in (
        "apiutil",
        "accounts",
        "reference_images",
        "model_catalog",
        "store",
        "local_timing",
    ):
        shutil.copyfile(original / (name + ".py"), runtime / (name + ".py"))
    shutil.copyfile(original / "providers/base.py", runtime / "providers/base.py")
    (runtime / "providers/demo.py").write_text(ADAPTER, encoding="utf-8")
    monkeypatch.setattr(provider_routes, "runtime", lambda: runtime)
    monkeypatch.setattr(relay_api, "runtime", lambda: runtime)
    login(c)
    keys = []
    for pid in ("julun", "ake"):
        key = post(
            c,
            "keys",
            {
                "provider": pid,
                "name": pid,
                "api_key": "mock-credential",
                "models": ["fixture"],
            },
        )
        assert key.status_code == 200, key.text
        keys.append(key.json()["id"])
    assert post(c, "users/customer/keys", {"key_ids": keys}).status_code == 200
    entry = {"id": "julun", "name": "测试", "module": "demo", "class": "Demo"}
    bundle = {
        "protocol": 1,
        "version": "relay-test",
        "modules": {"demo": ADAPTER},
        "providers": [entry, dict(entry, id="ake")],
    }
    sha = post(c, "adapters/import", {"bundle": bundle}).json()["sha256"]
    assert post(c, "adapters/publish", {"sha256": sha}).status_code == 200
    return (
        c,
        auth,
        {"sha256": sha, "application": "batch", "provider": "julun", "mode": "relay"},
    )


def test_policy_is_scoped_and_legacy_key_is_withheld(deployed):
    c, auth, policy = deployed
    studio = client(c, "customer", "studio")
    batch = client(c, "customer", "batch")
    assert post(c, "adapters/route", policy, csrf="bad").status_code == 403
    assert post(c, "adapters/route", policy).status_code == 200
    assert verify(c, studio).json()["provider_config"]["julun"]["api_key"] == "mock-credential"
    old = verify(c, batch).json()
    assert "mock-credential" not in str(old["provider_config"]["julun"])
    assert "请升级" in str(old["provider_config"]["julun"])
    assert old["provider_config"]["ake"]["api_key"] == "mock-credential"
    legacy = c.post(
        "/api/v1/auth/adapters",
        headers=batch,
        json={"device_id": DEVICE, "sha256": old["adapter_config"]["sha256"]},
    )
    assert "UpgradeRequired" in legacy.text
    auth.create_user("other", PASSWORD)
    login(c, "other")
    assert post(c, "adapters/route", policy).status_code == 403


@pytest.mark.parametrize(("kind", "app"), [("image", "batch"), ("image", "studio"), ("video", "batch")])
def test_relay_job_survives_route_change_and_duplicate_submission(deployed, kind, app):
    c, auth, policy = deployed
    policy = dict(policy, application=app)
    header = dict(client(c, "customer", app), **{"X-Respect-Relay": "1"})
    assert post(c, "adapters/route", policy).status_code == 200
    config = verify(c, header).json()["provider_config"]["julun"]
    _, _owner, kid, rev, field = config["api_key"].split("|")
    binding = {"provider": "julun", "key_id": kid, "revision": rev, "field": field}

    def call(action, params, headers=header):
        return c.post(
            "/api/v1/auth/relay/" + action,
            headers=headers,
            json=dict(params, device_id=DEVICE),
        )

    reply = call("catalog", binding)
    assert reply.status_code == 200, reply.text
    assert reply.json()["rows"] == [{"id": "fixture", "type": "image", "supported_image_sizes": ["4K"]}]
    jid = str(uuid4())
    job = {"job": jid}
    # One parameterization also exercises an actual wallet through worker completion,
    # repeated downloads and recovering a completed result after a server restart.
    funded = kind == 'image' and app == 'batch'
    if funded:
        from test_billing import balance, statement
        assert balance(c, 'customer', 100000).is_success
        assert post(c, 'billing/prices', dict(provider='julun', model='fixture', kind='image',
                    rate=15000, expected=None)).is_success
        assert c.post('/api/v1/auth/quota/reserve', headers=header, json=dict(
            device_id=DEVICE, event_id=jid, item=dict(provider='julun', model='fixture', kind='image',units=1))).is_success
    raw = json.dumps(
        {"model": "fixture", "prompt": "测试", "refs": ["data:image/png;base64,YQ=="]}
    ).encode()
    # Real images span a full base64-padded block and a shorter final block.
    raw += b" " * relay_api.CHUNK
    start = dict(
        binding,
        **job,
        kind=kind,
        model="fixture",
        checksum=hashlib.sha256(raw).hexdigest(),
    )
    assert call("open", dict(start, model="denied")).status_code == 403
    assert call("open", start).json()["state"] == "upload"
    assert call("open", dict(start, checksum="0" * 64)).status_code == 409
    for offset in range(0, len(raw), relay_api.CHUNK):
        part = dict(
            job,
            offset=offset,
            data=base64.b64encode(raw[offset : offset + relay_api.CHUNK]).decode(),
        )
        assert call("part", part).status_code == 200
        assert call("part", part).status_code == 200
    assert call("submit", job).json()["state"] == "running"
    assert call("submit", job).json()["state"] in ("ready", "running")
    assert post(c, "adapters/route", dict(policy, mode="direct")).status_code == 200
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        state = call("status", job).json()["state"]
        if state != "running":
            break
        time.sleep(0.05)
    assert state == "ready"
    first = call("read", dict(job, offset=0)).json()
    result = base64.b64decode(first["data"])
    assert len(result) == first["total"]
    if kind == "image":
        assert result.startswith(bytes.fromhex("89504e47"))
        assert (relay_api.directory(auth) / jid / "submitted-count").read_text() == "1"
    else:
        assert result[4:8] == b"ftyp"
    assert call("read", dict(job, offset=0)).json() == first
    with auth.store.connect(write=True) as db:
        db.execute("UPDATE relay_jobs SET state='unknown' WHERE id=?", (jid,))
    assert call("status", job).json()["state"] == "ready"
    if funded:
        receipt = statement(c, 'customer')
        assert receipt['wallet']['balance'] == 85000 and receipt['wallet']['held'] == 0
        assert [(r['event_id'],r['charged']) for r in receipt['items']] == [(jid,15000)]
    if kind == "image":
        filters = dict(source="relay", kind="provider", usage_event_id=jid, application=app)
        diag = c.get("/admin/api/users/customer/diagnostics", params=filters)
        assert diag.status_code == 200 and diag.json()["total"] == 5, diag.text
        events = diag.json()["events"]
        assert [e["operation"] for e in reversed(events)] == ["references", "references", "submit", "query", "download"]
        assert all(e["production"]["usage_event_id"] == jid and e["status"] == 200 for e in events)
        assert all(e["production"]["upstream_request_id"] == "upstream-test-id" for e in events)
        assert all(s not in diag.text for s in ("mock-credential", "omit-me", "private-image"))
        other_app = "studio" if app == "batch" else "batch"
        assert c.get("/admin/api/users/customer/diagnostics", params=dict(filters, application=other_app)).json()["total"] == 0
    auth.create_user("other", PASSWORD)
    assert call("status", job, client(c, "other", "batch")).status_code == 404
    assert call("read", dict(job, offset=0), client(c, "customer", "studio" if app == "batch" else "batch")).status_code == 404
    assert call("open", dict(start, job=str(uuid4()))).status_code == 409
