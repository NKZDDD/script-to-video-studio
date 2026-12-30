"""Authenticated provider relay. Job IDs are usage event IDs; polling never submits."""

import base64
import binascii
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pydantic import Field

from . import quota, relay_diagnostics
from .billing import relay_result
from .billing_media import mp4_duration_ms
from .adapters import _active
from .admin import Body
from .provider_routes import approved, enabled, policies, runtime, update_route, update_reference
from .relay_references import Reference
from .storage import MAX_VIDEO_BYTES
from .releases import require_client
from .service import AuthError, request_application

router = APIRouter()
router.post("/admin/api/adapters/route")(update_route)
router.post("/admin/api/adapters/reference-route")(update_reference)
CHUNK = 512 * 1024
MAX_BYTES = 160 * 1024 * 1024
SLOTS = threading.BoundedSemaphore(4)
CATALOG_SLOTS = threading.BoundedSemaphore(3)
WORKER = Path(__file__).with_name("relay_worker.py")
MAX_AGE = 7 * 86400
Identifier = Annotated[
    str,
    Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$"),
]


class Identity(Body):
    device_id: str = Field(min_length=16, max_length=128)


class Key(Identity):
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    key_id: Identifier
    revision: Identifier
    field: Literal["api_key", "image_1k_api_key", "image_4k_api_key", "video_api_key"]


class VideoPartInfo(Body):
    mime: Literal["video/mp4", "video/quicktime", "video/webm"]
    size: int = Field(ge=1, le=MAX_VIDEO_BYTES)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class Start(Key):
    videos: list[VideoPartInfo] = Field(default_factory=list, max_length=32)
    reference_mode: Literal["auto", "client_native", "client_r2", "server_r2"] = "auto"
    job: Identifier
    kind: Literal["image", "video"]
    model: str = Field(min_length=1, max_length=200)
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")


class Job(Identity):
    job: Identifier


class Part(Job):
    offset: int = Field(ge=0, le=MAX_VIDEO_BYTES)
    video_slot: int | None = Field(default=None, ge=0, lt=32)
    data: str = Field(min_length=1, max_length=4 * ((CHUNK + 2) // 3))


class Read(Job):
    offset: int = Field(ge=0)


def identity(body, request):
    require_client(request)
    auth = request.app.state.auth
    app = request_application(request)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not 40 <= len(token) <= 128:
        raise AuthError(401, "invalid_session", "请重新登录")
    return auth, app, auth.verify(token, body.device_id, app)["user"]["id"]


def grant(db, app, uid, pid, kid, rev, field):
    if pid not in enabled(db, app):
        raise AuthError(409, "route_changed", "此服务商的线路已改变，请刷新后台配置")
    row = db.execute(
        "SELECT k.* FROM key_library k JOIN user_keys a ON a.key_id=k.id "
        "WHERE a.user_id=? AND k.id=? AND k.provider=? AND k.enabled=1 AND k.revision=?",
        (uid, str(kid), pid, str(rev)),
    ).fetchone()
    if not row:
        raise AuthError(403, "assignment_changed", "此服务商的授权已改变，请刷新后台配置")
    cfg = json.loads(row["config"])
    bundle = _active(db)
    if not cfg.get(field) or not bundle or not approved(bundle, pid):
        raise AuthError(409, "relay_unavailable", "服务器转发适配器或账号授权尚未就绪")
    entry = next(p for p in bundle["providers"] if p["id"] == pid)
    return {"entry": entry, "base": cfg.get("base_url", ""), "credential": cfg[field]}, cfg.get(
        "models", []
    )


def directory(auth):
    root = Path(auth.settings.database).parent / "relay-jobs"
    root.mkdir(mode=0o700, exist_ok=True)
    return root


def owned(db, uid, app, job):
    row = db.execute(
        "SELECT * FROM relay_jobs WHERE id=? AND owner=? AND application=?",
        (str(job), uid, app),
    ).fetchone()
    if not row:
        raise AuthError(404, "relay_job_missing", "找不到该账号的原转发任务")
    return row


def launch(spec, folder, on_progress=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG")
    }
    env["PYTHONIOENCODING"] = "utf-8"
    # -I ignores PYTHON* env, so use explicit UTF-8 for stdin as well.
    limit = 45 if spec["kind"] in ("catalog", "reference_ticket", "reference_capability") else 3600
    with subprocess.Popen(
        [sys.executable, "-I", "-X", "utf8", str(WORKER), str(runtime())],
        stdin=subprocess.PIPE,
        cwd=folder,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as worker:
        deadline = time.monotonic() + limit
        try:
            worker.stdin.write(json.dumps(spec).encode())
            worker.stdin.close()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(worker.args, limit)
                try:
                    code = worker.wait(timeout=min(5, remaining) if on_progress else remaining)
                    break
                except subprocess.TimeoutExpired:
                    if on_progress:
                        on_progress()
            if code:
                raise subprocess.CalledProcessError(code, worker.args)
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    reply = folder / "reply.json"
    if reply.stat().st_size > 3 * 1024 * 1024:
        raise ValueError("relay reply too large")
    return json.loads(reply.read_text("utf-8"))


@router.post("/api/v1/auth/relay/reference")
def reference(body: Reference, request: Request):
    from .relay_references import issue
    return issue(body, request)


@router.post("/api/v1/auth/relay/catalog")
def catalog(body: Key, request: Request):
    auth, app, uid = identity(body, request)
    auth.rate([("relay_catalog:" + uid, 240)])
    with auth.store.connect() as db:
        spec, models = grant(db, app, uid, body.provider, body.key_id, body.revision, body.field)
    if not CATALOG_SLOTS.acquire(blocking=False):
        raise AuthError(429, "relay_busy", "模型目录查询繁忙，请稍后刷新")
    try:
        with tempfile.TemporaryDirectory() as folder:
            reply = launch(dict(spec, kind="catalog"), Path(folder))
        if "rows" not in reply:
            raise ValueError()
        return {
            "rows": [r for r in reply["rows"] if not models or r["id"] in models],
            "strict": reply.get("strict", False),
        }
    except (ValueError, OSError, subprocess.SubprocessError):
        raise AuthError(502, "relay_catalog", "服务器读取服务商模型目录失败") from None
    finally:
        CATALOG_SLOTS.release()


def prune(auth, db):
    cutoff = auth.now() - MAX_AGE
    for row in db.execute(
        "SELECT id FROM relay_jobs WHERE (updated<? AND state!='running') "
        "OR (state='upload' AND updated<?) LIMIT 64",
        (cutoff, auth.now() - 3600),
    ).fetchall():
        folder = directory(auth) / row["id"]
        if not relay_diagnostics.collect(db, row["id"], folder, auth.now()):
            continue
        shutil.rmtree(folder, ignore_errors=True)
        db.execute("DELETE FROM relay_jobs WHERE id=?", (row["id"],))
    db.execute(
        "UPDATE relay_jobs SET state='unknown' WHERE state='running' AND updated<?",
        (auth.now() - 3700,),
    )


@router.post("/api/v1/auth/relay/open")
def start(body: Start, request: Request):
    auth, app, uid = identity(body, request)
    jid = str(body.job)
    videos = [v.model_dump() for v in body.videos]
    if videos:
        from .storage import configuration
        if body.kind != "video" or body.reference_mode != "server_r2":
            raise AuthError(422, "reference_mode", "参考视频分块仅用于服务器上传到 R2")
        if not configuration(auth, uid).get("available"):
            raise AuthError(403, "storage_denied", "账号未获素材 R2 上传授权")
    with auth.store.connect(write=True) as db:
        prune(auth, db)
        old = db.execute("SELECT * FROM relay_jobs WHERE id=?", (jid,)).fetchone()
        key = (
            uid,
            app,
            body.provider,
            str(body.key_id),
            str(body.revision),
            body.field,
            body.model,
            body.kind,
        )
        if old:
            if (
                tuple(
                    old[k]
                    for k in (
                        "owner",
                        "application",
                        "provider",
                        "key_id",
                        "revision",
                        "field",
                        "model",
                        "kind",
                    )
                )
                != key
                or old["checksum"] != body.checksum
                or (old["state"] == "upload" and read_video_manifest(directory(auth) / jid) != videos)
            ):
                raise AuthError(409, "relay_conflict", "任务编号与之前的请求不匹配")
            return {"state": old["state"]}
        _, models = grant(db, app, uid, body.provider, body.key_id, body.revision, body.field)
        if (
            models
            and body.model not in models
            or body.field.startswith("image_")
            and body.kind != "image"
            or body.field == "video_api_key"
            and body.kind != "video"
        ):
            raise AuthError(403, "model_forbidden", "此 Key 未授权该模型或任务类型")
        mode = policies(db, app).get(body.provider, {}).get(body.model, "auto")
        if mode != body.reference_mode:
            raise AuthError(409, "route_changed", "参考图线路已更改，请升级客户端并刷新后台配置")
        active = db.execute(
            "SELECT COUNT(*) FROM relay_jobs WHERE owner=? AND state IN ('upload','running')",
            (uid,),
        ).fetchone()[0]
        if active >= 64:
            raise AuthError(429, "relay_busy", "账号的转发任务较多，请稍后再试")
        db.execute(
            "INSERT INTO relay_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (jid, *key, "upload", body.checksum, auth.now()),
        )
        db.execute("INSERT INTO relay_reference_policy VALUES(?,?)", (jid, mode))
        folder = directory(auth) / jid
        folder.mkdir(mode=0o700, exist_ok=True)
        if videos:
            (folder / "ref-video-manifest").write_text(json.dumps(videos), encoding="utf-8")
    return {"state": "upload"}


def read_video_manifest(folder):
    path = folder / "ref-video-manifest"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


@router.post("/api/v1/auth/relay/part")
def part(body: Part, request: Request):
    auth, app, uid = identity(body, request)
    try:
        block = base64.b64decode(body.data, validate=True)
    except (ValueError, binascii.Error):
        raise AuthError(422, "invalid_part", "文件分块无效") from None
    if not block or len(block) > CHUNK:
        raise AuthError(413, "large_task", "转发任务素材过大")
    with auth.store.connect(write=True) as db:
        row = owned(db, uid, app, body.job)
        if row["state"] != "upload":
            raise AuthError(409, "already_submitted", "该任务已提交")
        folder = directory(auth) / str(body.job)
        file, limit = folder / "payload", MAX_BYTES
        if body.video_slot is not None:
            videos = read_video_manifest(folder)
            if body.video_slot >= len(videos):
                raise AuthError(422, "invalid_part", "参考视频编号无效")
            file, limit = folder / f"ref-video-{body.video_slot}", videos[body.video_slot]["size"]
        if body.offset + len(block) > limit:
            raise AuthError(413, "large_task", "转发任务素材超出声明大小")
        with file.open("a+b") as stream:
            size = stream.tell()
            if size == body.offset:
                stream.write(block)
            else:
                stream.seek(body.offset)
                if size < body.offset or stream.read(len(block)) != block:
                    raise AuthError(409, "invalid_offset", "文件分块顺序不匹配")
        db.execute("UPDATE relay_jobs SET updated=? WHERE id=?", (auth.now(), str(body.job)))
    return {"ok": True}


def validate_task(task, row, storage, mode="auto", receipts=None, videos=()):
    keys = {"prompt", "refs", "model", "extra"} | (
        {"size", "n"} if row["kind"] == "image" else {"duration", "ratio", "resolution"}
    )
    if (
        not isinstance(task, dict)
        or set(task) - keys
        or not isinstance(task.get("prompt"), str)
        or task.get("model") != row["model"]
    ):
        raise ValueError()
    if (
        not re.fullmatch(r"[\w .:@()/+-]{1,200}", row["model"])
        or ".." in row["model"]
        or row["model"].startswith("/")
        or "://" in row["model"]
    ):
        raise ValueError()
    if (
        task.get("n", 1) != 1
        or not isinstance(task.get("refs", []), list)
        or not isinstance(task.get("extra", {}), dict)
    ):
        raise ValueError()
    prefix = (
        storage.get("public_base_url", "").rstrip("/") + "/" + storage.get("prefix", "").strip("/") + "/"
    )

    def asset(v):
        if not isinstance(v, str):
            raise TypeError()
        if re.fullmatch(r"data:image/(?:png|jpeg|webp|gif|avif);base64,[a-zA-Z0-9+/=]+", v):
            return
        if (
            not storage.get("available")
            or not v.startswith(prefix)
            or urlsplit(v).query
            or "%" in v
            or "\\" in v
            or ".." in v
        ):
            raise ValueError()

    for slot, ref in enumerate(task.get("refs", [])):
        if mode.startswith("client_") and (receipts or {}).get(slot, {}).get("marker") == ref and isinstance(ref, str):
            continue
        if mode == "client_native" or (mode == "client_r2" and not str(ref).startswith("https://")):
            raise ValueError()
        asset(ref)

    def safe(v):
        if isinstance(v, list):
            for x in v:
                safe(x)
        elif isinstance(v, dict):
            for k, x in v.items():
                if not re.fullmatch(r"[A-Za-z][a-zA-Z0-9_]{0,64}", k):
                    raise ValueError()
                safe(x)
        elif isinstance(v, str):
            if v.startswith(("https://", "data:")):
                asset(v)
            elif len(v) > 4000 or any(x in v for x in ("/", "\\", "://", "..", "\x00")):
                raise ValueError()
        elif v is not None and not isinstance(v, (int, float, bool)):
            raise ValueError()

    for k in keys - {"refs", "prompt", "model"}:
        if k in task:
            safe(task[k])
    markers = ["relay-video:" + v["digest"] for v in videos]
    if markers and task.get("extra", {}).get("video_refs") != markers:
        raise ValueError("video manifest mismatch")
    for k in (
        "audio_refs",
        "video_refs",
        "reference_audios",
        "reference_videos",
        "videos",
        "audios",
        "first_image_url",
        "last_image_url",
        "start_frame",
        "end_frame",
        "mask",
        "feedbackurl",
    ):
        value = task.get("extra", {}).get(k)
        if value:
            if k in ("video_refs", "reference_videos", "videos") and "application" in row.keys() and row["application"] == "batch":
                if mode not in ("client_r2", "server_r2"):
                    raise AuthError(422, "reference_mode", "该服务商的视频需走 R2，请管理员选择素材上传线路并刷新配置")
                if mode == "server_r2" and not (k == "video_refs" and markers):
                    raise AuthError(422, "relay_payload", "服务器上传参考视频需要升级批量客户端")
                if mode == "client_r2" and not all(isinstance(v, str) and v.startswith("https://")
                        for v in (value if isinstance(value, list) else [value])):
                    raise ValueError("expected R2 video URL")
            if k == "video_refs" and markers:
                continue
            for item in value if isinstance(value, list) else [value]:
                asset(item)
    if row["field"] == "image_1k_api_key" and any(
        str(v).upper() in ("2K", "4K", "8K")
        for v in (task.get("extra", {}).get("resolution", ""), task.get("size", ""))
    ):
        raise ValueError()


def run_job(auth, jid, spec, folder):
    state = "unknown"
    try:
        reply = launch(spec, folder, lambda: relay_diagnostics.flush(auth, jid, folder))
        if reply.get("state") in ("ready", "failed"):
            state = reply["state"]
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    finally:
        try:
            ms = mp4_duration_ms(folder/'result.mp4') if state=='ready' and spec['kind']=='video' else None
            with auth.store.connect(write=True) as db:
                db.execute(
                    "UPDATE relay_jobs SET state=?,updated=? WHERE id=?",
                    (state, auth.now(), jid),
                )
                relay_result(db, jid, state, ms)
            relay_diagnostics.flush(auth, jid, folder)
            (folder / "payload").unlink(missing_ok=True)
            for ref in folder.glob("ref-*"):
                ref.unlink(missing_ok=True)
        finally:
            SLOTS.release()


@router.post("/api/v1/auth/relay/submit")
def submit(body: Job, request: Request):
    auth, app, uid = identity(body, request)
    from .storage import configuration

    storage = configuration(auth, uid)
    jid = str(body.job)
    folder = directory(auth) / jid
    # Validate the large file outside the SQLite writer transaction. Chunks
    # are append-only. Verify the length again before sealing it for execution.
    with auth.store.connect() as db:
        row = owned(db, uid, app, jid)
        if row["state"] != "upload":
            return {"state": row["state"]}
    if not SLOTS.acquire(blocking=False):
        raise AuthError(429, "relay_busy", "服务器转发正在排队")
    taken = True
    try:
        payload = folder / "payload"
        try:
            raw = payload.read_bytes()
            size = len(raw)
            if hashlib.sha256(raw).hexdigest() != row["checksum"]:
                raise ValueError()
            from . import relay_references
            with auth.store.connect() as db:
                mode, receipts = relay_references.load(db, jid)
            task = json.loads(raw)
            videos = read_video_manifest(folder)
            validate_task(task, row, storage, mode, receipts, videos)
            prepared = relay_references.prepare(auth, uid, jid, mode, receipts, task, storage)
            video_tickets = []
            for slot, video in enumerate(videos):
                path = folder / f"ref-video-{slot}"
                if path.stat().st_size != video["size"]:
                    raise ValueError("incomplete video")
                with path.open("rb") as stream:
                    header = stream.read(32)
                    if video["mime"] == "video/webm":
                        valid = header.startswith(bytes.fromhex("1a45dfa3"))
                    else:
                        valid = b"ftyp" in header or (video["mime"] == "video/quicktime"
                            and header[4:8] in (b"moov", b"mdat", b"wide", b"free"))
                    if not valid:
                        raise ValueError("invalid video header")
                    stream.seek(0)
                    if hashlib.file_digest(stream, "sha256").hexdigest() != video["digest"]:
                        raise ValueError("video checksum mismatch")
                video_tickets.append(relay_references.r2_ticket(auth, uid, jid, f"video-{slot}",
                    video["digest"], video["mime"], video["size"], 3600))
            del raw
        except (ValueError, TypeError, OSError, RecursionError):
            with auth.store.connect() as db:
                row = owned(db, uid, app, jid)
                if row["state"] != "upload":
                    return {"state": row["state"]}
            raise AuthError(
                422, "relay_payload", "转发任务参数或参考素材不完整，请检查素材来源"
            ) from None
        with auth.store.connect(write=True) as db:
            row = owned(db, uid, app, jid)
            if row["state"] != "upload":
                return {"state": row["state"]}
            spec, _ = grant(
                db,
                app,
                uid,
                row["provider"],
                row["key_id"],
                row["revision"],
                row["field"],
            )
            if (
                row["provider"] == "hvtald"
                and db.execute(
                    "SELECT 1 FROM relay_jobs WHERE key_id=? AND state='running'",
                    (row["key_id"],),
                ).fetchone()
            ):
                raise AuthError(429, "relay_busy", "该服务商账号正在生成，请稍候")
            if payload.stat().st_size != size:
                raise AuthError(409, "invalid_offset", "校验期间任务内容发生变化，请重新检查素材")
            quota.reserve(db, uid, app, jid, auth.now())
            from . import billing
            units = task.get("duration") if row["kind"] == "video" else task.get("n", 1)
            # Old unmetered clients may omit optional duration. Metered clients must quote it.
            metered = request.headers.get("x-respect-billing") == "1" or billing.wallet(db, uid)['enabled']
            item = (row["provider"], row["model"], row["kind"], units) if metered and units is not None else None
            billing.reserve(db, uid, app, jid, auth.now(), item)
            db.execute("DELETE FROM relay_reference_slots WHERE job=?", (jid,))
            db.execute(
                "UPDATE relay_jobs SET state='running',updated=? WHERE id=?",
                (auth.now(), jid),
            )
        threading.Thread(
            target=run_job,
            args=(auth, jid, dict(spec, kind=row["kind"], reference_mode=mode, prepared=prepared, video_tickets=video_tickets), folder),
            daemon=True,
        ).start()
        taken = False
        return {"state": "running"}
    finally:
        if taken:
            SLOTS.release()


@router.post("/api/v1/auth/relay/status")
def status(body: Job, request: Request):
    auth, app, uid = identity(body, request)
    with auth.store.connect() as db:
        row = owned(db, uid, app, body.job)
    state = row["state"]
    relay_diagnostics.flush(auth, str(body.job), directory(auth) / str(body.job))
    if state in ("running", "unknown"):
        result = directory(auth) / str(body.job) / "reply.json"
        if result.is_file():
            # The worker commits this file atomically, even if the API restarted.
            try:
                finished = json.loads(result.read_text("utf-8")).get("state")
            except (OSError, ValueError):
                finished = None
            if finished in ("ready", "failed"):
                ms = mp4_duration_ms(result.parent/'result.mp4') if finished=='ready' and row['kind']=='video' else None
                with auth.store.connect(write=True) as db:
                    db.execute(
                        "UPDATE relay_jobs SET state=?,updated=? WHERE id=? AND state IN ('running','unknown')",
                        (finished, auth.now(), str(body.job)),
                    )
                    relay_result(db, str(body.job), finished, ms)
                state = finished
    if state == "running" and row["updated"] < auth.now() - 3700:
        state = "unknown"
    return {"state": state}


@router.post("/api/v1/auth/relay/read")
def read(body: Read, request: Request):
    auth, app, uid = identity(body, request)
    with auth.store.connect() as db:
        row = owned(db, uid, app, body.job)
    if row["state"] != "ready":
        raise AuthError(409, "relay_not_ready", "原任务尚无可下载的结果")
    file = directory(auth) / str(body.job) / ("result.png" if row["kind"] == "image" else "result.mp4")
    with file.open("rb") as stream:
        total = os.fstat(stream.fileno()).st_size
        stream.seek(body.offset)
        block = stream.read(CHUNK)
    return {"data": base64.b64encode(block).decode(), "total": total}
