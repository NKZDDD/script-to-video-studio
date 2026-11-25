"""Per-application routes for published providers. Direct is the implicit default."""

import base64
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from fastapi import Request
from pydantic import Field

from .adapter_format import select
from .admin import Body, current, record
from .provisioning import KEY_FIELDS
from .service import AuthError

SCHEMA = """
CREATE TABLE IF NOT EXISTS provider_routes(
    application TEXT NOT NULL, provider TEXT NOT NULL, PRIMARY KEY(application,provider));
CREATE TABLE IF NOT EXISTS relay_jobs(
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, application TEXT NOT NULL, provider TEXT NOT NULL,
    key_id TEXT NOT NULL, revision TEXT NOT NULL, field TEXT NOT NULL, model TEXT NOT NULL,
    kind TEXT NOT NULL, state TEXT NOT NULL, checksum TEXT NOT NULL, updated INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS relay_jobs_owner_state ON relay_jobs(owner,state);
CREATE INDEX IF NOT EXISTS relay_jobs_updated ON relay_jobs(updated);
CREATE TABLE IF NOT EXISTS reference_routes(
    application TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL, mode TEXT NOT NULL,
    PRIMARY KEY(application,provider,model));
CREATE TABLE IF NOT EXISTS relay_reference_policy(
    job TEXT PRIMARY KEY REFERENCES relay_jobs(id) ON DELETE CASCADE, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS relay_reference_slots(
    job TEXT NOT NULL REFERENCES relay_jobs(id) ON DELETE CASCADE,
    slot INTEGER NOT NULL, digest TEXT NOT NULL, url TEXT NOT NULL, metadata TEXT NOT NULL,
    ticket TEXT NOT NULL, issued INTEGER NOT NULL, PRIMARY KEY(job,slot));
CREATE TABLE IF NOT EXISTS relay_diagnostic_offsets(
    job TEXT PRIMARY KEY REFERENCES relay_jobs(id) ON DELETE CASCADE, offset INTEGER NOT NULL);
"""


class RouteEdit(Body):
    application: Literal["batch", "studio"]
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    mode: Literal["direct", "relay"]
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


NATIVE_PROVIDER = "cangyuan"
NATIVE_MODEL = "doubao-seedream-5-5-261028"


class ReferenceEdit(RouteEdit):
    model: str = Field(min_length=1, max_length=200, pattern=r"^[\w .:@()/+-]+$")
    mode: Literal["auto", "client_native", "client_r2", "server_r2"]


def policies(db, app):
    result = {}
    for pid, model, mode in db.execute(
        "SELECT provider,model,mode FROM reference_routes WHERE application=?", (app,)
    ):
        result.setdefault(pid, {})[model] = mode
    return result


def update_reference(body: ReferenceEdit, request: Request):
    from .adapters import _active
    actor, _ = current(request, csrf=True)
    auth = request.app.state.auth
    if body.mode.endswith("_r2"):
        from .relay_api import launch
        with auth.store.connect() as db:
            bundle = _active(db)
            if not bundle or not approved(bundle, body.provider):
                raise AuthError(409, "relay_adapter_missing", "请先安装已发布的服务商适配器")
            entry = next(p for p in bundle["providers"] if p["id"] == body.provider)
        try:
            with tempfile.TemporaryDirectory() as folder:
                check = launch(dict(kind="reference_capability", entry=entry, model=body.model, base="", credential=""), Path(folder))
        except (OSError, ValueError, subprocess.SubprocessError):
            check = {}
        if not check.get("url_supported"):
            raise AuthError(422, "reference_mode", "该模型的适配器未声明支持公网图片链接")
    with auth.store.connect(write=True) as db:
        active = db.execute("SELECT sha256 FROM adapter_policy WHERE id=1").fetchone()
        bundle = _active(db)
        if not active or active[0] != body.sha256 or not any(
            p["id"] == body.provider for p in bundle["providers"]
        ):
            raise AuthError(409, "route_changed", "当前发布的服务商已变化，请刷新页面")
        native = (body.provider, body.model) == (NATIVE_PROVIDER, NATIVE_MODEL)
        if body.mode != "auto" and (not approved(bundle, body.provider)
            or (body.mode == "client_native") != native):
            raise AuthError(422, "reference_mode", "该适配器和模型不支持所选上传目的地")
        key = (body.application, body.provider, body.model)
        if body.mode == "auto":
            db.execute("DELETE FROM reference_routes WHERE application=? AND provider=? AND model=?", key)
        else:
            db.execute("INSERT OR REPLACE INTO reference_routes VALUES(?,?,?,?)", (*key, body.mode))
    record(request, actor, "reference_route", "/".join((*key, body.mode)))
    return {"ok": True}


def enabled(db, application):
    return {
        r[0]
        for r in db.execute("SELECT provider FROM provider_routes WHERE application=?", (application,))
    }


def runtime():
    packaged = Path(__file__).resolve().parents[1] / "relay_runtime" / "core"
    return packaged if packaged.is_dir() else Path(__file__).resolve().parents[2] / "core"


def approved(bundle, pid):
    selected = select(bundle, {pid})
    if not selected["providers"]:
        return False
    # Only run code that the server operator installed. Web imports are data.
    root = runtime() / "providers"
    for name, source in selected["modules"].items():
        try:
            if (root / (name + ".py")).read_text("utf-8-sig") != source.replace("\r\n", "\n"):
                return False
        except OSError:
            return False
    return True


def update_route(body: RouteEdit, request: Request):
    from .adapters import _active

    actor, _ = current(request, csrf=True)
    with request.app.state.auth.store.connect(write=True) as db:
        active = db.execute("SELECT sha256 FROM adapter_policy WHERE id=1").fetchone()
        if not active or active[0] != body.sha256:
            raise AuthError(409, "adapters_changed", "当前发布版本已变化，请刷新后设置")
        if body.mode == "relay":
            if not approved(_active(db), body.provider):
                raise AuthError(
                    409,
                    "relay_adapter_missing",
                    "服务器尚未安装这版适配器，请安装与当前发布一致的服务商代码",
                )
            db.execute(
                "INSERT OR IGNORE INTO provider_routes VALUES(?,?)", (body.application, body.provider)
            )
        else:
            db.execute(
                "DELETE FROM provider_routes WHERE application=? AND provider=?",
                (body.application, body.provider),
            )
    record(request, actor, "provider_route", f"{body.application}/{body.provider}/{body.mode}")
    return {"ok": True}


def client_configuration(configs, routed, uid, supported, reference_policies=None):
    for pid in routed & configs.keys():
        group = configs[pid]
        rows = []
        for original in group.get("keys", []):
            row = {
                k: original[k]
                for k in ("key_id", "assignment_id", "key_name", "models")
                if k in original
            }
            row["base_url"] = "https://relay.invalid"
            rules = (reference_policies or {}).get(pid, {})
            if original.get("models"):
                rules = {m: rules[m] for m in original["models"] if m in rules}
            encoded = base64.urlsafe_b64encode(json.dumps(rules, separators=(",", ":")).encode()).decode() if rules else ""
            if supported:
                for field in KEY_FIELDS:
                    if original.get(field):
                        row[field] = "|".join(
                            ("respect-relay-v1", uid, row["key_id"], row["assignment_id"], field)
                        )
                        if encoded:
                            row[field] += "|" + encoded
            else:
                row.update(
                    key_name=row["key_name"] + "（请升级客户端后使用）",
                    models=["image-upgrade-required", "video-upgrade-required"],
                    api_key="upgrade-required",
                )
            row["assignment_id"] = str(uuid5(NAMESPACE_URL, "respect-relay/" + row["assignment_id"]))
            rows.append(row)
        configs[pid] = dict(rows[0] if rows else {}, keys=rows)
    return configs


def legacy_bundle(bundle, routed):
    if not routed:
        return bundle
    selected = select(bundle, {p["id"] for p in bundle["providers"]} - routed)
    for p in bundle["providers"]:
        if p["id"] not in routed:
            continue
        name = "upgrade_" + hashlib.sha256(p["id"].encode()).hexdigest()[:24]
        selected["providers"].append(dict(p, module=name, **{"class": "UpgradeRequired"}))
        selected["modules"][name] = (
            "from .base import Provider\nfrom core.apiutil import ApiError\n"
            "class UpgradeRequired(Provider):\n"
            f"    id={p['id']!r}\n    name={p['name']!r}\n"
            '    supports=("image","video")\n    default_base_url="https://relay.invalid"\n'
            "    def capabilities(self):\n"
            '        return dict(id=self.id, name=self.name, supports=list(self.supports), image={"models":["image-upgrade-required"]}, video={"models":["video-upgrade-required"]})\n'
            '    def catalog_rows(self): return [{"id":k+"-upgrade-required","type":k} for k in self.supports]\n'
            '    def generate_image(self,*args,**kwargs): raise ApiError("此服务商已启用服务器转发，请升级客户端后使用",kind="task_fatal")\n'
            "    generate_video=generate_image\n"
        )
    return selected
