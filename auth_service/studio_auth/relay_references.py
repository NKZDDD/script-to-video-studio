"""Per-job reference upload grants. The client never supplies a native result URL."""
import base64
import hashlib
import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

from fastapi import Request
from pydantic import Field

from . import storage
from .admin import Body
from .provider_routes import NATIVE_MODEL, NATIVE_PROVIDER
from .relay_trace import UpstreamTrace
from .service import AuthError


class Reference(Body):
    device_id: str = Field(min_length=16, max_length=128)
    job: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")
    slot: int = Field(ge=0, le=127)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    md5: str = Field(pattern=r"^[A-Za-z0-9+/]{22}==$")
    bytes: int = Field(ge=1, le=storage.MAX_BYTES)
    content_type: str = Field(pattern=r"^image/(png|jpeg|webp|gif)$")


def load(db, jid):
    policy = db.execute("SELECT mode FROM relay_reference_policy WHERE job=?", (jid,)).fetchone()
    receipts = {
        r["slot"]: {"marker": "relay-ref:" + r["digest"], "url": r["url"]}
        for r in db.execute("SELECT * FROM relay_reference_slots WHERE job=?", (jid,))
    }
    return policy[0] if policy else "auto", receipts


def r2_ticket(auth, uid, jid, slot, digest, mime, count, lifetime):
    with auth.store.connect() as db:
        cfg, rev, enabled = storage._load(db)
        grant = db.execute("SELECT enabled FROM user_r2 WHERE user_id=?", (uid,)).fetchone()
    if not enabled or not grant or not grant[0]:
        raise AuthError(403, "storage_denied", "请先为该账号开启素材 R2 上传授权")
    video = isinstance(slot, str) and slot.startswith("video-")
    supported = mime in storage.VIDEO_TYPES if video else mime.startswith("image/") and mime in storage.TYPES
    limit = storage.MAX_VIDEO_BYTES if video else storage.MAX_BYTES
    if not supported or not 0 < count <= limit:
        raise AuthError(422, "reference_type", "参考素材格式或大小超出素材 R2 限制")
    key = f"{cfg['prefix']}/{uid}/{rev}/{jid}/{slot}-{digest}{storage.TYPES[mime]}"
    try:
        put = storage.sign(cfg, key, SimpleNamespace(bytes=count, content_type=mime), lifetime)
    except Exception:
        raise AuthError(503, "storage_sign_failed", "素材 R2 上传签名失败") from None
    return {"upload_url": put, "headers": {"Content-Type": mime}, "url": cfg["public_base_url"] + "/" + key}


def native_ticket(spec, body):
    from .relay_api import launch
    with tempfile.TemporaryDirectory() as folder:
        ticket = launch(dict(spec, kind="reference_ticket", metadata={
            "bytes": body.bytes, "content_type": body.content_type, "content_md5": body.md5
        }), Path(folder))
    put = urlsplit(ticket.get("upload_url", ""))
    read = urlsplit(ticket.get("url", ""))
    if (put.scheme != "https" or not (put.hostname or "").endswith(".r2.cloudflarestorage.com")
            or put.username or put.password or put.port not in (None, 443)
            or read.scheme != "https" or not read.hostname or read.username or read.password):
        raise ValueError("invalid provider ticket")
    headers = ticket.get("headers")
    if not isinstance(headers, dict) or any(
        k.lower() not in ("content-type", "content-md5", "content-length", "cache-control")
        or not isinstance(v, str) or "\r" in v or "\n" in v for k, v in headers.items()
    ):
        raise ValueError("invalid provider headers")
    return ticket


def existing_ticket(db, jid, body, now):
    row = db.execute("SELECT * FROM relay_reference_slots WHERE job=? AND slot=?", (jid, body.slot)).fetchone()
    if row is None:
        return None
    metadata = json.loads(row["metadata"])
    if row["digest"] != body.digest or metadata != [body.bytes, body.content_type, body.md5]:
        raise AuthError(409, "reference_conflict", "原任务的参考图内容发生变化")
    if now - row["issued"] >= 120:
        raise AuthError(409, "reference_expired", "原上传凭据已过期，请重新准备参考图，尚未提交生成")
    return json.loads(row["ticket"])


def issue(body: Reference, request: Request):
    from .relay_api import CATALOG_SLOTS, directory, grant, identity, owned
    from . import relay_diagnostics
    auth, app, uid = identity(body, request)
    auth.rate([("relay_reference:" + uid, 3000)])
    jid = str(body.job)
    with auth.store.connect() as db:
        row = owned(db, uid, app, jid)
        mode, _ = load(db, jid)
        if row["state"] != "upload" or mode not in ("client_native", "client_r2"):
            raise AuthError(409, "route_changed", "该任务当前不接收客户端参考图")
        spec, _ = grant(db, app, uid, row["provider"], row["key_id"], row["revision"], row["field"])
        if mode == "client_r2":
            _, _, enabled = storage._load(db)
            assigned = db.execute("SELECT enabled FROM user_r2 WHERE user_id=?", (uid,)).fetchone()
            if not enabled or not assigned or not assigned[0]:
                raise AuthError(403, "storage_denied", "账号未获素材 R2 上传授权")
        cached = existing_ticket(db, jid, body, auth.now())
        if cached:
            return cached
    if mode == "client_native":
        if (row["provider"], row["model"]) != (NATIVE_PROVIDER, NATIVE_MODEL) or body.bytes > 20 * 1024**2 or body.content_type == "image/gif":
            raise AuthError(422, "reference_type", "该模型的临时存储仅支持 20 MiB 以内的 PNG、JPEG 或 WebP")
        if not CATALOG_SLOTS.acquire(timeout=3):
            raise AuthError(429, "relay_busy", "参考图签名繁忙，请稍后重试")
        trace = UpstreamTrace(directory(auth) / jid)
        start = time.monotonic()
        try:
            ticket = native_ticket(spec, body)
        except Exception as exc:
            trace.finish("references", start, {"attempts": 1}, exc)
            raise AuthError(502, "reference_sign_failed", "服务商签发临时上传地址失败，尚未提交生成") from None
        else:
            trace.finish("references", start, {"attempts": 1, "status": 200})
        finally:
            CATALOG_SLOTS.release()
            relay_diagnostics.flush(auth, jid, directory(auth) / jid)
    else:
        ticket = r2_ticket(auth, uid, jid, body.slot, body.digest, body.content_type, body.bytes, 300)
    with auth.store.connect(write=True) as db:
        row = owned(db, uid, app, jid)
        if row["state"] != "upload":
            raise AuthError(409, "already_submitted", "该任务已提交")
        cached = existing_ticket(db, jid, body, auth.now())
        if cached:
            return cached
        client_ticket = {k: ticket[k] for k in ("upload_url", "headers")}
        db.execute("INSERT INTO relay_reference_slots VALUES(?,?,?,?,?,?,?)",
                   (jid, body.slot, body.digest, ticket["url"], json.dumps([body.bytes, body.content_type, body.md5]),
                    json.dumps(client_ticket), auth.now()))
    return client_ticket


def prepare(auth, uid, jid, mode, receipts, task, store):
    result = {}
    for slot, ref in enumerate(task.get("refs", [])):
        if mode.endswith("_r2") and not store.get("available"):
            raise AuthError(403, "storage_denied", "账号未获素材 R2 上传授权")
        if mode.startswith("client_") and slot in receipts:
            item = receipts[slot]
            if item["marker"] != ref:
                raise ValueError("mismatched reference")
            if mode == "client_r2" and not item["url"].startswith(store["public_base_url"].rstrip("/") + "/" + store["prefix"].strip("/") + "/"):
                raise ValueError("storage changed")
            result[str(slot)] = {"url": item["url"]}
        elif mode == "server_r2" and ref.startswith("data:"):
            header, encoded = ref.split(",", 1)
            raw = base64.b64decode(encoded, validate=True)
            result[str(slot)] = r2_ticket(auth, uid, jid, slot, hashlib.sha256(raw).hexdigest(),
                                           header[5:].split(";")[0], len(raw), 3600)
    return result
