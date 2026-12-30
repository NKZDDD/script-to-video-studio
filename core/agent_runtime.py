"""Production-only orchestration. No language-model client or prompt rewriting."""
from __future__ import annotations

import copy
from functools import lru_cache
from pathlib import Path
import re
import threading
import time

from . import agent_projects as A, audio_refs, diagnose, probe, produce, resources, sizes, submitted, video_inputs
from .apiutil import _wrong_kind, _incomplete_image, MIN_BYTES, MEDIA_IMAGE
from .executor import GATE, Job, run_batch
from .store import LOCK, read_json, read_text, write_json, write_text
from .local_timing import timed_lock
from .local_timing import stage, count
from . import production_preflight as preflight
from .video_duration import positive_seconds, protocol_note, validate_override


@lru_cache(maxsize=4096)
def _checked(path: str, size: int, modified: int, identity=None) -> bool:
    try:
        if size < MIN_BYTES or _wrong_kind(path) or _incomplete_image(path):
            return False
        if Path(path).suffix.lower() in MEDIA_IMAGE:
            from PIL import Image
            with Image.open(path) as im:
                im.verify()
            with Image.open(path) as im:
                im.load()
        return True
    except Exception:
        return False


def _seconds(values) -> str:
    """[4, 5, …, 12] → 「4–12 秒」；[5, 10, 30] → 「5、10、30 秒」。"""
    nums = sorted({float(v) for v in values})
    if len(nums) > 2 and all(n.is_integer() for n in nums) and nums == [float(n) for n in range(int(nums[0]), int(nums[-1]) + 1)]:
        return f"{nums[0]:g}–{nums[-1]:g} 秒"
    return "、".join(f"{n:g}" for n in nums) + " 秒"


_FINAL = ("ok", "skipped", "failed", "cancelled", "aborted", "interrupted")


def busy(jobs, root: str) -> dict:
    """本项目在跑的批次里还没结束的任务 → 它所在的批次。

    同一个项目可以同时开几批，只要任务不重叠：同一个任务在两批里各提交一次，
    就是同一段付两次钱。
    """
    out = {}
    if jobs is None:
        return out
    for job in list(jobs.jobs.values()):
        if job.project_root != root or job.status in ("done", "error", "cancelled", "aborted"):
            continue
        for key, item in list(job.items.items()):
            if item.get("state") not in _FINAL:
                out[key] = job
    return out


def retries(cfg: dict) -> int:
    return max(0, int((cfg or {}).get("defaults", {}).get("max_retry", 2)))


def soften_rounds(cfg: dict) -> int:
    """被审核拒绝后用 LLM 改写提示词再重发，最多几轮。0 = 关掉。"""
    from . import soften
    v = (cfg or {}).get("defaults", {}).get("soften_rounds")
    return soften.clamp_rounds(soften.DEFAULT_ROUNDS if v in (None, "") else v)


def valid_output(path: str) -> bool:
    try:
        p = Path(path)
        st = p.stat()
        return _checked(str(p), st.st_size, st.st_mtime_ns, (st.st_ctime_ns, st.st_ino))
    except OSError:
        return False


def settings(pj, caps: list, cfg=None) -> dict:
    cfg = cfg or {}
    saved = read_json(pj.p("07_检查与记录", "production-settings.json"), {}) or {}
    opts = pj.meta().get("options", {})
    result = {}
    for kind in A.LEGACY_KINDS:
        media = "video" if kind == "video" else "image"
        compatible = [c for c in caps if media in c.get("supports", [])]
        chain = cfg.get("chains", {}).get("video" if media == "video" else ("asset" if kind == "asset" else "storyboard"), [])
        first = chain[0] if chain else {}
        first = first if isinstance(first, dict) else {"provider": first}
        pid = opts.get(media + "_provider") or first.get("provider") or (compatible[0]["id"] if compatible else "")
        cap = next((c for c in compatible if c["id"] == pid), {})
        model = opts.get(media + "_model") or (first.get("model") if first.get("provider") == pid else "") or cap.get(media, {}).get("default_model", "")
        result[kind] = dict(provider=pid, model=model, concurrency=max(1, int(cfg.get("defaults", {}).get("concurrency", 3))))
        result[kind].update(saved.get(kind) or {})
    return result


def validate_settings(value: dict, caps: list) -> dict:
    out = {}
    byid = {c["id"]: c for c in caps}
    for kind, row in value.items():
        if kind not in A.LEGACY_KINDS or not isinstance(row, dict):
            raise ValueError("生产设置类别无效")
        conc = int(row.get("concurrency", 3))
        if conc < 1:
            raise ValueError("每类并发至少为 1")
        media = "video" if kind == "video" else "image"
        pid = row.get("provider", "")
        if pid not in byid or media not in byid[pid].get("supports", []):
            raise ValueError(f"服务商不支持该类别：{kind}")
        out[kind] = {"provider": pid, "model": str(row.get("model", "")), "concurrency": conc}
        resolution = str(row.get("image_resolution") or "").upper()
        image_cap = byid[pid].get('image') or {}
        image_options = dict(image_cap, **image_cap.get('model_options', {}).get(out[kind]['model'], {}))
        declared = [str(v).upper() for v in image_options.get('resolutions', [])]
        if resolution and resolution not in declared:
            raise ValueError('当前模型没有声明该图片清晰度，请按模型可选参数设置')
        shape = str(row.get("size" if media == "image" else "ratio") or "").strip()
        if shape and not re.fullmatch(r"[0-9A-Za-z:x.]{1,20}", shape):
            raise ValueError("比例 / 尺寸只能是 16:9、1024x1536 这类写法")
        out[kind]["size" if media == "image" else "ratio"] = shape
        if media == "image":
            out[kind]["image_resolution"] = resolution
            series = str(row.get('series') or '')
            if series and series not in image_options.get('series_options', []):
                raise ValueError('当前模型没有声明这个系列')
            out[kind]['series'] = series
        else:
            clarity = str(row.get("resolution") or "").strip()
            if clarity and not re.fullmatch(r"[0-9A-Za-z]{1,12}", clarity):
                raise ValueError("视频清晰度只能是 720p、1080p 这类写法")
            out[kind]["resolution"] = clarity
            seconds = row.get("duration")
            if seconds in (None, ""):
                out[kind]["duration"] = ""
            else:
                out[kind]["duration"] = validate_override(seconds, byid[pid], out[kind]['model'])
        override = row.get("override") or {}
        if not isinstance(override, dict) or set(override) - {"size", "ratio", "duration", "resolution"}:
            raise ValueError("不支持的生产参数覆盖")
        out[kind]["override"] = {k: v for k, v in override.items() if v not in (None, "")}
        if media == 'video' and 'duration' in out[kind]['override']:
            out[kind]['override']['duration'] = validate_override(
                out[kind]['override']['duration'], byid[pid], out[kind]['model'])
        backups = row.get('fallbacks') or []
        if not isinstance(backups, list) or any(not isinstance(b, dict) or b.get('fallbacks') for b in backups):
            raise ValueError('备用服务商须为有序列表，不能嵌套')
        if backups:
            out[kind]['fallbacks'] = [validate_settings({kind: dict(b, concurrency=conc)}, caps)[kind] for b in backups]
    return out


def preview(pj, cfg: dict, caps: list, resolve_cfg, only=None, running=None) -> dict:
    with preflight.Inputs(pj).reading() as inputs:
        result = _preview(pj, cfg, caps, resolve_cfg, only, running, inputs=inputs)
        inputs.verify()
        return result


def _preview(pj, cfg, caps, resolve_cfg, only=None, running=None, *, inputs, _settings=None, _routes=True, _route_keys=None):
    data = inputs.load()
    # Each fallback may change model parameters; never mutate the shared material.
    rows = data["tasks"]
    with stage('configuration'):
        saved = _settings if _settings is not None else settings(pj, caps, cfg)
        inputs.capture_controls()
    wanted = set(only) if only is not None else {t["key"] for t in rows if t["selected"]}
    if wanted - {t["key"] for t in rows}:
        raise ValueError("所选任务已变化，请刷新")
    running = running or {}
    # A backup route only changes one resource type. Keep the entire
    # selection for dependencies, but do not re-run unrelated model checks.
    selected = [t for t in rows if t["key"] in wanted and
                (_route_keys is None or t["key"] in _route_keys)]
    bykey = {t['key']: t for t in rows}
    done = {t["key"] for t in selected if inputs.output(t["output"])[0]}
    if _routes:
        count('tasks', len(selected))
    elsewhere = [t["key"] for t in selected if t["key"] not in done and t["key"] in running]
    todo = [copy.deepcopy(t) for t in selected if t["key"] not in done and t["key"] not in running]
    coming = wanted | set(running)
    coming_outputs = {t["output"] for t in rows if t["key"] in coming}
    blocked, pcs = [], {}
    capmap = {c["id"]: c for c in caps}
    for t in todo:
        try:
            kind = t["kind"]
            pending = inputs.submission(t["output"])
            if pending:
                t['submitted'] = {k: pending.get(k, '') for k in ('task_id', 'provider', 'submitted_at')}
                row = saved[kind]
                # Existing IDs always use their recorded provider; changing the next provider is allowed.
                if kind not in pcs:
                    pc = resolve_cfg(cfg, {"provider": pending["provider"], "model": pending.get("model", ""), "_resume_only": True},
                                     "video" if kind == "video" else "asset")
                    pc["soften_rounds"], pc["agent_mode"] = 0, True
                    pcs[kind] = pc
                t["resume_only"] = True
                # 取回已生成结果不依赖当前提示词、参考图、模型是否仍可新建。
                continue
            for dep in t["dependencies"]:
                if dep not in coming and dep not in done and inputs.output(bykey[dep]['output'])[0]:
                    done.add(dep)
                if dep not in coming and dep not in done:
                    raise ValueError(f"缺少勾选的上游：{dep}（可点“补选依赖”）")
            for r in A.references(t):
                rel = r.get("file_ref") or r.get("url") or ""
                if rel.startswith(("http://", "https://")) and data["publication"].get("legacy"):
                    continue
                if not inputs.output(rel)[0] and rel not in coming_outputs:
                    raise ValueError(f"缺失或无效参考图：{rel}")
            valid, exists = inputs.output(t["output"])
            if exists and not valid:
                raise ValueError("目标文件已存在但校验失败，请先备份移走或手动替换，避免误跳过")
            with stage('materials'):
                if not read_text(str(inputs.path(t["prompt_ref"]))).strip():
                    raise ValueError("提示词为空")
            row = saved[kind]
            media = "video" if kind == "video" else "image"
            cap = capmap.get(row["provider"], {}).get(media, {})
            if not row["model"] or row["model"] not in cap.get("models", []):
                raise ValueError("模型不在当前能力清单，请在设置中刷新模型或选择已声明的模型")
            effective = dict(cap, **cap.get("model_options", {}).get(row["model"], {}))
            if kind == 'video':
                audio_refs.validate(pj, t, effective, cfg.get('upload') or {})
                t['_audio_capability'] = {k: effective[k] for k in ('max_audio_refs', 'supports_audio_refs') if k in effective}
                video_inputs.validate(t, effective)
                t['_video_capability'] = {k: effective[k] for k in ('max_video_refs', 'min_video_refs', 'reference_video_urls_supported') if k in effective}
            p = dict(t.get("params") or {})
            if cfg.get("agent_features", {}).get("advanced"):
                p.update(row.get("override") or {})
            if media == 'image' and effective.get('legacy_resolution_sizes') and str(p.get('size')).upper() in effective.get('resolutions', []):
                p['resolution'] = p.get('resolution') or str(p['size']).upper()
                p['size'] = p.get('ratio') or 'auto'
            if media == "image" and row.get("image_resolution"):
                p["resolution"] = row["image_resolution"]
            if media == 'image' and row.get('series'):
                p['series'] = row['series']
            if media == "video" and row.get("duration"):
                p["duration"] = validate_override(row["duration"], capmap[row['provider']], row['model'])
            if media == 'video' and cfg.get('agent_features', {}).get('advanced') and (row.get('override') or {}).get('duration') not in (None, ''):
                validate_override(row['override']['duration'], capmap[row['provider']], row['model'])
            if media == "video" and row.get("resolution"):
                p["resolution"] = row["resolution"]
            sizefield = "ratio" if media == "video" else "size"
            if row.get(sizefield):
                p[sizefield] = row[sizefield]
            if not p.get(sizefield) or (media == "video" and not p.get("duration")):
                raise ValueError("缺少生产参数：请在本次服务商与并发中选择尺寸/比例"
                                 + ("和时长" if media == "video" else "")
                                 + "；已保存的提示词不受影响")
            if media == 'image' and effective.get('legacy_resolution_sizes') and str(p.get('size')).upper() in effective.get('resolutions', []):
                p['resolution'] = p.get('resolution') or str(p['size']).upper()
                p['size'] = p.get('ratio') or 'auto'  # 保留旧版省略 aspectRatio 的行为。
            if media == 'image' and effective.get('resolution_mode') in ('model', 'pixels'):
                # 当前已选模型/像素决定档位；旧任务的独立 resolution 不再适用。
                if effective.get('fixed_resolution'):
                    p['resolution'] = effective['fixed_resolution']
                else:
                    p.pop('resolution', None)
            if media == "image" and p.get("resolution") and p["resolution"] not in effective.get("resolutions", []) and p['resolution'] != effective.get('fixed_resolution'):
                raise ValueError("当前图片模型不支持所选清晰度，请选择对应档位模型或恢复跟随任务")
            supported = effective.get("ratios" if media == "video" else "sizes")
            if not supported:
                raise ValueError("该模型的画幅能力未知，先补全服务商能力声明")
            custom_pixel = (media == 'image' and effective.get('allow_custom_size') and
                            re.fullmatch(r'[1-9]\d{1,4}x[1-9]\d{1,4}', str(p.get(sizefield) or '')))
            value, note = (p[sizefield], '') if custom_pixel else sizes.resolve(p.get(sizefield), supported)
            if value is None:
                raise ValueError(note)
            if str(value) != str(p.get(sizefield)) and sizes.as_ratio(value) != sizes.as_ratio(p.get(sizefield)):
                chosen = "这一行选的" if row.get(sizefield) else "任务里写的"
                raise ValueError(f"{chosen} {p.get(sizefield)} 与服务商支持的 {supported} 不兼容；"
                                 "在「本次服务商与并发」这一行的比例里选一个支持的，或让 Agent 修订")
            p[sizefield] = value
            refs = len({r.get("file_ref") or r.get("url") for r in A.references(t)})
            maximum = effective.get("max_refs")
            if refs and not effective.get("refs_unlimited") and (maximum is None or refs > maximum):
                raise ValueError(f"参考图 {refs} 张，服务商上限 {maximum if maximum is not None else '未知'}")
            if media == "video":
                if p.get("resolution") and p["resolution"] not in effective.get("resolutions", []):
                    raise ValueError(f"清晰度 {p['resolution']} 不在这个视频模型的能力里"
                                     f"（{'、'.join(effective.get('resolutions', [])) or '没有声明'}），"
                                     "在「本次服务商与并发」视频那一行的清晰度里重新选，或选「跟随任务」")
                # Capability durations are hints, not a clamp or allow-list.
                p['duration'] = positive_seconds(p['duration'])
            t["params"] = p
            if kind not in pcs or pcs[kind].get("model") != row["model"] or pcs[kind].get('provider') != row['provider']:
                pc = resolve_cfg(cfg, {"provider": row["provider"], "model": row["model"]}, "video" if media == "video" else "asset")
                pc["soften_rounds"] = soften_rounds(cfg)
                pc["agent_mode"] = True
                pcs[kind] = pc
        except (ValueError, OSError, KeyError, TypeError) as exc:
            blocked.append({"key": t["key"], "reason": str(exc)})
    routes = {}
    if _routes and not blocked:
        for kind, row in saved.items():
            keys = {t['key'] for t in todo if t['kind'] == kind and not t.get('resume_only')}
            if not keys:
                continue
            for index, backup in enumerate(row.get('fallbacks') or [], 1):
                variants = copy.deepcopy(saved)
                variants[kind] = dict(backup, concurrency=row['concurrency'])
                candidate = _preview(pj, cfg, caps, resolve_cfg, only=list(wanted), running=running, inputs=inputs,
                                    _settings=variants, _routes=False, _route_keys=keys)
                failures = [b for b in candidate['blocked'] if b['key'] in keys]
                blocked.extend(dict(b, reason=f'备用 {index}：{b["reason"]}') for b in failures)
                if not failures:
                    routes.setdefault(kind, []).append({'config': candidate['_providers'][kind],
                        'tasks': {t['key']: t for t in candidate['_tasks'] if t['key'] in keys}})
    return {"revision": data["publication"].get("revision", ""), "selected": len(selected),
            "keys": [t["key"] for t in selected],
            "reuse": len(selected) - len(todo) - len(elsewhere), "todo": len(todo), "blocked": blocked,
            "elsewhere": elsewhere, "max_retry": retries(cfg), "soften_rounds": soften_rounds(cfg),
            "resuming": sum(1 for t in todo if t.get("submitted")),
            "rows": [{"kind": k, **saved[k], "count": sum(t["kind"] == k for t in todo),
                      "duration_note": protocol_note(capmap.get(saved[k]['provider'], {}), saved[k]['model']) if k == 'video' else '',
                      "global_limit": GATE.snapshot()["global_limit"],
                      "provider_limit": GATE.snapshot()["per_provider_limit"].get(saved[k]["provider"])}
                     for k in saved if any(t["kind"] == k for t in todo)],
            "_tasks": todo, "_providers": pcs, "_settings": saved, '_routes': routes}


def public_preview(result):
    return {k: v for k, v in result.items() if not k.startswith("_")}


class ChildJob(Job):
    """Keep per-kind scheduler states while presenting one cancellable production run."""
    def __init__(self, parent, kind, count, conc, pc):
        super().__init__(kind, count, conc, parent.project_root, parent.project_name, pc["provider"], pc["model"])
        self.parent = parent

    def set_item(self, key, **kw):
        super().set_item(key, **kw)
        # Dependants keep waiting until the provider chain has finished deciding this task.
        parent_kw = dict(kw)
        if getattr(self, 'defer_failure', False) and kw.get('state') in ('failed', 'aborted'):
            parent_kw['state'] = 'pending'
        self.parent.set_item(key, **parent_kw)
        if kw.get('state') in _FINAL:
            from .project_snapshot import invalidate
            invalidate(self.project_root, output_only=True)

    def log(self, key, message):
        super().log(key, message)
        self.parent.log(key, message)


def start(pj, cfg, caps, resolve_cfg, jobs, only=None, expected_revision=None, llm_factory=None):
    """`llm_factory` 只用在一件事上：被审核拒绝时改写提示词再重发（见 soften.py）。"""
    with preflight.starting(pj.root), preflight.Inputs(pj).reading() as inputs:
        others = busy(jobs, pj.root)
        result = _preview(pj, cfg, caps, resolve_cfg, only, running=others, inputs=inputs)
        inputs.verify()
        if expected_revision is not None and result["revision"] != expected_revision:
            raise ValueError("计划已更新，请重新预览生产范围")
        if result["blocked"]:
            return dict(public_preview(result), ok=False)
        if not result["todo"]:
            message = (f"选中的 {len(result['elsewhere'])} 项正在另一批里生成，这次没有新的要提交"
                       if result["elsewhere"] else "已选产物均有效，已复用，无需生成")
            return dict(public_preview(result), ok=True, message=message)
        tasks = copy.deepcopy(result["_tasks"])
        # Resolve recovery credentials before background threads start. A later
        # logout/account switch must not redirect an existing batch to another key.
        resume_configs = {}
        for task in tasks:
            if task.get('resume_only'):
                record = submitted.load(pj.root, task['output'])
                if not record:
                    raise ValueError('原任务记录已变化，请重新查看生产计划')
                media = 'video' if task['kind'] == 'video' else 'asset'
                key = (media, record['provider'], record.get('model', ''))
                if key not in resume_configs:
                    resume_configs[key] = resolve_cfg(cfg, {'provider': key[1], 'model': key[2], '_resume_only': True}, media)
        settings_ = result["_settings"]
        job = jobs.create("production", len(tasks), sum(settings_[k]["concurrency"] for k in result["_providers"]),
                          project_root=pj.root, project_name=inputs.data['meta'].get("title", ""))
        job.max_retry = retries(cfg)
        directory = f"07_检查与记录/jobs/{job.id}"
        # Reserve every task before any slow snapshot write; competing starts
        # cannot submit the same work, and users can see/cancel preparation.
        for t in tasks:
            job.set_item(t["key"], state="pending")
        try:
            with stage('materials'):
                # Reuse the exact text validated during this start, not a second
                # disk read that could mix old material with an edited prompt.
                for i, t in enumerate(tasks):
                    if not t.get("resume_only"):
                        text = read_text(str(inputs.path(t["prompt_ref"])))
                        t["prompt_ref"] = f"{directory}/prompts/{i:05}.txt"
                        write_text(str(inputs.path(t["prompt_ref"])), text)
                preflight.write_job_snapshot(pj.p(*directory.split("/"), "snapshot.json"),
                    {"revision": result["revision"], "tasks": tasks, "settings": settings_, "created_at": time.time()})
            inputs.verify()
            with timed_lock(LOCK):
                inputs.verify(controls_only=True)
                if job.cancelled:
                    raise ValueError('准备生产已取消，尚未提交生成任务')
                # Only the final shared selection update holds the store lock.
                A.select(pj, {k: False for k in result["keys"]})
        except Exception as exc:
            for t in tasks:
                job.set_item(t['key'], state='cancelled' if job.cancelled else 'failed', msg=str(exc))
            job.status = 'cancelled' if job.cancelled else 'error'
            job.finished_at = time.time()
            raise
        children, threads = [], []
        bykey = {t["key"]: t for t in tasks}

        def ready(t):
            if t.get("resume_only"):
                return True, ""
            waits = []
            for dep in t["dependencies"]:
                owner = job if dep in bykey else others.get(dep)
                if owner is None:
                    continue
                state = (owner.items.get(dep) or {}).get("state")
                if state in ("failed", "aborted", "cancelled"):
                    return None, f"上游 {dep} 未完成" + ("" if owner is job else "（在另一批里）")
                if state not in ("ok", "skipped"):
                    waits.append(dep + ("" if owner is job else "（另一批在生成）"))
            return (False, "等待上游：" + "、".join(waits)) if waits else (True, "")

        def run_kind(kind, pc):
            items = [t for t in tasks if t["kind"] == kind]
            def execute(config, selected, defer=False):
                child = ChildJob(job, kind, len(selected), settings_[kind]["concurrency"], config)
                child.defer_failure = defer
                children.append(child)
                worker = (produce.make_video_worker(pj, config, llm_factory) if kind == "video" else
                          produce.make_image_worker(pj, config, "asset" if kind == "asset" else "storyboard", llm_factory))
                def checked(t, log, cancel):
                    if t.get('resume_only') and not submitted.load(pj.root, t['output']):
                        raise produce.ApiError('原任务记录已变化，请重新查看生产计划，不会自动创建新任务。',
                                               kind='task_fatal', err_code='submitted_pending')
                    value = worker(t, log, lambda: job.cancelled or cancel())
                    if not valid_output(str(A.inside(pj.root, t["output"]))):
                        raise RuntimeError("服务商返回后产物未通过文件校验")
                    return value
                child.cancelled = job.cancelled
                def route_ready(t):
                    for dep in t.get('dependencies', []):
                        if child.items.get(dep, {}).get('state') in ('failed', 'aborted', 'cancelled'):
                            return None, f'上游 {dep} 在当前服务商未完成'
                    return ready(t)
                run_batch(child, selected, checked, key_of=lambda t: t["key"], ready_of=route_ready,
                          max_retry=retries(cfg))
                return child
            try:
                groups = {}
                for t in items:
                    if not t.get('resume_only'):
                        continue
                    record = submitted.load(pj.root, t['output'])
                    if not record:
                        raise ValueError('原任务记录已变化，请重新查看生产计划')
                    key = (record['provider'], record.get('model', ''))
                    groups.setdefault(key, []).append(t)
                for (provider, model), group in groups.items():
                    original = dict(resume_configs[('video' if kind == 'video' else 'asset', provider, model)])
                    original['agent_mode'], original['soften_rounds'] = True, 0
                    execute(original, group)
                remaining = [t for t in items if not t.get('resume_only')]
                routes = [{'config': pc, 'tasks': {t['key']: t for t in remaining}}] + result['_routes'].get(kind, [])
                for index, route in enumerate(routes):
                    if not remaining or job.cancelled:
                        break
                    selected = []
                    for t in remaining:
                        variant = copy.deepcopy(route['tasks'][t['key']])
                        variant['prompt_ref'] = t['prompt_ref']  # frozen prompt, never live edits
                        selected.append(variant)
                    if index:
                        job.log(kind, f"改用备用 {index}：{route['config']['provider']} / {route['config']['model']}")
                    child = execute(route['config'], selected, defer=True)
                    next_items = []
                    for t in remaining:
                        state = child.items.get(t['key'], {})
                        diag = state.get('diag') or child.abort_diag
                        can_switch = (index + 1 < len(routes) and not job.cancelled
                                      and state.get('state') in ('failed', 'aborted')
                                      and (diag or {}).get('code') in diagnose.FAILOVER_CODES
                                      and not submitted.load(pj.root, t['output']))
                        if can_switch:
                            next_items.append(t)
                    # Same-kind dependants were not submitted; retry them after their upstream switches.
                    for _ in range(len(remaining)):
                        keys = {t['key'] for t in next_items}
                        extra = [t for t in remaining if t['key'] not in keys
                                 and child.items.get(t['key'], {}).get('state') in ('failed', 'aborted')
                                 and any(d in keys for d in t.get('dependencies', []))
                                 and not submitted.load(pj.root, t['output'])]
                        if not extra:
                            break
                        next_items.extend(extra)
                    keys = {t['key'] for t in next_items}
                    for t in remaining:
                        state = child.items.get(t['key'], {})
                        if t['key'] not in keys and state.get('state') not in ('ok', 'skipped'):
                            job.set_item(t['key'], **state)
                    remaining = next_items
                if job.cancelled:
                    for t in items:
                        if job.items[t['key']]['state'] not in _FINAL:
                            job.set_item(t['key'], state='cancelled')
            except Exception as exc:
                for t in items:
                    if job.items[t["key"]]["state"] not in ("ok", "skipped", "failed"):
                        job.set_item(t["key"], state="failed", msg=str(exc))
                job.log(kind, str(exc))

        def go():
            try:
                for kind, pc in result["_providers"].items():
                    thread = threading.Thread(target=run_kind, args=(kind, pc), daemon=True)
                    threads.append(thread)
                    thread.start()
                while any(t.is_alive() for t in threads):
                    if job.cancelled:
                        for child in children:
                            child.cancelled = True
                    time.sleep(.1)
                job.status = "cancelled" if job.cancelled else ("error" if job.counts().get("failed") else "done")
            finally:
                job.finished_at = time.time()
                write_json(pj.p(*directory.split("/"), "result.json"), job.snapshot())
        threading.Thread(target=go, daemon=True).start()
        return dict(public_preview(result), ok=True, job_id=job.id)


def runtime(jobs) -> dict:
    gate = GATE.snapshot()
    resources.sample(gate["global_inflight"])
    # Only actual completed calls form the denominator; persisted failure rows do not.
    samples = []
    for job in list(jobs.jobs.values()):
        samples.extend(it for it in job.snapshot()["items"].values() if it.get("state") in ("ok", "failed"))
    recent = samples[-200:]
    limited = sum((it.get("diag") or {}).get("code") == "RATE_LIMITED" for it in recent)
    # Keep all running batches visible, even when newer finished batches fill the default list limit.
    batches = jobs.list(limit=None)
    batches.sort(key=lambda j: j["status"] in ("done", "error", "cancelled", "aborted"))
    return {"usage": resources.snapshot(), "gates": gate, "active_jobs": jobs.active_count(), "jobs": batches,
            "advice": resources.advise(gate["production_peak"], limited, len(recent))}
