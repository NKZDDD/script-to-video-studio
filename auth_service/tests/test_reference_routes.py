import base64
import hashlib
import json
from uuid import uuid4

import pytest
from studio_auth import relay_api, relay_references
from test_admin import env, post
from test_provider_relay import client, deployed
from test_provisioning import DEVICE, verify


def test_local_video_requires_admin_r2_and_server_streams_verified_file(deployed, monkeypatch):
    import threading
    from contextlib import nullcontext
    from types import SimpleNamespace
    import requests
    from studio_auth.relay_worker import prepare_references

    c, auth, route = deployed
    assert post(c, "adapters/route", route).status_code == 200
    h = dict(client(c, "customer", "batch"), **{"X-Respect-Relay":"1", "X-Respect-Reference-Routing":"1"})
    _, _, kid, rev, field, *_ = verify(c, h).json()["provider_config"]["julun"]["api_key"].split("|")
    jid = str(uuid4())
    def call(action, **fields):
        return c.post("/api/v1/auth/relay/" + action, headers=h, json=dict(device_id=DEVICE, job=jid, **fields))
    storage = dict(endpoint="https://example.r2.cloudflarestorage.com", bucket="fixtures",
                   public_base_url="https://assets.example.com", prefix="refs", enabled=True,
                   access_key="fixture", secret_key="fixture")
    assert post(c, "storage", storage).status_code == 200
    assert post(c, "adapters/reference-route", dict(route, model="fixture", mode="server_r2")).status_code == 200
    content = bytes(4) + b"ftypisom" + bytes(relay_api.CHUNK)
    digest = hashlib.sha256(content).hexdigest()
    raw = json.dumps(dict(model="fixture", prompt="demo", extra={"video_refs":["relay-video:"+digest]})).encode()
    start = dict(provider="julun", key_id=kid, revision=rev, field=field, model="fixture", kind="video",
                 reference_mode="server_r2", checksum=hashlib.sha256(raw).hexdigest(),
                 videos=[dict(mime="video/mp4", size=len(content), digest=digest)])
    assert call("open", **start).status_code == 403
    assert post(c, "users/customer/storage", {"enabled":True}).status_code == 200
    assert call("open", **start).status_code == 200
    def part(data, **fields):
        return call("part", data=base64.b64encode(data).decode(), **fields)
    assert part(raw, offset=0).status_code == 200
    assert part(b"x", offset=0, video_slot=1).status_code == 422
    assert part(content[:relay_api.CHUNK], offset=0, video_slot=0).status_code == 200
    assert call("submit").status_code == 422
    assert part(content[relay_api.CHUNK:], offset=relay_api.CHUNK, video_slot=0).status_code == 200
    monkeypatch.setattr(relay_references.storage, "sign", lambda *args:"https://put.example/upload")
    uploaded = []
    def put(url, **options):
        uploaded.append((url, options["data"].read()))
        return nullcontext(SimpleNamespace(status_code=200))
    monkeypatch.setattr(requests, "put", put)
    finished = threading.Event()
    def run(spec, folder, progress):
        task = json.loads(raw)
        prepare_references(spec, task, SimpleNamespace(), folder)
        assert task["extra"]["video_refs"][0].startswith("https://assets.example.com/refs/")
        finished.set()
        return {"state":"ready"}
    monkeypatch.setattr(relay_api, "launch", run)
    assert call("submit").status_code == 200
    assert finished.wait(5)
    assert uploaded == [("https://put.example/upload", content)]


@pytest.mark.parametrize("mode", ["auto", "client_native"])
def test_batch_unconfigured_video_route_rejects_before_generation(mode):
    from studio_auth.service import AuthError
    store = dict(available=True, public_base_url="https://r2.example", prefix="account")
    task = dict(model="fixture", prompt="test", extra={"video_refs":["https://r2.example/account/test.mp4"]})
    row = dict(model="fixture", kind="video", application="batch", field="api_key")
    with pytest.raises(AuthError) as rejected:
        relay_api.validate_task(task, row, store, mode)
    assert rejected.value.code == "reference_mode"
    relay_api.validate_task(task, row, store, "client_r2")
    relay_api.validate_task(dict(task, extra={}), row, store, mode)


@pytest.mark.parametrize("app", ["batch", "studio"])
def test_client_r2_reference_grant_is_owner_job_and_model_bound(deployed, monkeypatch, app):
    c, auth, route = deployed
    route = dict(route, application=app)
    policy = dict(route, mode="client_r2", model="fixture")
    assert post(c, "adapters/reference-route", policy, csrf="invalid").status_code == 403
    saved = post(c, "adapters/reference-route", policy)
    assert saved.status_code == 200, saved.text
    inventory = c.get("/admin/api/adapters").json()
    assert dict(provider=route["provider"], application=app) not in inventory["routes"]
    assert post(c, "adapters/reference-route", dict(policy, provider="absent", mode="auto")).status_code == 409
    assert post(c, "adapters/route", route).status_code == 200
    h = dict(client(c, "customer", app), **{"X-Respect-Relay": "1", "X-Respect-Reference-Routing": "1"})
    cfg = verify(c, h).json()["provider_config"]["julun"]
    _, _, kid, revision, field, rules = cfg["api_key"].split("|")
    assert json.loads(base64.urlsafe_b64decode(rules)) == {"fixture":"client_r2"}
    jid = str(uuid4())
    def call(action, **kw):
        return c.post("/api/v1/auth/relay/" + action, headers=h, json=dict(job=jid, device_id=DEVICE, **kw))
    digest = hashlib.sha256(b"x").hexdigest()
    task = dict(model="fixture", prompt="demo", refs=["relay-ref:"+digest])
    raw = json.dumps(task).encode()
    meta = dict(bytes=1, content_type="image/png", slot=0, digest=digest, md5=base64.b64encode(hashlib.md5(b"x").digest()).decode())
    start = dict(provider="julun", key_id=kid, revision=revision, field=field,
                 kind="image", model="fixture", checksum=hashlib.sha256(raw).hexdigest())
    assert call("open", **start).status_code == 409
    assert call("open", **start, reference_mode="client_r2").status_code == 200
    denied = call("reference", **meta)
    assert denied.status_code == 403, denied.text
    settings = dict(endpoint="https://example.r2.cloudflarestorage.com", bucket="fixtures",
                    public_base_url="https://assets.example.com", prefix="refs", enabled=True,
                    access_key="fixture", secret_key="fixture")
    assert post(c,"storage",settings).status_code == 200
    assert post(c,"users/customer/storage",{"enabled":True}).status_code == 200
    monkeypatch.setattr(relay_references.storage, "sign", lambda *a:"https://put.example.com/image")
    signed = call("reference", **meta)
    assert signed.status_code == 200, signed.text
    assert set(signed.json()) == {"upload_url", "headers"}
    assert call("reference", **meta).json() == signed.json()
    assert call("reference", **dict(meta, bytes=2)).status_code == 409
    assert call("part", offset=0, data=base64.b64encode(raw).decode()).status_code == 200
    prepared = []
    def capture(spec, folder, progress=None):
        prepared.append(spec["prepared"])
        return {"state":"failed"}
    monkeypatch.setattr(relay_api, "launch", capture)
    assert call("submit").status_code == 200
    import time
    for _ in range(50):
        if prepared:
            break
        time.sleep(.02)
    assert "assets.example.com/refs/" in prepared[0]["0"]["url"]
    assert jid in prepared[0]["0"]["url"]


def test_native_ticket_only_accepts_server_issued_receipts():
    digest = "a"*64
    row = dict(kind="image", model="doubao-seedream-5-5-261028", field="api_key")
    task = dict(model=row["model"], prompt="test", refs=["relay-ref:"+digest])
    receipts = {0:dict(marker="relay-ref:"+digest, url="https://provider.example/result")}
    relay_api.validate_task(task, row, {}, "client_native", receipts)
    with pytest.raises(ValueError):
        relay_api.validate_task(task, row, {}, "client_native", {})
    with pytest.raises(ValueError):
        relay_api.validate_task(dict(task, refs=["https://provider.example/result"]), row, {}, "client_native", receipts)
    assert relay_references.prepare(None,"","", "client_native", receipts, task, {}) == {
        "0":{"url":"https://provider.example/result"}}



def test_native_worker_submits_only_bound_urls_and_never_uploads_again():
    from types import SimpleNamespace
    from studio_auth.relay_worker import prepare_references
    url = "https://example.test/native-ref"
    provider = SimpleNamespace()
    task = {"model": "doubao-seedream-5-5-261028", "refs": ["relay-ref:1", "relay-ref:1"]}
    spec = {"kind":"image", "reference_mode":"client_native", "prepared":{"0":{"url":url}, "1":{"url":url}}}
    prepare_references(spec, task, provider)
    assert provider._native_reference_urls(task["refs"], print, None) == [url,url]


def test_server_r2_worker_uploads_exact_bytes_once_before_using_url(monkeypatch):
    from types import SimpleNamespace
    from contextlib import nullcontext
    import requests
    from studio_auth.relay_worker import prepare_references
    calls = []
    def put(url, **opts):
        calls.append((url,opts))
        return nullcontext(SimpleNamespace(status_code=200))
    monkeypatch.setattr(requests,"put",put)
    task = dict(model="url-model", refs=["data:image/png;base64,YQ=="])
    spec = dict(kind="image", reference_mode="server_r2", prepared={
        "0":dict(upload_url="https://put.example", headers={}, url="https://read.example/image")})
    prepare_references(spec, task, SimpleNamespace(accepts_url=lambda *_:True))
    assert task["refs"] == ["https://read.example/image"]
    assert len(calls)==1 and calls[0][1]["data"] == b"a"


def test_cy_client_upload_then_relay_generation(deployed, monkeypatch):
    from studio_auth import provider_routes
    import time
    c, auth, route = deployed
    model = provider_routes.NATIVE_MODEL
    source = """
from .base import Provider
from PIL import Image
class CY(Provider):
    id = 'cangyuan'
    supports = ('image',)
    def _native_reference_urls(self, refs, log, cancel):
        raise AssertionError('Server tried to upload again')
    def generate_image(self, task, dest, **kw):
        assert self._native_reference_urls(task.refs, None, None) == ['https://result.example/ref']
        Image.effect_noise((128,128),50).save(dest, 'PNG')
"""
    (provider_routes.runtime()/"providers/cy_test.py").write_text(source,encoding="utf-8")
    bundle = dict(protocol=1,version="reference-test",modules={"cy_test":source},providers=[
        {"id":"cangyuan","name":"CY","module":"cy_test","class":"CY"}])
    sha = post(c,"adapters/import",{"bundle":bundle}).json()["sha256"]
    assert post(c,"adapters/publish",{"sha256":sha}).status_code == 200
    route = dict(route,sha256=sha,provider="cangyuan")
    assert post(c,"adapters/route",route).status_code == 200
    assert post(c,"adapters/reference-route",dict(route,model=model,mode="client_native")).status_code == 200
    key=post(c,"keys",dict(provider="cangyuan",name="CY",api_key="private-fixture",models=[model])).json()["id"]
    assert post(c,"users/customer/keys",{"key_ids":[key]}).status_code == 200
    h=dict(client(c,"customer","batch"),**{"X-Respect-Relay":"1","X-Respect-Reference-Routing":"1"})
    cfg=verify(c,h).json()["provider_config"]["cangyuan"]
    _,_,kid,rev,field,_=cfg["api_key"].split("|")
    jid=str(uuid4())
    def call(action, **params):
        return c.post("/api/v1/auth/relay/"+action, headers=h,json=dict(device_id=DEVICE, job=jid, **params))
    digest=hashlib.sha256(b"example").hexdigest()
    raw=json.dumps(dict(prompt="test",model=model,refs=["relay-ref:"+digest])).encode()
    assert call("open",provider="cangyuan",key_id=kid,revision=rev,field=field,kind="image",model=model,
                reference_mode="client_native",checksum=hashlib.sha256(raw).hexdigest()).status_code == 200
    def native(spec, body):
        assert spec["credential"] == "private-fixture" and body.digest == digest
        return dict(url="https://result.example/ref",upload_url="https://signed.example/put",headers={})
    monkeypatch.setattr(relay_references,"native_ticket",native)
    issued=call("reference",slot=0,digest=digest,md5=base64.b64encode(hashlib.md5(b"example").digest()).decode(),
                bytes=7,content_type="image/png")
    assert issued.json()==dict(upload_url="https://signed.example/put",headers={})
    assert call("part",offset=0,data=base64.b64encode(raw).decode()).status_code==200
    assert call("submit").status_code==200
    for _ in range(150):
        state=call("status").json()["state"]
        if state!="running":
            break
        time.sleep(.05)
    assert state=="ready"
    assert base64.b64decode(call("read",offset=0).json()["data"]).startswith(bytes.fromhex("89504e47"))
