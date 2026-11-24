"""Per-application routes for published providers. Direct is the implicit default."""

import hashlib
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
CREATE TABLE IF NOT EXISTS relay_diagnostic_offsets(
    job TEXT PRIMARY KEY REFERENCES relay_jobs(id) ON DELETE CASCADE, offset INTEGER NOT NULL);
"""


class RouteEdit(Body):
    application: Literal["batch", "studio"]
    provider: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    mode: Literal["direct", "relay"]
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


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


def client_configuration(configs, routed, uid, supported):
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
            if supported:
                for field in KEY_FIELDS:
                    if original.get(field):
                        row[field] = "|".join(
                            ("respect-relay-v1", uid, row["key_id"], row["assignment_id"], field)
                        )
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
