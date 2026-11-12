"""按集合成成片（选几集就每集各出一个成片），以及分段视频的重新抽卡。

拼接清单由用户定：用哪些段、什么顺序、插哪些外部视频。画面码流原样拷贝，不重新压缩。
每一段的声音裁 / 补到这一段画面的长度再接 —— 各段音轨长短、采样率不一致时，
首尾直接相接会一路音画错位，而且不报错。
分辨率或编码和本集分段对不上的外部视频，只重编码那一段去适配；分段本身仍然原样。
分段之间规格不同就停下来说明，不把已经生成的画面压一遍。
"""
from __future__ import annotations

import os
import json
from functools import wraps
from pathlib import Path
import re
import shutil
import subprocess
import threading
import tempfile
import time

from . import agent_projects as A, agent_runtime as R, probe, submitted
from .incremental_files import Reader
from .local_timing import stage, count

BACKUP_DIR = "05_分段视频/_抽卡备份"
INSERT_DIR = "06_成片/插入素材"
VIDEO_EXT = (".mp4", ".mov", ".webm")
_WIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_START_LOCK = threading.Lock()


def _fresh_project_read(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        # A new, forced snapshot for EACH request, including execution preflight.
        # Slow SMB reads must not hold store.LOCK, also used by local config APIs.
        # Reader checks identities around reads; no previous view cache is reused.
        with Reader().cycle(force=True):
            return fn(*args, **kwargs)
    return wrapped


def _write_record(path, data):
    """Atomic, single-writer assembly records; never hold the global config lock.

    Only unique MASTER sidecars and this job's result.json use this path. Shared
    project settings still use the normal store transaction lock.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=target.parent,
                                         prefix=target.name + '.', suffix='.tmp', delete=False) as f:
            temp = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
        for attempt in range(5):
            try:
                os.replace(temp, target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(.05 * (attempt + 1))
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)


def _videos(pj):
    with stage('materials'):
        videos = [t for t in A.task_rows(pj.tasks(), legacy=True) if t["kind"] == "video"]
        count('tasks', len(videos))
        return videos


def _extras(pj) -> list:
    """可以插进清单的外部视频：抽卡备份和插入素材两个目录里的文件，新的在前。"""
    rows = []
    for folder in (BACKUP_DIR, INSERT_DIR):
        base = A.inside(pj.root, folder)
        for p in base.iterdir() if base.is_dir() else []:
            if p.is_file() and p.suffix.lower() in VIDEO_EXT:
                rows.append({"rel": f"{folder}/{p.name}", "name": p.name,
                             "from": "抽卡备份" if folder == BACKUP_DIR else "插入素材",
                             "mtime": p.stat().st_mtime})
    return sorted(rows, key=lambda r: -r["mtime"])


def _chosen(pj, episodes, videos=None) -> list:
    """要合成的集，按集号顺序。一集时传字符串，多集 / 全集传列表。"""
    wanted = [episodes] if isinstance(episodes, str) else list(episodes or [])
    known = sorted({t.get("episode", "") for t in (_videos(pj) if videos is None else videos)})
    unknown = [e for e in wanted if e not in known]
    if unknown:
        raise ValueError("这些集没有分段视频：" + "、".join(unknown))
    return [e for e in known if e in wanted]


def _in_order(pj, episodes, videos=None) -> list:
    """所选各集的分段，先按集、集内按剧本顺序。"""
    rank = {e: i for i, e in enumerate(episodes)}
    videos = [t for t in (_videos(pj) if videos is None else videos) if t.get("episode", "") in rank]
    return sorted(videos, key=lambda t: rank[t.get("episode", "")])


@_fresh_project_read
def plan(pj, episodes) -> dict:
    videos = _videos(pj)
    chosen = _chosen(pj, episodes, videos)
    with stage('outputs_validate'):
        rows = [{"rel": t["output"], "key": t["key"], "task": True, "episode": t.get("episode", ""),
                 "ok": R.valid_output(str(A.inside(pj.root, t["output"])))}
                for t in _in_order(pj, chosen, videos)]
        count('outputs_checked', len(rows))
    with stage('outputs_scan'):
        extras = _extras(pj)
    return {"episodes": sorted({t.get("episode", "") for t in videos}), "chosen": chosen,
            "rows": rows, "extras": extras}


@_fresh_project_read
def specs(pj, episodes, items) -> dict:
    """合成前先看每一集要拼的分段画面规格是否一致，供页面提示改用统一缩放。

    只比对本项目的分段：外部视频（插入素材、抽卡备份）规格不同会自动适配，不算冲突。
    返回不一致的集：[{episode, base, total, mismatch}]，全一致时为空。
    """
    videos = _videos(pj)
    chosen = _chosen(pj, episodes, videos)
    groups = _split(pj, chosen, list(items or []), videos)
    outputs = {t["output"] for t in videos}
    found = []
    for ep in chosen:
        infos = {}
        for rel in groups[ep]:
            if rel in outputs:
                with stage('outputs_validate'):
                    info = probe.media_info(str(A.inside(pj.root, rel)))
                    count('outputs_checked')
                if info:
                    infos[rel] = info
        ref = next((rel for rel in groups[ep] if rel in infos), None)
        if ref is None:
            continue
        base = infos[ref]
        diff = [rel for rel, info in infos.items() if _picture(info) != _picture(base)]
        if diff:
            found.append({"episode": ep, "base": f"{base['width']}x{base['height']}",
                          "total": len(infos), "mismatch": len(diff)})
    return {"episodes": found}


def save_insert(pj, filename: str, raw: bytes) -> dict:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", os.path.basename(filename or "")).strip(" .")
    if Path(name).suffix.lower() not in VIDEO_EXT:
        raise ValueError("只能插入 mp4 / mov / webm 视频")
    folder = A.inside(pj.root, INSERT_DIR)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / name
    if target.exists():
        target = folder / f"{target.stem}_{time.strftime('%Y%m%d_%H%M%S')}{target.suffix}"
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_bytes(raw)
    tmp.replace(target)
    if not R.valid_output(str(target)):
        target.unlink()
        raise ValueError("文件不是有效的视频")
    return {"rel": f"{INSERT_DIR}/{target.name}", "name": target.name}


def _split(pj, chosen: list, items: list, videos=None) -> dict:
    """清单按集分开，每集一个成片。

    分段视频归它自己那一集；插进来的外部视频（抽卡备份、插入素材）归它**上面最近的那一段**
    所在的集，排在最前面的归它下面第一段的集 —— 和人在清单里看到的位置一致。
    """
    owner = {t["output"]: t.get("episode", "") for t in (_videos(pj) if videos is None else videos)}
    marks = [owner.get(rel) for rel in items]
    groups = {e: [] for e in chosen}
    for i, rel in enumerate(items):
        ep = marks[i]
        if ep is None:
            before = [m for m in marks[:i] if m is not None]
            after = [m for m in marks[i + 1:] if m is not None]
            ep = before[-1] if before else (after[0] if after else chosen[0])
        if ep not in groups:
            raise ValueError(f"{rel} 属于 {ep or '未指定集'}，不在这次选的集里，刷新清单后再试")
        groups[ep].append(rel)
    empty = [e for e in chosen if not groups[e]]
    if empty:
        raise ValueError(f"{'、'.join(empty)} 一段都没勾，要么勾上几段，要么取消选这一集")
    return groups


def _prepare(pj, episodes, items) -> tuple:
    """把所有集的清单核对完：(所选集, 每集清单, 本项目分段输出, ffmpeg)。只读，秒级。"""
    videos = _videos(pj)
    chosen = _chosen(pj, episodes, videos)
    if not chosen:
        raise ValueError("先选要合成的集")
    outputs = {t["output"] for t in videos}
    checked = {}
    def valid(rel):
        if rel not in checked:
            with stage('outputs_validate'):
                path = A.inside(pj.root, rel)
                checked[rel] = path.suffix.lower() in VIDEO_EXT and R.valid_output(str(path))
                count('outputs_checked')
        return checked[rel]
    if items is None:
        groups = {}
        for ep in chosen:
            segments = _in_order(pj, [ep], videos)
            if not segments or any(not valid(t["output"]) for t in segments):
                raise ValueError(f"{ep} 的视频尚未完整生成，不能合成缺段成片")
            groups[ep] = [t["output"] for t in segments]
    else:
        if not items:
            raise ValueError("拼接清单是空的，至少保留一段")
        groups = _split(pj, chosen, list(items), videos)
    allowed = (BACKUP_DIR + "/", INSERT_DIR + "/")
    for rel in (r for rels in groups.values() for r in rels):
        if rel not in outputs and not str(rel).startswith(allowed):
            raise ValueError(f"只能拼接本项目的分段视频、抽卡备份或插入素材：{rel}")
        if not valid(rel):
            raise ValueError(f"{rel} 不存在或不是有效的视频，先生成或从清单里去掉")
    ff = probe.find_ffmpeg()
    if not ff:
        raise ValueError("未找到 ffmpeg")
    return chosen, groups, outputs, ff


@_fresh_project_read
def build(pj, episodes, items=None, fit_mismatch=False) -> dict:
    """每一集各出一个成片，当场合成完再返回。先把所有集的清单核对完，再逐集合成 —— 不会合出一半才报错。"""
    chosen, groups, outputs, ff = _prepare(pj, episodes, items)
    masters = [_build_one(pj, ff, ep, groups[ep], outputs, fit_mismatch=fit_mismatch) for ep in chosen]
    first = masters[0]
    return {"ok": True, "masters": masters, "episodes": chosen,
            "rel": first["rel"], "mode": first["mode"], "count": sum(m["count"] for m in masters)}


def _assembling(jobs, root: str) -> set:
    """本项目正在后台合成、还没合完的集。"""
    out = set()
    for job in list(jobs.jobs.values()):
        if job.project_root == root and job.kind == "assemble" and job.status == "running":
            out |= {k for k, v in list(job.items.items()) if v.get("state") in ("pending", "running")}
    return out


@_fresh_project_read
def start(pj, episodes, items, jobs, fit_mismatch=False) -> dict:
    """后台合成：清单当场核对，编码在后台逐集跑，页面可以接着做别的事。

    几十集一次合要一两个小时，放在请求里同步跑的话页面一直被挡着。
    每一集是任务明细里的一行，做完一集就能打开那一集的成片；停止会打断正在跑的那一集。
    """
    chosen, groups, outputs, ff = _prepare(pj, episodes, items)
    title = pj.meta().get("title", "")
    with _START_LOCK:
        running = sorted(_assembling(jobs, pj.root) & set(chosen))
        if running:
            raise ValueError(f"{'、'.join(running)} 正在合成，等它合完或先停止那一批")
        job = jobs.create("assemble", len(chosen), 1, project_root=pj.root,
                          project_name=title, provider="ffmpeg")
        for ep in chosen:
            job.set_item(ep, state="pending", msg=f"{len(groups[ep])} 段，排队中")

    def go():
        try:
            for ep in chosen:
                if job.cancelled:
                    job.set_item(ep, state="cancelled", msg="已停止，这一集没合")
                    continue
                job.set_item(ep, state="running", msg=f"正在合成 {len(groups[ep])} 段")
                try:
                    m = _build_one(pj, ff, ep, groups[ep], outputs,
                                   cancel=lambda: job.cancelled,
                                   fit_mismatch=fit_mismatch)
                    job.set_item(ep, state="ok", output=m["rel"], msg=f"{m['mode']}，共 {m['count']} 段")
                except Exception as exc:                    # noqa: BLE001
                    job.set_item(ep, state="cancelled" if job.cancelled else "failed", msg=str(exc)[:500])
                    job.log(ep, str(exc)[:500])
            counts = job.counts()
            job.status = "cancelled" if job.cancelled else ("error" if counts.get("failed") else "done")
        finally:
            job.finished_at = time.time()
            _write_record(str(A.inside(pj.root, f"07_检查与记录/jobs/{job.id}/result.json")), job.snapshot())
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True, "job_id": job.id, "episodes": chosen, "count": sum(len(g) for g in groups.values())}


def _build_one(pj, ff, episode: str, items: list, outputs: set, cancel=None,
               fit_mismatch: bool = False) -> dict:
    paths = [str(A.inside(pj.root, rel)) for rel in items]
    safe_ep = "".join(c for c in episode if c.isalnum() or c in "-_") or "EP01"
    rel = "06_成片/" + safe_ep + time.strftime("_MASTER_%Y%m%d_%H%M%S_") + str(time.time_ns())[-6:] + ".mp4"
    output = A.inside(pj.root, rel)
    output.parent.mkdir(parents=True, exist_ok=True)
    work = A.inside(pj.root, f"07_检查与记录/assemble-{time.time_ns()}")
    work.mkdir(parents=True)
    try:
        partial = work / "master.mp4"
        # 画面原样拷贝。音轨仍要按每一段画面的长度重写：AI 出的分段音轨常比画面长一点或短一点、
        # 采样率也各家不一，直接首尾相接会把后面所有段的声音往后推，而且 ffmpeg 不报错。
        ref = next((i for i, r in enumerate(items) if r in outputs), 0)
        keep = {i for i, r in enumerate(items) if r in outputs}
        error, mode = _join(ff, paths, partial, ref, keep, cancel=cancel,
                            fit_mismatch=fit_mismatch)
        if error or not R.valid_output(str(partial)):
            raise ValueError(f"{episode} 成片合成失败：" + (error or "输出文件未通过校验"))
        os.replace(partial, output)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _write_record(str(output.with_suffix(".json")), {"episode": episode, "items": list(items), "mode": mode,
                                                  "created_at": time.strftime("%Y-%m-%d %H:%M:%S")})
    return {"episode": episode, "rel": rel, "mode": mode, "count": len(items)}


def _picture(info) -> tuple:
    return (info.get("codec") or "", info["width"], info["height"], info.get("pix_fmt") or "")


def _picture_text(info) -> str:
    codec, w, h, pix = _picture(info)
    return f"{w}x{h} {codec or '未知编码'} {pix or '未知像素格式'}"


def _join(ff, paths, partial, ref=0, keep=(), cancel=None, fit_mismatch=False):
    """画面原样拼接，返回 (错误, 方式)。错误为空表示成功。

    每一段先做成临时文件：视频轨 `-c copy`，声音裁 / 补到这一段画面的长度。
    再把临时文件无损接起来，最后只把声音收成一条 AAC —— 垫在每段末尾的 AAC 帧
    会把下一段的声音往后推，所以不能逐段压 AAC 再拷贝。

    `keep` 是本项目分段的下标。默认它们规格和基准段不同就停下，不重编码；
    外部视频规格不同时，只重编码那一段去适配基准段。

    `fit_mismatch=True` 时改走剪辑软件那条路：规格不同的本集分段也逐段重编码
    适配到统一目标（基准宽高 + h264/yuv420p），代价是被适配的那几段掉一次画质。
    """
    infos = [probe.media_info(p) for p in paths]
    if any(i is None for i in infos):
        bad = [p for p, i in zip(paths, infos) if i is None]
        return "读不到这些视频的流信息：" + "、".join(Path(p).name for p in bad), ""
    base = infos[ref]
    keep = set(keep or ())
    # 统一目标是「基准宽高 + h264/yuv420p」：基准段自己是 hevc/10bit 时，
    # 只转其它段会让两者继续对不上，所以目标编码固定，基准段也一起转。
    target = _picture(base)
    if fit_mismatch:
        target = ("h264", base["width"] + base["width"] % 2,
                  base["height"] + base["height"] % 2, "yuv420p")
    fitted = 0
    parts = []
    deadline = time.monotonic() + 3600
    for i, (path, info) in enumerate(zip(paths, infos)):
        if cancel and cancel():
            return "已停止", ""
        dest = partial.parent / f"part_{i}.mkv"
        if _picture(info) == target:
            error = _copy_part(ff, path, info, dest, cancel, deadline)
        elif i in keep and not fit_mismatch:
            return (f"{Path(path).name} 的画面是 {_picture_text(info)}，本集用来对齐的分段是 {_picture_text(base)}。"
                    "原画质拼接不会重编码分段视频，请换成同一分辨率和编码后再合成"
                    "（合成对话框里可以勾选「允许统一缩放规格」，改为逐段重编码适配）", "")
        else:
            error = _fit_part(ff, path, info, base, dest, cancel, deadline,
                              target if fit_mismatch else None)
            if not error:
                fitted += 1
        if error:
            return error, ""
        parts.append(dest)
    script = partial.parent / "list.txt"
    lines = ["file '" + p.resolve().as_posix().replace("'", r"'\''") + "'" for p in parts]
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    error = _run([ff, "-nostdin", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(script),
                  "-map", "0:v:0", "-map", "0:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                  "-movflags", "+faststart", str(partial)], cancel, deadline)
    if error:
        return error, ""
    if fitted:
        if fit_mismatch:
            mode = (f"统一规格拼接（{len(paths) - fitted} 段画面原样，{fitted} 段重编码适配到 "
                    f"{target[1]}x{target[2]}，声音对齐画面）")
        else:
            mode = (f"原画质拼接（{len(paths) - fitted} 段画面原样，{fitted} 段规格不同已单独适配，声音对齐画面）")
    else:
        mode = "原画质拼接（画面不重编码，声音对齐画面）"
    return "", mode


def _span(path, info) -> float:
    # 每一段的声音都裁 / 补到**这一段画面**的长度。concat 按每段最长的那条流接下一段：
    # 声音比画面长 0.5 秒，下一段的声音就晚 0.5 秒出来，而且一段段往后累加。
    return max(probe.video_duration(path, info["fps"]), 0.1)


def _copy_part(ff, path, info, dest, cancel, deadline) -> str:
    span = f"{_span(path, info):.3f}"
    audio = (f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
             f"asetpts=PTS-STARTPTS,apad,atrim=end={span}")
    if info["audio"]:
        cmd = [ff, "-nostdin", "-y", "-v", "error", "-i", path, "-map", "0:v:0", "-map", "0:a:0",
               "-c:v", "copy", "-af", audio, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(dest)]
    else:
        cmd = [ff, "-nostdin", "-y", "-v", "error", "-i", path, "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo",
               "-filter_complex", f"[1:a]atrim=end={span},asetpts=PTS-STARTPTS[a]",
               "-map", "0:v:0", "-map", "[a]", "-c:v", "copy", "-c:a", "pcm_s16le", str(dest)]
    return _run(cmd, cancel, deadline)


def _fit_part(ff, path, info, base, dest, cancel, deadline, target=None) -> str:
    """外部视频和分段规格不同：只重编码这一段，缩放到分段的宽高。

    `target` 给了就按它（h264/宽/高/像素格式）统一输出，用于「允许统一缩放规格」：
    这时连本集分段也可以被转换，且不再要求基准段本身必须是 h264/yuv420p。
    """
    name = Path(path).name
    if target:
        _codec, w, h, _pix = target
    else:
        w, h = base["width"], base["height"]
        if base.get("codec") != "h264" or base.get("pix_fmt") != "yuv420p" or w % 2 or h % 2:
            return (f"{name} 的画面是 {_picture_text(info)}，和本集分段 {_picture_text(base)} 不同。"
                    "原画质拼接不能改分段的画面，这一段也无法适配进去，请去掉或先导出成相同规格")
    fps = base["fps"] if 1 <= base["fps"] <= 60 else 30
    span = f"{_span(path, info):.3f}"
    video = (f"[0:v:0]setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=decrease,"
             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps:g},format=yuv420p[v]")
    inputs = ["-i", path]
    if info["audio"]:
        graph = (video + f";[0:a:0]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                 f"asetpts=PTS-STARTPTS,apad,atrim=end={span}[a]")
        maps = ["-map", "[v]", "-map", "[a]"]
    else:
        inputs += ["-f", "lavfi", "-t", span, "-i", "anullsrc=r=48000:cl=stereo"]
        graph = video
        maps = ["-map", "[v]", "-map", "1:a:0"]
    return _run([ff, "-nostdin", "-y", "-v", "error", *inputs, "-filter_complex", graph, *maps,
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                 "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", str(dest)], cancel, deadline)


def _run(cmd, cancel, deadline) -> str:
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, creationflags=_WIN)
    while True:
        try:
            _, err = proc.communicate(timeout=0.5)
            break
        except subprocess.TimeoutExpired:
            stop = "已停止" if cancel and cancel() else "合成超过一小时" if time.monotonic() > deadline else ""
            if stop:
                proc.kill()
                proc.communicate()
                return stop
    return err.decode("utf-8", errors="replace")[-1000:] if proc.returncode else ""


def reroll(pj, key: str) -> dict:
    """图片或视频先备份再重抽；提示词、参考图、输出路径保持不变。"""
    return {"ok": True, "backup": reroll_many(pj, [key])[0]["backup"]}


def reroll_many(pj, keys: list[str]) -> list[dict]:
    """Validate the whole selection before moving outputs; restore on backup failure."""
    if not isinstance(keys, list) or not keys or any(not isinstance(k, str) or not k for k in keys):
        raise ValueError("请勾选需要重新抽卡的已完成任务")
    bykey = {t["key"]: t for t in A.task_rows(pj.tasks(), legacy=True)}
    tasks = []
    for key in dict.fromkeys(keys):
        task = bykey.get(key)
        if not task:
            raise ValueError("任务不存在，请刷新后再试：" + key)
        if not R.valid_output(str(A.inside(pj.root, task["output"]))):
            media = "视频" if task["kind"] == "video" else "图片"
            raise ValueError(f"{key} 还没有有效{media}，直接生产即可，不需要重新抽卡")
        tasks.append(task)
    moved = []
    try:
        for task in tasks:
            current = A.inside(pj.root, task["output"])
            backup_dir = (BACKUP_DIR if task["kind"] == "video" else
                          (current.parent.relative_to(Path(pj.root).resolve()) / "_抽卡备份").as_posix())
            folder = A.inside(pj.root, backup_dir)
            folder.mkdir(parents=True, exist_ok=True)
            backup = folder / f"{current.stem}_{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns()}{current.suffix}"
            os.replace(current, backup)
            moved.append({"key": task["key"], "backup": f"{backup_dir}/{backup.name}"})
        for task in tasks:
            submitted.clear(pj.root, task["output"])
        A.select(pj, {t["key"]: True for t in tasks})
    except Exception:
        for row in reversed(moved):
            undo_reroll(pj, row["key"], row["backup"])
        raise
    return moved


def undo_reroll(pj, key: str, backup_rel: str) -> None:
    """重新抽卡没能开跑：把原产物放回原处。"""
    task = next((t for t in A.task_rows(pj.tasks(), legacy=True) if t["key"] == key), None)
    backup = A.inside(pj.root, backup_rel)
    if task and backup.is_file():
        current = A.inside(pj.root, task["output"])
        if not current.exists():
            os.replace(backup, current)
