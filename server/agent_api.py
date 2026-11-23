"""HTTP surface for the Agent workspace. Legacy analysis APIs are not exposed."""
from __future__ import annotations

import base64
import binascii
import json
import os
from pathlib import Path
import threading
import time

from core import agent_handoff as H, agent_projects as A, agent_runtime as R, assemble, audio_refs, bulk_place, diagnose, paths, recycle, submitted, video_inputs
from core.store import LOCK, Project, list_projects, read_json, write_json, write_text
from core.local_timing import stage


def projects(cfg):
    bases = [cfg["projects_dir"]] + list(cfg.get("agent_project_dirs") or [])
    found = {}
    for base in bases:
        for row in list_projects(base):
            meta = Project(row["root"]).meta()
            row.update(workflow=meta.get("workflow", "legacy"), archived=bool(meta.get("archived")),
                       tags=meta.get("tags") or [])
            active = read_json(Project(row["root"]).p("07_检查与记录", "active-plan.json"), {}) or {}
            row["state"] = "已归档" if row["archived"] else ("待 Agent 产出" if row["workflow"] == "agent" and not active else "可查看生产")
            if not row["archived"] and diagnose.load(row["root"]):
                row["state"] = "有失败"
            if active:
                row["updated"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(active["activated_at"]))
            found[os.path.normcase(os.path.abspath(row["root"]))] = row
    return list(found.values())


def project(root, cfg, *, check_disk=True):
    resolved = os.path.abspath(root or "")
    key = os.path.normcase(resolved)
    bases = {os.path.normcase(os.path.abspath(base))
             for base in [cfg["projects_dir"]] + list(cfg.get("agent_project_dirs") or [])}
    # The list includes direct child directories. Checking one registered path
    # must not read every sibling's metadata, failures and active plan over SMB.
    if os.path.dirname(key) not in bases or (check_disk and not os.path.isdir(resolved)):
        raise ValueError("项目未登记，请从项目列表打开")
    return Project(root)


def import_provider(app, body):
    """把页面选中的服务商 .py 放进数据目录的 providers，重新扫描。

    要么新文件加载成功，要么目录回到导入前的样子：加载失败的文件留在目录里，
    每次扫描都会报错；覆盖掉的还是一家本来能用的服务商。
    """
    from core import providers
    if providers.status().get('managed'):
        raise ValueError('服务商适配器由后台发布，请管理员导入适配包后刷新后台配置')
    name = str(body.get("filename") or "").strip()
    if (os.path.basename(name) != name or not name.lower().endswith(".py")
            or name.startswith(("_", "."))):
        raise ValueError("请选择服务商的 .py 文件（文件名不能以下划线或点开头）")
    try:
        raw = base64.b64decode(body.get("content_b64") or "", validate=True)
        raw.decode("utf-8")
    except (binascii.Error, ValueError):
        raise ValueError("文件不是 UTF-8 文本的 Python 源码")
    if not raw.strip() or len(raw) > 2 * 1024 * 1024:
        raise ValueError("文件为空或超过 2MB，不像服务商适配文件")
    folder = paths.plugins_dir()
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, name)
    backup = f"{dest}.{time.strftime('%Y%m%d-%H%M%S')}.bak" if os.path.isfile(dest) else ""
    if backup:
        os.replace(dest, backup)
    tmp = dest + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, dest)
    same = lambda p: os.path.normcase(os.path.abspath(p or "")) == os.path.normcase(dest)
    st = app.api_post("/api/providers/reload", {})
    errors = [e for e in st["errors"] if same(e.get("file"))]
    warnings = [w for w in st["warnings"] if same(w.get("source"))]
    loaded = [p for p in st["providers"] if same(p.get("source"))]
    if errors:
        os.remove(dest)
        if backup:
            os.replace(backup, dest)
        app.api_post("/api/providers/reload", {})
        return {"ok": False, "file": dest, "restored": bool(backup), "errors": errors}
    return {"ok": True, "file": dest, "backup": backup, "providers": loaded, "warnings": warnings}


def import_jsonl(app, pj, raw: bytes) -> dict:
    """旧版生产材料。导入后 Agent 项目也要能在生产页看见这些任务。"""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("jsonl 不是 UTF-8 文本")
    result = app.api_post("/api/material/import", {"project_root": pj.root, "text": text})
    if result.get("ok") and pj.meta().get("workflow") == "agent":
        revision = H.next_revision(pj)
        write_json(pj.p("07_检查与记录", "active-plan.json"), {
            "revision": revision, "tasks_path": "03_提示词/tasks.json", "fingerprints": {},
            "activated_at": time.time(), "source": "jsonl"})
        result["revision"] = revision
    return result


def bootstrap(app, cfg):
    old = app.api_get("/api/bootstrap", {})
    from core import providers
    adapter_status = providers.status()
    from core import cloud_config
    adapter_status['managed'] = cloud_config.client_managed()
    caps = old["capabilities"]
    for cap in caps:
        cap.pop("llm", None)
        cap["supports"] = [x for x in cap.get("supports", []) if x in ("image", "video")]
        if "key_fields" in cap:
            cap["key_fields"] = [x for x in cap["key_fields"] if "llm" not in str(x)]
    return {"projects": projects(cfg), "projects_dir": cfg["projects_dir"], "capabilities": caps,
            "adapter_status": {k: adapter_status[k] for k in ("managed", "adapter_version")},
            "providers_public": old["providers_public"], "provider_accounts": old["provider_accounts"],
            "provider_keys_configured": {k: {s: v for s, v in slots.items() if "llm" not in s}
                                         for k, slots in old["provider_keys_configured"].items()},
            "features": cfg.get("agent_features", {}), "feature_labels": A.FEATURES,
            "limits": cfg["limits"], "defaults": A.DEFAULTS, "kinds": A.KINDS, "retry": R.retries(cfg),
            "semantics": A.SEMANTICS, "upload": old["config"].get("upload", {}),
            "llm": dict({k: (old["config"].get("llm") or {}).get(k, "") for k in ("base_url", "model", "managed", "source", "key_name", "message")},
                        api_key_set=bool((old["config"].get("llm") or {}).get("api_key_set")),
                        ready=llm_ready(app, cfg), rounds=R.soften_rounds(cfg)),
            "paths": old["paths"]}


def llm_ready(app, cfg) -> bool:
    """改写提示词用的 LLM 配没配好（只看凭据齐不齐，不联网）。"""
    try:
        app.build_llm(cfg)
        return True
    except Exception:                                   # noqa: BLE001
        return False


def llm_factory(app, cfg):
    return lambda: app.build_llm(cfg)


def get(app, path, q):
    if path == "/api/agent/updates":
        from core.updates import MANAGER, active_jobs
        return dict(MANAGER.status(), active_jobs=active_jobs(app.JOBS))
    with stage('configuration'):
        cfg = app.load_config()
    if path == "/api/agent/bootstrap":
        return bootstrap(app, cfg)
    if path == "/api/agent/projects":
        return {"projects": projects(cfg)}
    if path == "/api/agent/runtime":
        return R.runtime(app.JOBS)
    incremental = path == '/api/agent/project' and q.get('incremental') == ['1']
    root = (q.get('root') or [''])[0]
    pj = project(root, cfg, check_disk=False) if incremental else project(root, cfg)
    if incremental:
        from core import project_snapshot
        return project_snapshot.request(app, pj, cfg, force=q.get('force') == ['1'], refresh=q.get('refresh') == ['1'])
    if path == "/api/agent/project":
        data = A.view(pj)
        data["production"] = R.settings(pj, app.caps_of(cfg), cfg)
        for t in data["tasks"]:
            path = A.inside(pj.root, t["output"])
            t["done"] = R.valid_output(str(path))
            t["exists"] = t["done"] or path.is_file()
        data["failures"] = diagnose.load(pj.root)
        data["running"] = {k: {"state": (job.items.get(k) or {}).get("state", ""),
                               "msg": (job.items.get(k) or {}).get("msg", ""), "job": job.id}
                           for k, job in R.busy(app.JOBS, pj.root).items()}
        data["jobs"] = app.JOBS.list(project_root=pj.root)
        known = {j["id"] for j in data["jobs"]}
        for folder in sorted(Path(pj.p("07_检查与记录", "jobs")).glob("job*"), reverse=True)[:30]:
            if folder.name in known:
                continue
            saved = read_json(str(folder / "result.json"))
            if saved:
                data["jobs"].append(saved)
            else:
                snap = read_json(str(folder / "snapshot.json"), {})
                if snap:
                    data["jobs"].append({"id":folder.name,"kind":"production","status":"interrupted",
                                         "finished":0,"total":len(snap.get("tasks",[])),"elapsed":0,
                                         "items":{},"logs":["上次进程结束前未保存完成回执，请核查已有产物与服务商状态后补产。"]})
        return data
    if path == "/api/agent/job":
        job = app.JOBS.get((q.get("id") or [""])[0])
        if not job:
            folder = A.inside(pj.root, "07_检查与记录/jobs/" + (q.get("id") or [""])[0])
            saved = read_json(str(folder / "result.json"))
            if saved:
                return saved
            if (folder / "snapshot.json").exists():
                return {"status":"interrupted","items":{"上次运行":{"state":"interrupted","msg":"进程已退出，核查已有产物和服务商状态后再补产。"}},"logs":[]}
            raise ValueError("任务不存在")
        if job.project_root != pj.root:
            raise ValueError("任务不存在")
        return job.snapshot()
    if path == "/api/agent/prompt":
        from core.store import read_text
        return {"text": read_text(str(A.inside(pj.root, (q.get("rel") or [""])[0])))}
    if path == "/api/agent/prompt-edit":
        from core import prompt_edits
        return prompt_edits.read(pj, (q.get("key") or [""])[0])
    if path == "/api/agent/assemble-plan":
        if not cfg.get("agent_features", {}).get("post"):
            raise ValueError("请先开启成片合成功能包")
        if "episodes" in q:
            return assemble.plan(pj, [e for e in q["episodes"][0].split(",") if e])
        return assemble.plan(pj, (q.get("episode") or [""])[0])
    if path == "/api/agent/delete-plan":
        flag = lambda name: (q.get(name) or ["0"])[0] in ("1", "true")
        return recycle.plan(pj, (q.get("key") or [""])[0], up=flag("up"), down=flag("down"),
                            siblings=flag("siblings"))
    if path == "/api/agent/files":
        if (q.get("sub") or [""])[0]:
            A.inside(pj.root, q["sub"][0])
        return app.api_get("/api/files", q)
    raise ValueError("未知的 Agent 接口")


def post(app, path, body):
    from core import project_snapshot
    if path == "/api/agent/production-settings":
        cfg = app.load_config()
        pj = project(body.get("root"), cfg)
        caps = app.caps_of(cfg)
        changes = R.validate_settings(body.get("settings") or {}, caps)
        with LOCK:
            saved = R.settings(pj, caps, cfg)
            saved.update(changes)
            write_json(pj.p("07_检查与记录", "production-settings.json"), saved)
            project_snapshot.invalidate(pj.root, production=changes)
        return {"ok": True, "settings": changes}
    try:
        result = _post(app, path, body)
        project_snapshot.confirm_change(body.get('root'), path, result)
        return result
    finally:
        # Also invalidate on a partially completed mutation (e.g. an interrupted
        # file replacement). A rejected operation merely causes another read.
        project_snapshot.invalidate(body.get('root'))


def _post(app, path, body):
    if path.startswith("/api/agent/updates/"):
        from core.updates import MANAGER
        if path.endswith("/check"):
            return MANAGER.check()
        if path.endswith("/download"):
            return MANAGER.download()
        if path.endswith("/install"):
            return MANAGER.install(app.JOBS)
        raise ValueError("未知更新操作")
    cfg = app.load_config()
    if path == "/api/agent/selections":
        pj = project(body.get("root"), cfg)
        return {"ok": True, "selections": A.select(pj, body.get("changes") or {})}
    if path == "/api/agent/quality-review":
        pj = project(body.get("root"), cfg)
        with LOCK:
            if isinstance(body.get("key"), str) and body["key"] in R.busy(app.JOBS, pj.root):
                raise ValueError("这一项正在生成，等它结束再标记")
            return A.set_quality_review(pj, body.get("key"), body.get("rejected"))
    caps = app.caps_of(cfg)
    if path == '/api/agent/paths/browse':
        from core.workspace_paths import browse
        return browse(body.get('path'))
    if path == '/api/agent/paths/data':
        from core.workspace_paths import change_data
        return change_data(app, body.get('data_dir'))
    if path == '/api/agent/paths/project':
        from core.workspace_paths import relocate_project
        return relocate_project(app, project(body.get('root'), cfg), body.get('destination'))
    if path == "/api/agent/paths/projects":
        return app.api_post("/api/paths/projects", body)
    if path == "/api/agent/create":
        base = str(body.get("base") or cfg["projects_dir"])
        if not os.path.isabs(base):
            raise ValueError("生产父目录必须是绝对路径")
        pj = A.create_project(base, body, caps)
        if os.path.normcase(os.path.abspath(base)) != os.path.normcase(os.path.abspath(cfg["projects_dir"])):
            cfg["agent_project_dirs"] = sorted(set(cfg.get("agent_project_dirs", []) + [os.path.abspath(base)]))
            app.save_config(cfg)
        return {"ok": True, "root": pj.root}
    if path == "/api/agent/settings":
        allowed = {"providers", "limits", "upload", "agent_features", "defaults", "llm"}
        if set(body) - allowed:
            raise ValueError("设置只接受生产服务商、并发、重试、改写提示词的 LLM、上传和功能包")
        if "defaults" in body:
            d = body["defaults"]
            if not isinstance(d, dict) or not d or set(d) - {"max_retry", "soften_rounds"}:
                raise ValueError("默认值只能设失败自动重试次数和改写轮数")
            for name, label in (("max_retry", "失败自动重试次数"), ("soften_rounds", "改写轮数")):
                if name in d and (isinstance(d[name], bool) or int(d[name]) < 0):
                    raise ValueError(f"{label}不能小于 0")
            body["defaults"] = {k: int(v) for k, v in d.items()}
        if "llm" in body:
            lm = body["llm"]
            if not isinstance(lm, dict) or set(lm) - {"base_url", "api_key", "model"} \
                    or any(not isinstance(v, str) for v in lm.values()):
                raise ValueError("LLM 设置只接受 Base URL、API Key 和模型")
            body["llm"] = {k: v.strip() for k, v in lm.items()}
        for pid, value in body.get("providers", {}).items():
            if pid not in app.PROVIDER_REGISTRY or any("llm" in k for k in value):
                raise ValueError("无效的生产服务商设置")
        if "limits" in body:
            lim = body["limits"]
            for n in [lim.get("global", 8)] + list(lim.get("per_provider", {}).values()):
                if isinstance(n, bool) or int(n) < 1:
                    raise ValueError("全局和服务商并发至少为 1")
        if "agent_features" in body and (set(body["agent_features"]) - set(A.FEATURES) or any(not isinstance(x, bool) for x in body["agent_features"].values())):
            raise ValueError("只有可选功能包可以隐藏")
        return app.api_post("/api/config", body)
    if path == "/api/agent/config/refresh":
        from core import cloud_config, cloud_storage
        rows = []
        for pid in cloud_config.assigned_ids():
            try:
                result = cloud_config.refresh_models(pid)
            except Exception:
                result = {'ok': False, 'msg': '模型更新失败，请检查该 Key 配置后重试'}
            rows.append({'provider': pid, 'ok': result.get('ok', False),
                         'partial': result.get('partial', False), 'msg': result.get('msg', ''),
                         'count': len(result.get('models', []))})
        return {'ok': True, 'rows': rows, 'storage': cloud_storage.status()}
    if path == "/api/agent/upload/selftest":
        return app.api_post("/api/upload/selftest", {})
    if path == "/api/agent/models/refresh":
        return app.api_post("/api/models/refresh", body)
    if path == "/api/agent/providers/reload":
        return app.api_post("/api/providers/reload", {})
    if path == "/api/agent/providers/import":
        return import_provider(app, body)
    if path == "/api/agent/parse":
        return app.api_post("/api/script/parse", body)
    pj = project(body.get("root"), cfg)
    if path == "/api/agent/submitted/clear-batch":
        items = body.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError("请先勾选需要放弃的待取回任务")
        with LOCK:
            if any(j.project_root == pj.root and j.finished_at is None for j in list(app.JOBS.jobs.values())):
                raise ValueError("本项目正在生产，请先停止并等待任务退出，再批量放弃")
            rows = {t["key"]: t for t in A.task_rows(pj.tasks(), legacy=True)}
            chosen = {}
            # 整批先核对任务 ID，避免页面过期后误删新提交的记录。
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("key"), str) \
                        or not isinstance(item.get("task_id"), str) or not item["task_id"]:
                    raise ValueError("待取回任务记录无效，请刷新后重新选择")
                key = item["key"]
                if key not in rows:
                    raise ValueError(f"任务不存在：{key}，请刷新后重新选择")
                if key in chosen and chosen[key] != item["task_id"]:
                    raise ValueError("同一任务包含不同的服务商 ID，请刷新后重新选择")
                chosen[key] = item["task_id"]
            pending, skipped = [], []
            for key, task_id in chosen.items():
                row = rows[key]
                rec = submitted.load(pj.root, row["output"])
                if not rec:
                    skipped.append(key)
                elif rec["task_id"] != task_id:
                    raise ValueError(f"{key} 的任务 ID 已变化，本次未放弃任何任务，请刷新后重选")
                elif R.valid_output(str(A.inside(pj.root, row["output"]))):
                    skipped.append(key)
                else:
                    pending.append(row)
            cleared = [row["key"] for row in pending if submitted.clear(pj.root, row["output"])]
            return {"ok": True, "cleared": cleared, "skipped": skipped, "count": len(cleared)}
    if path == "/api/agent/submitted/clear":
        if app.JOBS.list(project_root=pj.root, active_only=True):
            raise ValueError("本项目正在生产，请先停止再放弃已提交的任务")
        row = next((t for t in A.task_rows(pj.tasks(), legacy=True) if t["key"] == body.get("key")), None)
        if not row:
            raise ValueError("任务不存在，请刷新")
        return {"ok": submitted.clear(pj.root, row["output"])}
    if path == "/api/agent/handoff/export":
        return H.export_package(pj, app._material_limits(cfg, {}))
    if path == "/api/agent/handoff/import":
        try:
            raw = base64.b64decode(body.get("content_b64") or "", validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("上传的文件内容损坏，请重新选择")
        name = str(body.get("filename") or "")
        if name.lower().endswith(".jsonl") or (not name.lower().endswith(".zip") and raw.lstrip()[:1] in (b"{", b"#")):
            return import_jsonl(app, pj, raw)
        return H.import_package(pj, raw)
    if path == "/api/agent/source":
        if pj.meta().get("workflow") != "agent":
            raise ValueError("仅 Agent 项目支持在此更新原文")
        write_text(pj.p("01_剧本与分段", "原始素材.txt"), str(body.get("source", "")))
        return {"ok": True}
    if path == "/api/agent/archive":
        if app.JOBS.list(project_root=pj.root, active_only=True):
            raise ValueError("运行中的项目不能归档")
        meta = pj.meta()
        meta["archived"] = bool(body.get("archived"))
        pj.save_meta(meta)
        return {"ok": True}
    if path == "/api/agent/dependencies":
        # Dependency selection needs the material graph, not a full rendered
        # project view or media checks for every unselected task.
        A.scan(pj)
        rows = A.task_rows(pj.tasks(), legacy=True)
        chosen = read_json(pj.p('07_检查与记录', 'selections.json'), {}) or {}
        bykey = {t['key']: t for t in rows}
        byoutput = {t['output']: t['key'] for t in rows}
        changes, checked = {}, set()
        def add(k):
            if k in checked:
                return
            checked.add(k)
            if R.valid_output(str(A.inside(pj.root, bykey[k]["output"]))):
                return
            changes[k] = True
            for ref in A.references(bykey[k]):
                dep = byoutput.get(ref.get('file_ref'))
                if dep:
                    add(dep)
        for t in rows:
            if chosen.get(t['key'], True):
                add(t["key"])
        return {'ok': True, 'selections': A.select(pj, changes)}
    if path in ("/api/agent/preview", "/api/agent/start"):
        if pj.meta().get("archived"):
            raise ValueError("请先恢复归档项目")
        if path.endswith("preview"):
            return dict(R.public_preview(R.preview(pj, cfg, caps, app.resolve_provider_cfg, body.get("only"),
                                                   running=R.busy(app.JOBS, pj.root))),
                        llm_ready=llm_ready(app, cfg))
        return R.start(pj, cfg, caps, app.resolve_provider_cfg, app.JOBS, body.get("only"), body.get("revision"),
                       llm_factory=llm_factory(app, cfg))
    if path == "/api/agent/cancel":
        job = app.JOBS.get(body.get("id"))
        if not job or job.project_root != pj.root:
            raise ValueError("任务不存在")
        job.cancel()
        return {"ok": True}
    if path == "/api/agent/revision":
        return dict(A.revision_request(pj, body.get("keys") or [], str(body.get("note", ""))), ok=True)
    if path == "/api/agent/prompt-edit":
        from core import prompt_edits
        return prompt_edits.save(pj, body.get("key"), body.get("text"), body.get("version"))
    if path == "/api/agent/place-plan":
        names = body.get("names")
        if not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names):
            raise ValueError("先选要放进去的图片")
        return bulk_place.plan(pj, names)
    if path == "/api/agent/manual":
        from io import BytesIO
        from PIL import Image
        from core.apiutil import _atomic_output, _check_saved
        row = next((t for t in A.task_rows(pj.tasks(), legacy=True) if t["key"] == body.get("key") and t["kind"] != "video"), None)
        if not row:
            raise ValueError("出图任务不存在，请刷新")
        if row["key"] in R.busy(app.JOBS, pj.root):
            raise ValueError("这一条正在生成，等它结束或停止那一批再放图")
        dest = A.inside(pj.root, row["output"])
        if dest.exists():
            raise ValueError("此位置已有文件，请让 Agent 发布使用新输出路径的修订，避免改变已被引用的成品")
        raw = base64.b64decode(body.get("content_b64", ""), validate=True)
        if not raw or len(raw) > 40 * 1024 * 1024:
            raise ValueError("图片不能为空或超过 40MB")
        with Image.open(BytesIO(raw)) as image:
            image.verify()
        fmt = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}.get(dest.suffix.lower())
        if not fmt:
            raise ValueError("不支持的目标图片格式")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with _atomic_output(str(dest)) as temporary:
            with Image.open(BytesIO(raw)) as image:
                image.load()
                image.convert("RGB" if fmt == "JPEG" else "RGBA").save(temporary, format=fmt)
            _check_saved(temporary, "用户手动放图", extension=dest.suffix.lower())
        pj.log_event({"stage": "manual_image", "id": row["key"], "result": "ok", "file": row["output"]})
        return {"ok": True, "file": row["output"]}
    if path == "/api/agent/import":
        if not cfg.get("agent_features", {}).get("legacy_import") or pj.meta().get("workflow") == "agent":
            raise ValueError("材料导入只对开启该功能包的旧项目提供；Agent 项目自动接收发布")
        return app.api_post("/api/material/import", body)
    if path == "/api/agent/assemble/specs":
        if not cfg.get("agent_features", {}).get("post"):
            raise ValueError("请先开启成片合成功能包")
        items = body.get("items")
        if items is not None and (not isinstance(items, list) or any(not isinstance(x, str) for x in items)):
            raise ValueError("拼接清单格式不对，请刷新后重试")
        episodes = body.get("episodes")
        if episodes is None:
            episodes = [str(body.get("episode") or "")]
        if not isinstance(episodes, list) or any(not isinstance(x, str) for x in episodes):
            raise ValueError("选集格式不对，请刷新后重试")
        return assemble.specs(pj, episodes, items)
    if path == "/api/agent/assemble":
        if not cfg.get("agent_features", {}).get("post"):
            raise ValueError("请先开启成片合成功能包")
        items = body.get("items")
        if items is not None and (not isinstance(items, list) or any(not isinstance(x, str) for x in items)):
            raise ValueError("拼接清单格式不对，请刷新后重试")
        episodes = body.get("episodes")
        if episodes is None:
            episodes = [str(body.get("episode") or "")]
        if not isinstance(episodes, list) or any(not isinstance(x, str) for x in episodes):
            raise ValueError("选集格式不对，请刷新后重试")
        return assemble.start(pj, episodes, items, app.JOBS,
                              fit_mismatch=bool(body.get("fit_mismatch")))
    if path == "/api/agent/assemble/upload":
        try:
            raw = base64.b64decode(body.get("content_b64") or "", validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("上传的文件内容损坏，请重新选择")
        return assemble.save_insert(pj, str(body.get("filename") or ""), raw)
    if path == "/api/agent/reroll":
        keys = body.get("keys") if "keys" in body else [str(body.get("key") or "")]
        if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k for k in keys):
            raise ValueError("请勾选需要重新抽卡的已完成任务")
        keys = list(dict.fromkeys(keys))
        with R.preflight.starting(pj.root):
            with LOCK:
                if set(keys) & R.busy(app.JOBS, pj.root).keys():
                    raise ValueError("所选任务正在生成，等它结束再重新抽卡")
                if pj.meta().get("archived"):
                    raise ValueError("请先恢复归档项目")
                previous = A.selections(pj, A.task_rows(pj.tasks(), legacy=True))
                moved = assemble.reroll_many(pj, keys)
            try:
                started = R.start(pj, cfg, caps, app.resolve_provider_cfg, app.JOBS, keys,
                                  llm_factory=llm_factory(app, cfg))
                if not started.get("ok") or not started.get("job_id"):
                    reasons = "；".join(b["reason"] for b in started.get("blocked") or []) or started.get("message", "")
                    raise ValueError("没有开始重新生成，原产物已放回原处：" + reasons)
            except Exception:
                with LOCK:
                    for row in reversed(moved):
                        assemble.undo_reroll(pj, row["key"], row["backup"])
                    A.select(pj, {key: previous[key] for key in keys})
                raise
            return {"ok": True, "job_id": started["job_id"], "items": moved,
                    **({"backup": moved[0]["backup"]} if "keys" not in body else {})}
    if path == '/api/agent/audio/upload':
        try:
            raw = base64.b64decode(body.get('content_b64') or '', validate=True)
        except (ValueError, binascii.Error):
            raise ValueError('音频文件编码无效，请重新选择文件')
        return audio_refs.save(pj, body.get('key'), body.get('filename'), raw)
    if path == '/api/agent/audio/remove':
        return audio_refs.remove(pj, body.get('key'), body.get('file_ref'))
    if path in ('/api/agent/video-reference/add', '/api/agent/video-reference/remove'):
        return video_inputs.update(pj, body.get('key'), body.get('url'), remove=path.endswith('/remove'))
    if path == "/api/agent/delete-plan":
        return recycle.plan_many(pj, body.get("keys"), up=body.get("up") is True,
                                 down=body.get("down") is True, siblings=body.get("siblings") is True)
    if path == "/api/agent/delete":
        keys = body.get("keys")
        if not isinstance(keys, list) or not keys or any(not isinstance(k, str) for k in keys):
            raise ValueError("先选要删除的产物")
        with LOCK:
            return recycle.delete(pj, list(dict.fromkeys(keys)), R.busy(app.JOBS, pj.root))
    raise ValueError("未知的 Agent 接口")


def watch(app, stop):
    """Scan on startup and periodically, even while no browser page is open."""
    from core.incremental_files import Reader
    from core.project_snapshot import Entry
    discovery, entries, rows, discover_at = Reader(), {}, [], 0
    while not stop.is_set():
        try:
            if time.monotonic() >= discover_at:
                # Project discovery is separate from the five-second active
                # publication check; shared-drive reads never hold STORE_LOCK.
                with discovery.cycle():
                    rows = projects(app.load_config())
                entries = {r['root']: entries.get(r['root']) or Entry() for r in rows
                           if r['workflow'] == 'agent' and not r['archived']}
                discover_at = time.monotonic() + 30
            for row in rows:
                if row["workflow"] == "agent" and not row["archived"]:
                    entry = entries[row['root']]
                    with entry.reader.cycle():
                        entry.publication_view(Project(row['root']), False)
        except Exception as exc:
            print(f"[Agent 发布扫描] {exc}")
        stop.wait(5)
