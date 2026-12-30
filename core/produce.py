# -*- coding: utf-8 -*-
"""出图出片的执行层 —— **不认哪一套生产体系**。

这里只有「拿到一条任务，怎么把它做出来」：参考图变成能发出去的形式、
按依赖分层派单、调服务商、量一下出来的东西对不对、把手改过的提示词护住。
任务长什么样由体系层（core/stages.py）装配，这一层只消费固定的几个字段：

    key / prompt_ref / reference_images[] / params / output

所以换一套生产体系（环节表、资产分类、提示词模板全变）时，这个文件不用动。
之所以要单独放：这里是踩坑最密集的地方（参考图形式声明错会静默丢图、
缺图不能凑合出、比例不对接口不报错），修复必须能干净地同步到别的体系分支上。
"""

from __future__ import annotations

import os
import re
from typing import Callable, Optional

from . import accounts, audio_refs, diagnose, ledger, probe, soften, submitted, uploader, video_inputs, cloud_usage
from .apiutil import TASK_FATAL, ApiError, resolve_ref
from .video_refs import primary_refs, ref_file, uses_handoff
from .providers import ImageTask, VideoTask, build as build_provider
from .store import Project, read_text, write_text


def write_prompt_txt(pj: Project, rel: str, text: str, log=None) -> None:
    """环节5/8 落盘一份提示词 txt。

    走这里而不是直接 write_text，是为了在覆盖**手改过**的那份之前先备份 +
    说一声。人在页面上改好一条、隔天重跑一次环节8 就被悄悄盖掉 ——
    这种事不报出来，等出图不对劲再回头找，原文已经没了。
    """
    from . import promptfile
    try:
        promptfile.guard_overwrite(pj, rel, text, log)
    except Exception:                                   # noqa: BLE001
        pass                                            # 备份失败不该挡住主流程
    write_text(pj.p(*rel.split("/")), text)


def _ordered_asset_refs(*groups, exclude: str = "") -> list:
    """按首次出现顺序合并资产 ID。"""
    out, seen = [], set()
    for group in groups:
        if isinstance(group, str):
            group = [group]
        for raw in (group or []):
            rid = str(raw or "").strip()
            if not rid or rid == exclude or rid in seen:
                continue
            seen.add(rid)
            out.append(rid)
    return out


class AssetDependencyCycleError(RuntimeError):
    """资产参考图形成闭环，任何一个成员都不可能成为第一张。"""


def asset_dependency_cycles(items: list) -> list:
    """返回资产/任务依赖图里的强连通分量；每一组都是一个真实循环。

    同时接受环节4的资产结构（asset_id/reference_assets）和 tasks.json 的任务结构
    （key/reference_images），便于分析阶段与生产阶段使用同一套判断。
    """
    by_key = {}
    order = {}
    for item in items or []:
        key = str(item.get("key") or item.get("asset_id") or "").strip()
        if key and key not in by_key:
            order[key] = len(order)
            by_key[key] = item
    graph = {}
    for key, item in by_key.items():
        if "key" in item:
            refs = [r.get("asset_id") for r in (item.get("reference_images") or [])]
        else:
            refs = _ordered_asset_refs([item.get("parent_asset_id")],
                                       item.get("reference_assets") or [])
        graph[key] = [str(r) for r in refs if str(r) in by_key]

    index = 0
    stack, on_stack = [], set()
    indexes, lowlinks, cycles = {}, {}, []

    def visit(node):
        nonlocal index
        indexes[node] = lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for dep in graph[node]:
            if dep not in indexes:
                visit(dep)
                lowlinks[node] = min(lowlinks[node], lowlinks[dep])
            elif dep in on_stack:
                lowlinks[node] = min(lowlinks[node], indexes[dep])
        if lowlinks[node] != indexes[node]:
            return
        component = []
        while stack:
            member = stack.pop()
            on_stack.remove(member)
            component.append(member)
            if member == node:
                break
        if len(component) > 1 or (component and component[0] in graph[component[0]]):
            cycles.append(sorted(component, key=lambda x: order[x]))

    for node in graph:
        if node not in indexes:
            visit(node)
    return sorted(cycles, key=lambda c: min(order[x] for x in c))


def asset_deps(tasks: list) -> dict:
    """每条资产任务在**这一批里**要等的那几条 → `{key: [key, ...]}`。

    这是分层的替代品。分层是「层内并发、层间串行」——正确但是慢：一层里有一条
    慢的（4K 出图、被审核挡了要改写重试几轮），**整层都在等它**，
    后面那些参考图早就齐了的也干等着。

    改成按条记依赖之后，执行器就绪即派：一条的参考图全好了它立刻开跑，
    等的只是自己真正依赖的那几条。产出和分层完全一样，只是不白等。

    成环照旧在派任务前就报出来 —— 换了调度方式不代表环能跑了。
    环的表现会变成「谁都不就绪」，那种「卡住」比报错难查得多。

    批外的不算依赖：已经出好的（不在 tasks 里）本来就不用等；
    判定不出图的在装配那一层已经挑掉了（见 run_v34.split_refs）。
    """
    cycles = asset_dependency_cycles(tasks)
    if cycles:
        detail = "；".join(" ↔ ".join(group) for group in cycles)
        raise AssetDependencyCycleError(
            f"资产循环依赖：{detail}。这些资产互相把对方当参考图，没有任何一个能先生产。"
            "请回到环节4调整 dependency_order/reference_assets：同级资产不得互相引用，"
            "每条引用只能指向更早完成的基础资产或状态资产。")
    keys = {t["key"] for t in tasks}
    out = {}
    for t in tasks:
        out[t["key"]] = sorted({
            str(r.get("asset_id") or "")
            for r in (t.get("reference_images") or [])
            if str(r.get("asset_id") or "") in keys
            and r.get("asset_id") != t["key"]})
    return out


def asset_layers(tasks: list) -> list:
    """把资产任务按参考图依赖分层：第 0 层没有参考图，第 N 层的参考图都在前面几层。

    为什么必须分层：状态资产 ST007 的父资产或来源图是 ST006，而任务是按环节4 的输出顺序
    排的、并发跑的。ST006 还在生成时 ST007 就被派出去，读不到 ST006.png 就直接
    失败（实测：ST007 重试两次全报「参考图文件不存在」）。
    分层之后层内并发、层间串行，来源资产必然先出完，竞态从根上没了。

    成环时必须在派任务前立即失败并报出成员。把循环组塞进同一层并发并没有消除依赖，
    只会让它们同时读取尚不存在的参考图，看起来像互相等待。
    """
    cycles = asset_dependency_cycles(tasks)
    if cycles:
        detail = "；".join(" ↔ ".join(group) for group in cycles)
        raise AssetDependencyCycleError(
            f"资产循环依赖：{detail}。这些资产互相把对方当参考图，没有任何一个能先生产。"
            "请回到环节4调整 dependency_order/reference_assets：同级资产不得互相引用，"
            "每条引用只能指向更早完成的基础资产或状态资产。")
    by_key = {t["key"]: t for t in tasks}
    layers, placed = [], set()
    rest = list(tasks)
    while rest:
        cur = [t for t in rest
               if all(r.get("asset_id") in placed or r.get("asset_id") not in by_key
                      for r in (t.get("reference_images") or []))]
        if not cur:  # 理论上已被上面的强连通分量检查覆盖；保留防御，绝不静默并发。
            blocked = "、".join(t["key"] for t in rest)
            raise AssetDependencyCycleError(f"资产依赖无法继续分层：{blocked}")
        layers.append(cur)
        placed.update(t["key"] for t in cur)
        rest = [t for t in rest if t["key"] not in placed]
    return layers


def _ref_rules(provider_cfg: dict, media: str) -> tuple:
    """这一家对参考图有什么要求 → `(最长边, 要什么格式)`。

    **没声明就是没要求：不缩、不转、原样发。** 用户原话（2026-08-31）：
    「PNG 改 JPG 除非是服务商要求，否则都不要对原图进行修改才对」。

    原来这里是 `provider_cfg.get("ref_max_side", 1024)` —— 而 `ref_max_side`
    全项目没有任何一处设置过，所以那个 1024 是**唯一**生效的值：每一张
    参考图都被缩到最长边 1024 再转 JPEG q80。1024x1536 的故事板发出去是
    682x1024，只剩 44% 的像素；2048x2048 的资产只剩 25%。而参考图是喂给
    模型的身份和构图来源，谁都没选过这件事。

    要求写在服务商自己的 capabilities 里（`ref_max_side` / `ref_format`），
    这样「这一家的限制」和「代码里的默认值」不会再混成一件事。
    项目配置里显式填了就盖过声明 —— 那是人明确要的。
    """
    side, fmt = 0, ""
    try:
        from . import providers as _P
        cls = _P.REGISTRY.get(_P.resolve_id(provider_cfg.get("provider") or ""))
        cap = (cls().capabilities() if cls else {}) or {}
        for blk in ((cap.get(media) or {}), cap):
            side = side or int(blk.get("ref_max_side") or 0)
            fmt = fmt or str(blk.get("ref_format") or "")
    except Exception:                                       # noqa: BLE001
        pass
    # 配置里填了就听配置的。**空字符串不算填了** ——
    # 页面上没填的框存下来是空串，拿它当 0 会把声明的上限抹掉。
    v = provider_cfg.get("ref_max_side")
    if v not in (None, ""):
        side = int(v)
    v = provider_cfg.get("ref_format")
    if v not in (None, ""):
        fmt = str(v)
    return side, fmt


def make_ref_resolver(pj: Project, prov, provider_cfg: dict, model: str,
                      ref_side: int, media: str = "image",
                      ref_fmt: str = "") -> Callable:
    """把参考图引用变成能发出去的形式。

    配了对象存储 → 一律传上去换公网链接。不只是为了那些只收 URL 的接口：
    能吃 data URI 的家，请求体也从几 MB 的 base64 缩成一行链接，快且稳。
    没配 → 转 data URI；碰上只收 URL 的模型就明确报错说去哪配。

    **例外必须按服务商的声明来，不能一刀切上传**（这是踩过的坑）：
      · needs_bytes 的家（multipart）→ 给本机路径
      · accepts_url 为假的家（把参考图内联进某字段、只认裸 base64）→ 给 data URI
    给错形式的后果不是报错，是**参考图被丢掉照样出图** —— 状态资产没了父资产或来源
    参考，脸就不是本人，而且任务标 ok 没人知道。
    """
    up = provider_cfg.get("upload") or {}
    configured = uploader.configured(up) and up.get("mode", "always") != "when_required"
    need_url = prov.needs_url(model, media)
    need_bytes = prov.needs_bytes(model)
    can_url = prov.accepts_url(model, media)
    use_url = need_url or (configured and can_url)
    from .reference_images import DEFAULT_MAX_BYTES, local_copy, remote_copy
    try:
        block = prov.capabilities().get(media) or {}
    except (AttributeError, NotImplementedError):
        block = {}  # 老外挂可不声明能力；仍执行共用上传体积限制。
    effective = dict(block, **block.get('model_options', {}).get(model, {}))
    maximum = min(DEFAULT_MAX_BYTES, int(effective.get('ref_max_bytes') or DEFAULT_MAX_BYTES))

    def resolve(src: str, log: Callable = print, cancel: Optional[Callable] = None) -> str:
        src = (src or "").strip()
        if not src:
            return src
        original_url = src if src.startswith(('https://', 'http://')) else ''
        if original_url:
            src = remote_copy(original_url, pj.root, log)
        # **先验这张图是不是真的图，再决定怎么送。**
        # 三条分支（本机路径 / data URI / 传对象存储）以前各走各的，
        # 而 0 字节的文件在每一条上都过得去：传上去是个空对象、
        # 转 data URI 是段空数据 —— 服务商收到的是「有参考图」，
        # 实际什么都没有。出来的脸不是本人，任务标 ok，只能靠肉眼在几百张里发现。
        try:
            path0 = src if os.path.isabs(src) else os.path.join(pj.root, src)
            if not probe.have_output(path0):
                # 在 try 里抛：下面那个 except 会去查这张图**为什么**不在
                # （多半是它自己那一条失败了），把真正的原因接上来。
                raise ApiError(
                    f"参考图不存在或者是个空文件：{src}。"
                    f"少一张参考图出来的就不是同一个人，所以这一条不出。")
            prepared = local_copy(path0, pj.root, max_side=ref_side, fmt=ref_fmt, maximum=maximum, log=log)
            if original_url and prepared == path0 and not need_bytes and can_url:
                return original_url
            if need_bytes:
                # 本机绝对路径，provider 自己读字节塞 multipart
                return prepared
            if not use_url:
                return resolve_ref(prepared, pj.root)
            return uploader.to_url(prepared, up, project_root=pj.root, log=log, cancel=cancel)
        except ApiError as exc:
            raise _why_ref_missing(pj, src, exc) from exc

    return resolve


def _why_ref_missing(pj: Project, src: str, exc: ApiError) -> ApiError:
    """参考图不见了 —— 多半是它**自己那张图没出成**，而不是文件被谁删了。

    实跑：ST001 因为「图片额度用完」没出来，紧接着 ST002 报
    「参考图文件不存在: …/ST001.png」。照着这句话去查，只会去翻硬盘 ——
    而真正要处理的是额度，那条记录就在同一份失败清单里。

    所以这里回头查一眼：这个文件名对应的资产，是不是刚刚失败过。
    查得到就把**它的**失败原因接在后面。
    """
    stem = os.path.splitext(os.path.basename(src))[0]
    if not stem:
        return exc
    # 文件名常带后缀：PH006_R01.png / C001_V02.png —— 而失败记录的 target
    # 是资产号 PH006。只做全等匹配会**永远对不上**，于是这条线索白搭。
    # 实跑撞到：LK006 报「参考图 PH006_R01.png 不存在」，而 PH006 自己
    # 就在同一份清单里失败着，程序却没把两条连起来。
    cands = {stem, re.sub(r"_(R|V)\d+$", "", stem)}
    for d in diagnose.load(pj.root):
        aid = str(d.get("target"))
        if aid not in cands:
            continue
        better = ApiError(
            f"{exc}\n"
            f"—— 这张图之所以不在，是因为 {aid} 自己没出成："
            f"{d.get('title') or d.get('code')}。\n"
            f"要处理的是那一条，不是这一条：{(d.get('raw') or '')[:200]}",
            getattr(exc, "status", 0) or 0, TASK_FATAL)
        better.extra_fix = [f"先把 {aid} 出出来（它的失败原因见上），"
                            f"这一条会跟着好 —— 单独重试这一条没用"]
        return better
    return exc


# 提示词里 `Image 1 = C001 名称` 这种映射行。全角冒号/等号都认。
_IMAGE_MAP = re.compile(r"[Ii]mage\s*(\d+)\s*[=＝:：]\s*([A-Za-z0-9_\-]+)")

# V5.6 要求每个 Image 槽位写全六字段（第一个是 `Image N = ID`，剩下五个在这）。
# 只写「控制什么/不控制什么」是不够的 —— 模型知道这张图有权决定哪些维度，
# 却不知道**这张图是谁**。实跑时就撞过：提示词写了 Image 1 的控制范围，
# 没说 Image 1 是哪个人，模型把另一个角色的脸套了上去。
#
# 标签同时认 V5.6 的英文原文和中文写法：模板是中文写的，但用户可能
# 直接从 skill 文档里粘英文段落过来。认死一种会把对的判成错的。
_MAP_FIELDS = (
    ("who", "这张图是谁/是什么 + 画面可见内容",
     r"(?:Who\s*/?\s*What[^\n:：]*|是谁[^\n:：]*|身份与可见内容|可见内容)"),
    ("state", "故事时间 / 当前状态",
     r"(?:Story\s*Time[^\n:：]*|故事时间[^\n:：]*|时间与当前状态|当前状态)"),
    # 这两项同时认 V5.6 的 Controls / Does Not Control 和我们原有的
    # MUST PRESERVE / MUST NOT COPY —— 后者是前者的更细一层拆分，
    # 表达的是同一件事。只认新写法会把已经写对的提示词判成错的。
    ("controls", "有权控制的维度",
     r"(?:Controls|控制的维度|有权控制|MUST\s+PRESERVE)"),
    ("not_controls", "无权控制的维度",
     r"(?:Does\s*Not\s*Control|不控制|无权控制|MUST\s+NOT\s+COPY"
     r"|DOES\s+NOT\s+CONTROL)"),
    ("scope", "适用范围", r"(?:Applicable\s*Scope|适用范围)"),
)
_MAP_FIELD_RE = {
    key: re.compile(rf"^[\s\-·*]*{pat}\s*[:：]\s*(\S.*)$", re.M | re.I)
    for key, _label, pat in _MAP_FIELDS
}


def _image_sections(prompt: str) -> dict:
    """按 `Image N =` 把提示词切成每张图各自的一段。

    切段是必须的：五个字段名在整篇里各出现一次也能匹配上，
    但那可能全都挂在 Image 1 下面，Image 2 一个字段都没有。
    不切段的校验会把「只写了第一张」判成合格。
    """
    hits = list(_IMAGE_MAP.finditer(prompt or ""))
    out = {}
    for i, m in enumerate(hits):
        n = int(m.group(1))
        end = hits[i + 1].start() if i + 1 < len(hits) else len(prompt)
        out.setdefault(n, prompt[m.start():end])
    return out


_HAS_CONTROL = re.compile(
    r"身份绑定|严格继承|继承|有权控制|Controls|MUST\s+PRESERVE", re.I)
_HAS_DENY = re.compile(
    r"禁止改变|不照搬|不得照搬|不许照搬|无权控制|不控制"
    r"|Does\s*Not\s*Control|MUST\s+NOT\s+COPY", re.I)


def _who_is_named(sec: str, aid: str) -> bool:
    """这张图「是谁/是什么」说清了没有。分行和行内两种写法都算。

      分行  是谁/是什么 + 画面可见内容：成年男性正面半身…
      行内  Image 1=PH001 Isabel身份；Image 2=COST001女款礼服

    行内那种是模型被要求压缩之后的自然产物，语义上是完整的。
    只认分行的话会把「其实说清了」判成「没说清」，然后拦住整批生产 ——
    实测 41 条全被拦，而它们大体是对的。
    """
    if _MAP_FIELD_RE["who"].search(sec):
        return True
    m = re.search(r"[Ii]mage\s*\d+\s*[=＝:：]\s*" + re.escape(aid)
                  + r"([^\n；;。]*)", sec)
    return bool(m and len(m.group(1).strip(" \u3000,，、")) >= 2)


def _authority_split(sec: str) -> bool:
    """「能控制什么」和「不能控制什么」两头都说到了没有。"""
    return bool(_HAS_CONTROL.search(sec)) and bool(_HAS_DENY.search(sec))


def check_identity_map(prompt: str, want_refs: list, who: str = "",
                       ref: str = "") -> tuple:
    """V5.6 六字段身份映射。返回 (硬错误, 提醒)。

    **按危害分级，不是缺一项就停。** V5.6 的硬拦条件写的是「语义映射不完整」，
    它点名的风险是身份说不清（「无法消歧时阻断」）。
    「没按六行分开写」不等于「说不清」。

      硬停  任何一张图说不出它是谁       —— skill 点名的那条：无法消歧时阻断
      提醒  身份清楚，但没逐张划分权威   —— 见下
      提醒  缺时间 / 适用范围            —— 全局约束覆盖得住

    **「≥2 张却没划分权威」原来是硬停，那一条是我自己加的，已经降级。**
    skill 的硬拦条件只有一句「无法消歧时阻断」，而这种情况**身份是说清了的**
    （报错自己都写着「只说了是谁、没说各自管什么」）。
    加了它的实际后果：一条 6 张参考图的场景状态提示词把整批生产拦住，
    而它并没有说不清谁是谁 —— 这就是把自己的偏好当成规范去拦人。

    多图不划分权威确实会让模型平均融合，所以照旧报出来，
    但那是「做出来可能不对」，不是「做不出来」——归提醒。
    """
    want = [(r.get("image_n") or i + 1, str(r.get("asset_id") or ""))
            for i, r in enumerate(want_refs)]
    if not want:
        return "", ""
    secs = _image_sections(prompt or "")
    if not secs:
        return "", ""            # 连编号都没有，由 check_image_map 管，别报两遍

    nameless, thin, soft = [], [], []
    for n, aid in want:
        sec = secs.get(n)
        if sec is None:
            continue             # 编号缺失归 check_image_map
        if not _who_is_named(sec, aid):
            nameless.append(f"Image {n}（{aid}）")
            continue
        if len(want) >= 2 and not _authority_split(sec):
            thin.append(f"Image {n}（{aid}）")
        gone = [label for key, label, _ in _MAP_FIELDS
                if key in ("state", "scope")
                and not _MAP_FIELD_RE[key].search(sec)]
        if gone:
            soft.append(f"Image {n}（{aid}）少了 " + "、".join(gone))

    if nameless:
        return ("REFERENCE_MAPPING_BLOCKED　有参考图没说清它是谁。"
                + _whose(who, ref)
                + "说不清的是：" + "；".join(nameless)
                + "。出图模型收到的是几张没有标签的图 —— 只说「这张图控制服饰」"
                  "不够，它不知道这张图是哪个人，多人场景必然张冠李戴（实跑撞过）。"
                  "每个 Image 编号后面要紧跟这张图是谁/是什么，"
                  "比如 `Image 1 = C002 甲，成年男性正面半身`。"), ""
    notes = []
    if thin:
        notes.append(
            f"这 {len(thin)} 张只说了是谁、没说各自管什么："
            + "；".join(thin)
            + "。多图不划分权威时模型容易几张平均融合 —— "
              "逐张写清有权控制和无权控制会稳得多。")
    if soft:
        notes.append("；".join(soft) + "。这几项缺了容易让未来状态提前用上"
                                      "（伤口在受伤前出现），或者一张图的权威被无限扩张。")
    return "", "　".join(notes)

def _whose(who: str, ref: str) -> str:
    """出问题的是哪一条任务、该去改哪个文件。

    不写这一句的代价是真实踩过的：报错只说「Image 1（PS001）缺…」，
    人就去找 PS001 的提示词 —— 而那是**被引用的那张图**，它自己没问题。
    要改的是引用它的那个资产。
    """
    if not who:
        return ""
    return (f"出问题的是 **{who}** 这一条的提示词"
            + (f"（{ref}）" if ref else "")
            + "，不是被它引用的那张图。")


def _auto_fix_image_map(prompt: str, want_refs: list) -> tuple:
    """正文里 Image 映射写错时，以上传列表为准直接改过来。返回 (改后的正文, 改了哪些)。

    能确定唯一正确答案的才改：正文写了 `Image n = X`、而第 n 张实际
    要传的是 aid —— 那一行就改成 `Image n = aid`。X 原本指着谁、为什么
    写错，都不用管：出图模型只认编号，编号和第几张对上就对了。

    **缺编号不补、多写的编号不删** —— 那两种没有唯一正确答案：
    补行补在哪个位置、措辞怎么写没有标准；多写的里面混着「不出图但
    正文保留编号」的约定（no_image_refs），删错一个比留着更糟。
    这两种留给 `check_image_map` 照旧报错拦下。
    """
    want = [(r.get("image_n") or i + 1, str(r.get("asset_id") or ""))
            for i, r in enumerate(want_refs or [])]
    fixes = []
    for n, aid in want:
        m = re.search(rf"[Ii]mage\s*{n}\s*[=＝:：]\s*([A-Za-z0-9_\-]+)",
                      prompt or "")
        if m and m.group(1) != aid:
            prompt = prompt[:m.start(1)] + aid + prompt[m.end(1):]
            fixes.append(f"Image {n} 由 {m.group(1)} 纠正为 {aid}")
    return prompt, fixes


def check_image_map(prompt: str, want_refs: list, who: str = "",
                    ref: str = "", no_image: list = None) -> tuple:
    """核对提示词里的 Image 编号和程序实际上传顺序是否一致。

    出图模型收到的是 N 张**没有标签**的图，它只知道第 1 张、第 2 张。
    它不认识 `C001` 这个编号 —— 所以提示词必须逐张写 `Image 1 = C001 ...`，
    而且编号顺序必须等于上传顺序（reference_images 按 image_n 排的那个顺序）。

    编号写错的后果不是报错，是**每张参考图都被错误归属**：模型拿病房那张图
    去沿用人脸。图照出、任务标 ok，只能靠肉眼在几百张里发现。

    返回 (硬错误, 提醒)。分两级是因为轻重差很远：
      · 写了映射但对不上 → 硬停。已经确定是错的，出图只会浪费钱。
      · 两张以上却没写映射 → 硬停。模型不可能知道哪张是哪张。
      · 只有一张且没写映射 → 只提醒。顺序上不存在歧义，但仍该补。

    `no_image` 是装配那一层按 skill 挑出去的那几张（见 `run_v34.split_refs`）：
    正文里有它的编号、附件里没有它的图，**这是对的**，所以那几个号不算
    「多写了」。但要说出来 —— 不然就成了「声明 3 张只传 2 张」那类静默降级。
    """
    want = [(r.get("image_n") or i + 1, str(r.get("asset_id") or ""))
            for i, r in enumerate(want_refs)]
    skipped = {int(r.get("image_n") or 0): r for r in (no_image or [])
               if isinstance(r, dict) and str(r.get("asset_id") or "")}
    note = ""
    if skipped:
        note = (_whose(who, ref) + "、".join(
            f"Image {n} = {r['asset_id']}"
            f"（{r.get('decision') or '不出图'}"
            + (f"：{r['reason']}" if r.get("reason") else "") + "）"
            for n, r in sorted(skipped.items()))
            + " 按 skill 第七章不出图（只有文字契约），所以没有作为参考图上传；"
              "正文里对它的文字描述照旧生效。")
    if not want:
        return "", note
    got = _IMAGE_MAP.findall(prompt or "")
    if not got:
        head = (_whose(who, ref)
                + "提示词里没有 `Image N = 资产ID` 的参考图映射，"
                + f"但这一条要传 {len(want)} 张参考图（{'、'.join(a for _, a in want)}）。")
        if len(want) >= 2:
            return (head + "两张以上参考图却不说哪张是谁，模型只能猜，"
                    "必然把其中一张的身份用到别处 —— 所以这里停下。"
                    "去「任务明细」改这一条的提示词，逐张写 `Image 1 = 资产ID 名称`，"
                    "顺序和上面括号里一致；或者重跑对应的文字环节。"), note
        return "", head + "只有一张、顺序上没有歧义，先照常出图，但建议补上。" + note

    seen = {}
    for n, aid in got:
        seen.setdefault(int(n), aid)        # 同一编号重复出现时取第一次
    problems = []
    for n, aid in want:
        claim = seen.get(n)
        if claim is None:
            problems.append(f"Image {n} 应该是 {aid}，提示词里没提这个编号")
        elif claim != aid:
            problems.append(f"Image {n} 实际传的是 {aid}，提示词里却写成 {claim}")
    extra = sorted(set(seen) - {n for n, _ in want} - set(skipped))
    if extra:
        problems.append("提示词里多写了 Image "
                        + "、".join(str(n) for n in extra)
                        + f"（这一条只有 {len(want)} 张）")
    if problems:
        return ("参考图编号和实际上传顺序对不上。" + _whose(who, ref)
                + "；".join(problems)
                + f"。实际上传顺序是 {'、'.join(f'Image {n}={a}' for n, a in want)}。"
                  "编号错位等于每张参考图都被错误归属（拿场景图去沿用人脸），"
                  "出来的东西看着正常但全是错的，所以这里停下。"
                  "去「任务明细」按实际顺序改这一条的映射。"), note
    return "", note


def _check_video_ref_map(prompt: str, task: dict, spine: list,
                         aux: list, refs: list) -> None:
    """视频提示词里声明的 `Image N = ID`，每一个都要真的有图会上传。

    出片这一层原来只查一个方向（骨架多张、映射少了 → 提醒）。反方向
    —— 映射比上传多 —— 一个字不说，而那正是装配层悄悄挑掉补图之后
    的长相。两条路对不上时**硬停**，和出图那边的 check_image_map 同一条
    口径：已经确定是错的，出片只会浪费钱。

    认得出「会上传」的依据有三样：
      · 补图的 asset_id（reference_images 里的，精确匹配）
      · 骨架 Sheet：提示词里写 `SBPKG_段号_SHEET_X`，文件基名是
        `项目码_段号_SHEET_X` —— 前缀不同、尾巴相同，按 sheet_id 认
        （一个段内 sheet_id 唯一）
      · no_image_refs 里按 skill 判了不出图的那几张 —— 编号占位是
        设计如此（同出图那边 check_image_map 的口径）
    """
    mapped = _IMAGE_MAP.findall(prompt or "")
    if not mapped:
        return                      # V6.1 不写映射；没有映射归上面那道提醒管
    sent_aux = {str(r.get("asset_id") or "") for r in aux or []}
    skipped = {str(r.get("asset_id") or "")
               for r in (task.get("no_image_refs") or [])
               if isinstance(r, dict)}
    stems = {os.path.splitext(os.path.basename(s))[0] for s in spine or []}
    sheet_ids = [str(s.get("sheet_id") or s.get("asset_id") or s.get("key") or "")
                 for s in primary_refs(task)]

    def _sent(aid: str) -> bool:
        if aid in sent_aux or aid in skipped:
            return True
        if any(stem == aid or (len(aid) > 6 and stem.endswith(aid))
               or aid.endswith(stem) for stem in stems if stem):
            return True
        return any(sid and len(sid) >= 5 and aid.endswith(sid)
                   for sid in sheet_ids)

    ghost = [f"Image {n} = {aid}" for n, aid in mapped if not _sent(aid)]
    if not ghost:
        return
    if uses_handoff(task):
        raise ApiError(
            f"{task.get('key') or '这一段'} 的视频提示词引用了未上传的参考图："
            f"{'、'.join(ghost[:6])}。实际会上传 {len(refs)} 张。"
            "请在任务明细中核对交接板区域图和资产参考图，使 Image 编号与上传顺序一致；"
            "材料导入的项目修正引用后重新导入。", kind=TASK_FATAL,
            err_code="invalid_prompt")
    raise RuntimeError(
        f"{task.get('key') or '这一段'} 的视频提示词声明的参考图没有全部上传："
        f"{len(mapped)} 个编号里有 {len(ghost)} 个指不到任何会上传的图 —— "
        f"{'、'.join(ghost[:6])}{'…' if len(ghost) > 6 else ''}。"
        f"这一段实际只会传 {len(refs)} 张。"
        f"多半是第十三环节把装配层会挑掉的东西写进了 reference_order"
        f"（资产表里认不出的 ID、故事板没有的 Sheet），"
        f"也可能是故事板那一环这一段没出够张数。"
        f"模型收到的图比声明少，编号从缺的那张起整体错位 —— "
        f"片子出来看着正常，参考全是错的，所以这里停下。"
        f"去重跑第十三环节这一段（reference_order 只写真实存在的图），"
        f"缺故事板就先把这一段的 Sheet 数补对。")


def _ratio_warn(pj: Project, path: str, want: str, stage: str, key: str,
                provider_cfg: dict, model: str, media: str,
                task_size: str = ""):
    """出完东西量一下真实尺寸，比例不对就挂一条提醒。

    这类问题接口不会报错——200、文件也正常下载，只是画面躺倒了。
    不主动量，就得等人工验收才发现，那时候钱早花完了。
    量不到（缺 ffprobe、格式不认识）就当没这回事，不能反过来卡住主流程。
    """
    try:
        bad = probe.check(path, want, kind=media)
    except Exception:                                  # noqa: BLE001
        return None
    if not bad:
        return None
    flip = ("你要的是竖屏，出来的是横屏。"
            if bad["portrait_wanted"] and not bad["portrait_got"] else
            "你要的是横屏，出来的是竖屏。"
            if not bad["portrait_wanted"] and bad["portrait_got"] else "")
    pj.log_event({"stage": stage, "id": key, "result": "ratio_mismatch", **bad})
    return diagnose.warn(
        "WRONG_RATIO",
        f"请求发的是 {bad['want']}，回来的是 {bad['got']}"
        f"（约 {bad['got_ratio']}）。{flip}",
        stage=stage, target=key, provider=provider_cfg.get("provider", ""), model=model,
        # 「要的是 X」原来没说清 X 是谁给的。任务里烧的是装配时的值，而这一次
        # 的请求可能被生产页那一行或一键跑到底的覆盖改过 —— 不说清的话，人对着
        # 「参数 9:16 / 要的是 16:9」会以为程序自相矛盾，然后去查生产链。
        extra_fix=[
            f"这一次请求发的是 {bad['want']}；任务里烧的是 "
            f"{task_size or '（没写）'}"
            + ("　—— 两个不一样，就是被「生产」页那一行或「一键跑到底」的"
               "覆盖改过了；那两处不选具体值就不会覆盖"
               if task_size and task_size != bad["want"] else ""),
            "请求里确实带了这个值（各家字段名不同，程序按各家规范转过）——"
            "回来的不对就是这家/这个模型没听，换个模型或换一家",
            f"这个文件在：{pj.rel(path)}"])


def _lazy_llm(llm_factory: Optional[Callable]) -> Callable:
    """分析引擎按需构造一次，之后共用。

    不能在建 worker 的时候就造：整批图一次都没被拒的话（绝大多数时候），
    造它纯属白连一次；而密钥没配的项目会因此在出图这一步报「缺 llm_api_key」——
    出图跟分析引擎本来没关系，那个报错完全指错方向。
    """
    box: dict = {}

    def get():
        if not llm_factory:
            return None
        if "llm" not in box:
            try:
                box["llm"] = llm_factory()
            except Exception:                               # noqa: BLE001
                box["llm"] = None       # 造不出来就是没有，照常报原来的错
        return box["llm"]

    return get


def _fit_size(provider_cfg: dict, model: str, media: str,
              want, log: Callable = print):
    """把要的尺寸换成**这一家吃得下**的写法。换不过来就抛，让人去改配置。

    用户原话（2026-08-21）：「尺寸应该按照服务商的 api 规范去转换成他能吃的值
    确保尺寸正确」。

    起因：实跑里 7 张资产图请求 `16:9`、回来的是 `1024x1536`、`1086x1448`、
    `1254x1254` —— 三个人物出成竖图、两个场景出成方图。各家的写法根本不是
    一套（像素 / 比例 / 1K-4K 档位），同一个值换一家就可能不合法，
    而**不合法的后果不是报错**：多数家自己挑一个默认值出图，
    图出来了、尺寸不是你要的、任务标 ok。

    拿不到这一家的清单时**原样发**，不自己发明 —— 清单是服务商自己声明的，
    没声明就说明我们不知道它收什么，猜一个只会换一种错法。
    """
    if provider_cfg.get("agent_mode"):
        return want  # Agent 队列已按当前模型能力校验，不能再按旧静态列表挑近似比例。
    from . import providers as _P
    from . import sizes as _sz
    try:
        cls = _P.REGISTRY.get(_P.resolve_id(provider_cfg.get("provider") or ""))
        cap = (cls().capabilities() if cls else {}) or {}
        blk = cap.get(media) or {}
        blk = dict(blk, **blk.get('model_options', {}).get(model, {}))
        if media == 'image' and blk.get('legacy_resolution_sizes') and str(want).upper() in blk.get('resolutions', []):
            return want  # 老香蕉任务把档位存在 size；适配器仍识别，不猜成方图。
        if media == 'image' and blk.get('allow_custom_size') and re.fullmatch(r'[1-9]\d{1,4}x[1-9]\d{1,4}', str(want or '')):
            return want
        supported = blk.get("sizes" if media == "image" else "ratios") or []
    except Exception:                                       # noqa: BLE001
        supported = []
    val, note = _sz.resolve(want, supported)
    if val is None:
        raise RuntimeError(note)
    if note and log:
        log(f"⚠️ 尺寸换了：{note}")
    return val


def _soften_rounds(provider_cfg: dict) -> int:
    """改写总轮数。0 = 关掉。设置页的「被审核拒绝后改写重试」。

    每一级先试满三轮才降下一级（soften.ATTEMPTS_PER_TIER），所以默认
    12 = 四级阶梯 × 3。服务商配置里单独写了就按它的（某一家审得特别严
    时可以单独调），否则用全局默认。
    """
    v = provider_cfg.get("soften_rounds")
    if v in (None, ""):
        v = (provider_cfg.get("defaults") or {}).get(
            "soften_rounds", soften.DEFAULT_ROUNDS)
    return soften.clamp_rounds(v)


def _who_line(provider_cfg: dict, model: str) -> str:
    """这一次用的是哪家、哪个模型、**哪一把 Key**。

    分组必须写出来：有几家的行为是按分组不一样的（超模的 1K/4K、
    坤鸡的令牌分组），而排查时第一句问的就是「那次是哪个分组」。
    以前日志里只有模型名 —— 那个问题谁都答不上来。
    """
    bits = [str(provider_cfg.get("provider") or "?"), str(model or "?")]
    slot = str(provider_cfg.get("key_slot_label") or "")
    if slot and slot not in ("图片", "视频"):
        bits.append(f"用「{slot} Key」")
    return " / ".join(bits)


def _account_pool_id(cfg):
    usage = cfg.get('_usage') or {}
    return cfg['provider'] + (':' + usage['key_hash'] if usage.get('key_id') else '')


def _resume_pending(pj, task, provider_cfg, prov, kind, log, cancel, interval, timeout):
    """已提交的 ID 优先于新材料；这里只取回，不上传、不校验新的生成参数。"""
    rec = submitted.load(pj.root, task["output"])
    if not rec:
        if task.get("resume_only"):
            raise ApiError("原任务记录已变化，请重新查看生产计划后再开始，不会在取回批次里新建任务。",
                           kind=TASK_FATAL, err_code="submitted_pending")
        return None
    if rec.get("provider") != provider_cfg["provider"]:
        raise ApiError(f"任务 {rec['task_id']} 已提交给「{rec.get('provider')}」，"
                       "请切回该服务商取回结果，或手动放弃旧任务后重新生成。原任务已保留。",
                       kind=TASK_FATAL, err_code="submitted_pending")
    out = pj.p(*task["output"].split("/"))
    meta = {k: v for k, v in rec.items() if k not in ("output", "key", "task_id", "resume", "submitted_at")}
    old_usage, now_usage = rec.get('_usage') or {}, provider_cfg.get('_usage') or {}
    if old_usage.get('key_hash') and now_usage.get('key_hash') != old_usage['key_hash']:
        raise ApiError('原任务的服务商凭据已变更，请恢复原 Key 后取回；原任务 ID 已保留，不会重新生成',
                       kind=TASK_FATAL, err_code='submitted_pending')
    meta.update(_usage=now_usage, _usage_kind='video' if kind == 'video' else 'image')

    def retrieve(use):
        return _deliver(pj, task, out, use, rec, meta=meta, run=None, log=log,
                        cancel=cancel, interval=interval, timeout=timeout)

    if rec.get("account"):
        pool = accounts.pool(_account_pool_id(provider_cfg))
        if pool is None or rec["account"] not in pool.labels():
            raise ApiError(f"任务 {rec['task_id']} 的原账号「{rec['account']}」不可用。"
                           "请恢复原账号后取回，或手动放弃旧任务；不会换账号重新提交。",
                           kind=TASK_FATAL, err_code="submitted_pending")
        with pool.slot(log=log, cancel=cancel, prefer=rec["account"]) as acct:
            mine = build_provider(rec["provider"], acct.api_key,
                                  provider_cfg.get("base_url", ""), provider_cfg.get("proxy", ""))
            got = retrieve(mine)
            accounts.bump(rec["provider"], acct.label)
    else:
        got = retrieve(prov)
    # 不把当前材料的时长、比例或参考图记成旧任务的生成参数。
    pj.upsert_registry(kind, {"id": task["key"], "file_ref": task["output"],
                              "status": "generated", **got})
    pj.log_event({"stage": kind, "id": task["key"], "result": "ok", **got})
    ledger.record(pj.root, kind="video" if kind == "video" else "image", stage=kind,
                  target=task["key"], episode=task.get("episode", ""), provider=rec.get("provider", ""),
                  model=rec.get("model", ""), account=rec.get("account", ""), count=1, resumed=True)
    return {"output": task["output"], "resumed": True}


from .cloud_diagnostics import provider_call


@provider_call
@cloud_usage.tracked
def _deliver(pj: Project, task: dict, out: str, prov, rec: Optional[dict], *, meta: dict,
             run: Callable, log: Callable, cancel: Callable, interval: int, timeout: int) -> dict:
    """生成或续查；明确失败解除 ID，但本批不重提；取回异常保留 ID。"""
    with submitted.tracking(pj.root, task["output"], key=task["key"], **meta):
        try:
            if rec:
                log(f"这一段上次已提交任务 {rec['task_id']}（{rec.get('submitted_at', '')}），"
                    f"结果还没取回 —— 继续查询这个任务，不重新提交")
                if rec.get('resume', {}).get('relay_job'):
                    from .provider_relay import retrieve
                    got = retrieve(rec['resume']['owner'], rec['task_id'], out, cancel, interval, timeout, log)
                else:
                    got = prov.resume(rec, out, log=log, cancel=cancel,
                                      poll_interval=interval, poll_timeout=timeout)
            else:
                got = run()
            if not probe.have_output(out):
                raise ApiError("服务商返回后成品未通过文件检查，继续保留任务 ID",
                               kind=TASK_FATAL, err_code="submitted_pending")
        except Exception as exc:
            pending = submitted.load(pj.root, task["output"])
            if pending:
                # 404/查询错误也可能带 task_finished，不能把“查不到”当作
                # 生成失败。只接受轮询明确返回失败状态的专用标记。
                if getattr(exc, "provider_task_failed", False):
                    submitted.clear(pj.root, task["output"])
                    raise ApiError(f"服务商已明确返回任务 {pending['task_id']} 失败：{exc}。"
                                   "旧任务 ID 已解除；本次不再重试，下次开始生产将按最新参数提交新任务。",
                                   kind=TASK_FATAL, err_code="provider_task_failed") from exc
                raise ApiError(f"任务 {pending['task_id']} 取回未成功：{exc}。"
                               "原任务 ID 已保留，不会重新提交；需要重新生成时请先手动放弃任务。",
                               kind=TASK_FATAL, err_code="submitted_pending") from exc
            raise
    if meta.get("handoff_source"):
        got = dict(got, handoff_source=meta["handoff_source"])
    submitted.clear(pj.root, task["output"])
    return got


def make_image_worker(pj: Project, provider_cfg: dict, kind: str,
                      llm_factory: Optional[Callable] = None) -> Callable:
    """kind: asset | storyboard。返回 worker(task, log, cancel)。

    `llm_factory` 给了的话，被审核拒绝时会把提示词交给分析引擎改写再重发
    （见 soften.py）。不给就是关掉这个功能，按原来的方式直接失败。
    """
    if '_key_candidates' in provider_cfg:
        from .key_routing import worker as key_worker
        return key_worker(pj, provider_cfg, lambda c: make_image_worker(pj, c, kind, llm_factory))
    prov = build_provider(provider_cfg["provider"], provider_cfg["api_key"],
                          provider_cfg.get("base_url", ""), provider_cfg.get("proxy", ""))
    model = provider_cfg.get("model", "")
    interval, timeout = _poll_of(prov, provider_cfg, "image", 5, 900)
    ref_side, ref_fmt = _ref_rules(provider_cfg, "image")
    to_ref = make_ref_resolver(pj, prov, provider_cfg, model, ref_side, media="image", ref_fmt=ref_fmt)
    _llm = _lazy_llm(llm_factory)
    # Agent 工作台里 LLM 只做这一件事：被审核拒绝后改写提示词再重发。轮数给 0 就直接出图。
    generate = ((lambda gen, prompt, **kw: gen(prompt))
                if provider_cfg.get("agent_mode") and not _soften_rounds(provider_cfg)
                else soften.run_with_softening)

    def worker(task: dict, log: Callable, cancel: Callable) -> dict:
        out = pj.p(*task["output"].split("/"))
        if not probe.have_output(out):
            restored = _resume_pending(pj, task, provider_cfg, prov, kind, log, cancel, interval, timeout)
            if restored is not None:
                return restored
        want = _fit_size(provider_cfg, model, "image",
                         (task.get("params") or {}).get("size", "1024x1536"), log)
        if probe.have_output(out):
            submitted.clear(pj.root, task["output"])
            # 跳过也要重新量一遍：不然「比例不对」的提醒会被这次跳过悄悄清掉，
            # 而文件其实还是那个躺倒的文件。以磁盘上的东西为准。
            return {"skipped": True, "msg": "已经有了，跳过（做出来的就不再动）",
                    "warn": _ratio_warn(pj, out, want, kind, task["key"],
                                        provider_cfg, model, "image",
                                        str((task.get("params") or {})
                                            .get("size") or ""))}
        prompt = read_text(pj.p(*task["prompt_ref"].split("/")))
        want_refs = sorted(task.get("reference_images", []),
                           key=lambda x: x.get("image_n", 0))
        # 先把整批都点一遍再动手解析。一是别为注定失败的任务白传几 MB 上对象存储，
        # 二是要一次说清缺哪几张，而不是缺一张报一张。
        srcs = [(r, r.get("url") or r.get("file_ref") or "") for r in want_refs]
        missing = [r.get("asset_id") or f"第{r.get('image_n', '?')}张"
                   for r, s in srcs if not s]
        if missing:
            # 声明了要这张参考图，却指不到任何文件。以前是 `if src` 跳过 ——
            # 于是「声明 1 张、一张没传」照样出图，出来的脸不是本人，任务还标 ok。
            # 这类静默降级只能靠肉眼在几百张里发现，是最坏的一类错。
            raise RuntimeError(
                f"参考图指不到文件：{'、'.join(missing)}。"
                f"声明了 {len(want_refs)} 张，只解析出 {len(want_refs) - len(missing)} 张 —— "
                f"少一张就出图，脸和场景都会跑掉，所以这里停下。"
                f"多半是环节8 把不存在的东西写进了参考图顺序"
                f"（比如把本段故事板自己写进去），去「任务明细」看这一条的参考图那栏。")
        # 两道校验顺序不能反：编号对不上时六字段校验会因为找不到槽位而漏报，
        # 报「身份映射不全」也会盖住真正的问题（编号错位）。
        who, ref = task["key"], task.get("prompt_ref") or ""
        # 先把能自动纠正的编号错位改掉（以上传列表为准），再校验。
        # 改过的要说出来并且入账 —— 不然排查的人对着提示词文件找错位，
        # 而实际出图用的正文和文件已经不一样了。
        prompt, map_fixes = _auto_fix_image_map(prompt, want_refs)
        if map_fixes:
            msg = (f"{who} 的提示词里参考图编号错位，已按实际上传顺序自动纠正："
                   + "；".join(map_fixes)
                   + f"。出图用的是纠正后的正文；文件本体没动，重跑会再纠一遍。")
            log(f"⚠️ {msg}")
            diagnose.record(pj.root, diagnose.warn(
                "IMAGE_MAP_AUTOFIX", msg, stage=kind, target=task["key"],
                extra_fix=[f"提示词文件在：{ref}（文件里仍是错位的写法）"]))
        for bad_map, map_warn in (check_image_map(prompt, want_refs, who, ref,
                                                  task.get("no_image_refs")),
                                  check_identity_map(prompt, want_refs, who, ref)):
            if bad_map:
                raise RuntimeError(bad_map)
            if map_warn:
                log(f"⚠️ {map_warn}")
        from .single_handoff import freeze_source
        srcs, source_meta = freeze_source(pj, task, srcs, log)
        resolution = (task.get("params") or {}).get("resolution", "")
        ident = submitted.identity(prompt=prompt, refs=[s for _, s in srcs], size=want,
                                   resolution=resolution, provider=provider_cfg["provider"], model=model)
        rec = submitted.load(pj.root, task["output"])
        refs = [] if rec else [to_ref(s, log, cancel) for _, s in srcs]
        log(f"{_who_line(provider_cfg, model)}　参考图×{len(srcs)}")
        meta = _deliver(
            pj, task, out, prov, rec, log=log, cancel=cancel, interval=interval, timeout=timeout,
            meta={"provider": provider_cfg["provider"], "model": model, "identity": ident,
                  '_usage': provider_cfg.get('_usage', {}), '_usage_kind': 'image', **source_meta},
            run=lambda: generate(
                lambda p: submitted.new_attempt() or prov.generate_image(
                    ImageTask(prompt=p, refs=refs, size=want, model=model,
                              extra={"resolution": resolution,
                                     "ratio": (task.get('params') or {}).get('ratio', ''),
                                     "series": (task.get('params') or {}).get('series', '')}),
                    out, log=log, cancel=cancel,
                    poll_interval=interval, poll_timeout=timeout),
                prompt, pj=pj, llm=_llm(), kind=kind, key=task["key"],
                rounds=_soften_rounds(provider_cfg), log=log))
        # **记下本次实际请求的尺寸。** 面板上「参数」显示的是 tasks.json 里
        # 装配时烧进去的值，而实际请求可能被「生产页那一行」或「一键跑到底」
        # 的覆盖改过 —— 两个数并排出现（参数 9:16 / 要的是 16:9）看着像程序
        # 自相矛盾，人会去查生产链，而真正该看的是「谁覆盖了它」。
        pj.upsert_registry(kind, {"id": task["key"], "file_ref": task["output"],
                                  "status": "generated",
                                  "requested_size": want, **meta})
        pj.log_event({"stage": kind, "id": task["key"], "result": "ok", **meta})
        # 记一次出图。出图出片是按次计费的，钱主要花在这里，必须入账。
        ledger.record(pj.root, kind="image", stage=kind, target=task["key"],
                      episode=task.get("episode", ""),
                      provider=meta.get("provider", provider_cfg.get("provider", "")),
                      model=meta.get("model", model), count=1, size=want)
        return {"output": task["output"],
                "warn": _ratio_warn(pj, out, want, kind, task["key"],
                                    provider_cfg, model, "image",
                                    str((task.get("params") or {})
                                        .get("size") or ""))}

    return worker


def _poll_of(prov, provider_cfg: dict, kind: str,
             fb_interval: int, fb_timeout: int) -> tuple:
    """(间隔, 总墙)。优先级：**配置 > 服务商声明 > 这一类的兜底**。

    加这一层的原因：各家合理的墙差一个数量级。HVTALD 的判定就是「outs/ 里
    有没有出现成片」，固定 15 秒的活几分钟就该落盘，等 40 分钟只是把「任务
    异常」拖成「任务异常，但你晚 35 分钟才知道」；而别家排队几十分钟是常态，
    墙短了会把**快出来的片子判成失败** —— 钱照花、东西没拿到。
    一个数管所有家，两头都得罪。

    配置仍然最高：页面上那两格改了就该生效，服务商声明只是**没填时**的默认。
    """
    d = getattr(prov, "poll_defaults", None) or {}
    i = provider_cfg.get("poll_interval")
    w = provider_cfg.get("poll_timeout")
    return (int(i if i else d.get("interval") or fb_interval),
            int(w if w else d.get("timeout") or fb_timeout))


def make_video_worker(pj: Project, provider_cfg: dict,
                      llm_factory: Optional[Callable] = None) -> Callable:
    if '_key_candidates' in provider_cfg:
        from .key_routing import worker as key_worker
        return key_worker(pj, provider_cfg, lambda c: make_video_worker(pj, c, llm_factory))
    prov = build_provider(provider_cfg["provider"], provider_cfg["api_key"],
                          provider_cfg.get("base_url", ""), provider_cfg.get("proxy", ""))
    model = provider_cfg.get("model", "")
    interval, timeout = _poll_of(prov, provider_cfg, "video", 10, 2400)
    ref_side, ref_fmt = _ref_rules(provider_cfg, "video")
    to_ref = make_ref_resolver(pj, prov, provider_cfg, model, ref_side, media="video", ref_fmt=ref_fmt)
    _llm = _lazy_llm(llm_factory)
    # Agent 工作台里 LLM 只做这一件事：被审核拒绝后改写提示词再重发。轮数给 0 就直接出图。
    generate = ((lambda gen, prompt, **kw: gen(prompt))
                if provider_cfg.get("agent_mode") and not _soften_rounds(provider_cfg)
                else soften.run_with_softening)
    # 按账号计费、一个账号只能同时跑一条的家（HVTALD）：按账号排队。
    # 声明在服务商自己身上，这里只问一句。别家 pool 是 None，走老路。
    pid = provider_cfg["provider"]
    n_acct = (accounts.configure(_account_pool_id(provider_cfg), provider_cfg["api_key"])
              if getattr(prov, "per_account_serial", False) else 0)
    pool = accounts.pool(_account_pool_id(provider_cfg)) if n_acct else None
    if n_acct:
        # **把并发闸门的上限压到账号数。**
        #
        # 不压的话，等空账号这件事发生在 `with GATE.slot(provider)` **里面** ——
        # 一个账号 + 并发 10 = 9 条任务占着全局槽位干等，而全局默认只有 8 个槽，
        # 别家的出图会被这 9 条堵死。
        #
        # 压到账号数之后，多出来的任务卡在闸门外，进来的每一条都能立刻
        # 拿到一个空账号。池子里的排队只剩下「换家补跑时账号数变了」这种边角。
        from .executor import GATE
        GATE.set_provider_limit(pid, n_acct)

    def worker(task: dict, log: Callable, cancel: Callable) -> dict:
        out = pj.p(*task["output"].split("/"))
        if not probe.have_output(out):
            restored = _resume_pending(pj, task, provider_cfg, prov, "video", log, cancel, interval, timeout)
            if restored is not None:
                return restored
        p = task.get("params") or {}
        want = _fit_size(provider_cfg, model, "video",
                         p.get("ratio", "9:16"), log)
        if probe.have_output(out):
            submitted.clear(pj.root, task["output"])
            # 同上：跳过时也重新量，别把「比例不对」的提醒清没了
            return {"skipped": True, "msg": "已经有了，跳过",
                    "warn": _ratio_warn(pj, out, want, "video", task["key"],
                                        provider_cfg, model, "video",
                                        str(p.get("ratio") or ""))}
        # v7 的交接板按需，允许一张都没有；字段存在时绝不回退到旧故事板。
        # 老任务没有 handoff_refs，仍按它原有的故事板要求校验。
        handoff = uses_handoff(task)
        main_refs = primary_refs(task)
        spine = [ref_file(r) for r in main_refs]
        # **不能用 isfile。** 0 字节和下了一半的文件都是「文件存在」，
        # 而出片是最贵的一步：拿一张空图当参考发出去，模型等于没有参考，
        # 出来的人不是本人 —— 任务还标 ok。配了对象存储的话更彻底：
        # 那个 0 字节文件会被原样传上去再给服务商，连解码失败都不会有。
        bad = [s for s in spine
               if not s or not (s.startswith("http")
                       or probe.have_output(pj.p(*s.split("/"))))]
        if handoff and bad:
            missing = [str(r.get("sheet_id") or r.get("asset_id") or r.get("key")
                           or ref_file(r) or "未指定文件的引用")
                       for r in main_refs if ref_file(r) in bad]
            raise ApiError("交接板区域参考图不存在或者是空文件："
                           + "、".join(missing)
                           + "。请在生产页补齐这些区域图；区域图依赖的整板也需先完成。",
                           kind=TASK_FATAL, err_code="reference_missing")
        if not handoff and (bad or not spine):
            raise RuntimeError(
                f"固定故事板不存在或者是个空文件，出不了片："
                f"{'、'.join(bad) or '这一段一张故事板都没有'}。"
                f"这一段的骨架应该有 {len(spine)} 张，缺 {len(bad) or len(spine)} 张 —— "
                f"先把环节9（故事板生产）这一段跑出来。"
                f"V6.2 要求整条时间骨架都在：缺中间那几张的话，"
                f"模型不知道这一段先发生什么后发生什么，出来的画面和剧情没有关系。")
        prompt = read_text(pj.p(*task["prompt_ref"].split("/")))
        # **提示词里的映射要覆盖整条骨架。**
        #
        # 出图那一层一直有这道校验，出片这一层以前没有 —— 而 V6.2 之后
        # 一段有 1..N 张有序故事板，正文只映射了第一张的话，模型收到 N 张
        # 没有标签的图、只知道其中一张是谁。**它不会报错**，只会把后段的
        # 画面当成前段用，出来的片子时间顺序是乱的。
        #
        # 只提醒不硬停：出片是最贵的一步，为一句措辞把整段拦住不值得 ——
        # 而这条提醒足够让人看出该回去改哪个环节。
        if not handoff and len(spine) > 1:
            mapped = {a for _, a in _IMAGE_MAP.findall(prompt or "")}
            miss = [os.path.splitext(os.path.basename(s))[0]
                    for s in spine
                    if not any(os.path.splitext(os.path.basename(s))[0].endswith(m)
                               or m.endswith(os.path.splitext(os.path.basename(s))[0])
                               for m in mapped)]
            if miss:
                log(f"⚠️ 这一段的故事板骨架有 {len(spine)} 张，但提示词里只映射了 "
                    f"{len(mapped)} 张 —— 没提到的：{'、'.join(miss[:4])}。"
                    f"模型收到的是几张没有标签的图，只知道其中一张是谁，"
                    f"会把后段当前段用（不报错，出来的片子时间顺序是乱的）。"
                    f"去重跑第十三环节，或者在「任务明细」里把缺的那几行补上 —— "
                    f"`Image N = SBPKG_..._SHEET_B`，顺序和上面传的一致。")
        task = video_inputs.overlay(pj, audio_refs.overlay(pj, task))
        videos = video_inputs.urls(task)
        from .model_catalog import effective_video_options
        video_cap = task.get('_video_capability') or {}
        if videos and not video_cap:
            block = prov.capabilities().get('video', {})
            video_cap = effective_video_options(block, model)
        try:
            video_inputs.validate(task, video_cap)
        except ValueError as exc:
            raise ApiError(str(exc), kind=TASK_FATAL) from exc
        audios = []
        if audio_refs.refs(task):
            audio_cap = task.get('_audio_capability')
            if audio_cap is None:
                video_cap = prov.capabilities().get('video', {})
                audio_cap = effective_video_options(video_cap, model)
            try:
                audio_refs.validate(pj, task, audio_cap, provider_cfg.get('upload') or {})
            except ValueError as exc:
                raise ApiError(str(exc), kind=TASK_FATAL) from exc
            audios = audio_refs.resolve(pj, task, provider_cfg.get('upload') or {}, log)
        refs = [to_ref(s, log, cancel) for s in spine]
        # **骨架之后是补图。以前这几张压根没被上传过。**
        #
        # 出片这一层只读 `aux_reference`，而那个字段只有 V6.1 会设
        # （stages.py 里从 `aux_reference_asset_id` 来）。电影级把补图放在
        # `reference_images`（n13 的 reference_order 里骨架之后那几条，
        # 每一条还带着「这一张解决哪项骨架给不了的权威缺口」的论证）——
        # 没有一处读它。
        #
        # 后果不是报错：提示词里写着 `Image 3 = LK002 当前造型`，
        # 实际只传了骨架那两张 —— 编号整体错位，模型把补图的说明套在
        # 骨架第二张上。**画面出得来，用的是错的参考。**
        aux = sorted((task.get("reference_images") or []),
                     key=lambda r: r.get("image_n") or 0)
        # **同一个文件不许传两次。** 装配那一层已经按骨架去过重，这里再兜一道：
        # n13 的 `reference_order` 是整条上传顺序（骨架排在前面），任何一处
        # 漏剔就会把骨架再传一遍 —— 而 `image_n` 是按上传顺序算的，
        # 于是后面每一条描述都套到别的图上。**画面出得来，参考全是错的。**
        # 2026-08-26 实遇：面板上「参 0/18」，9 张骨架 + 9 张重复。
        seen = {s for s in spine if s}
        dup = 0
        for r in aux:
            f = str(r.get("url") or r.get("file_ref") or "")
            if not f:
                if handoff:
                    raise ApiError(f"参考图指不到文件：{r.get('asset_id') or '未命名参考图'}。"
                                   "请核对材料引用并重新导入，不能遗漏已声明的参考图出片。",
                                   kind=TASK_FATAL, err_code="reference_missing")
                continue
            if f in seen:
                dup += 1
                continue
            seen.add(f)
            refs.append(to_ref(f, log, cancel))
        if dup:
            log(f"⚠️ 补图里有 {dup} 张重复参考，已去重 —— "
                f"同一张传两次会让后面每张图的编号整体错位（画面出得来、"
                f"参考全是错的）。请核对任务材料中的参考图清单。")
        # V6.1 的老字段照旧认 —— **但只在没有 reference_images 的时候。**
        #
        # 通用版的视频补图从「一个」改成「一组」之后，两个字段都会有值：
        # `reference_images` 是整组，`aux_reference` 是其中第一张（留着给
        # 产物页和排错工具显示）。两个都传的话第一张补图**被上传两次** ——
        # 而 image_n 是按上传顺序算的，于是它后面每一张的编号整体错位，
        # 提示词里每条描述都套到别的图上。**画面出得来，参考全是错的。**
        if task.get("aux_reference") and not aux:
            refs.append(to_ref(task["aux_reference"], log, cancel))
        # ---- 声明的映射 ↔ 实际要上传的清单，两头对账 ----
        #
        # 用户实遇（成片跑完了才发现）：提示词里 Image 1..5 映射了 5 张，
        # 实际只传了 1 张 —— 装配层把资产表认不出的补图 ID 悄悄挑掉了
        # （run_v34 装配视频任务时按 amap 过滤 reference_order），而上面
        # 那道「骨架多张、映射少了」的提醒只查一个方向，反方向一个字不说。
        # 后果不是报错：模型收到的图比声明少，编号从缺的那张开始整体
        # 错位，每条描述都套到别的图上 —— 片子出来看着正常，参考全是错的。
        # V6.1 不受影响：它的视频提示词不写 `Image N = 英文ID` 映射。
        _check_video_ref_map(prompt, task, spine, aux, refs)
        main_label = "交接板区域图" if handoff else "故事板骨架"
        log(f"{_who_line(provider_cfg, model)}　{p.get('duration', 15)}s {want} "
            f"{main_label}×{len(spine)} 补图×{len(refs) - len(spine)} "
            f"参考图共×{len(refs)}")

        def _go(use, pr):
            submitted.new_attempt()
            return use.generate_video(
                VideoTask(prompt=pr, refs=refs, duration=int(p.get("duration", 15)),
                          ratio=want, model=model,
                          resolution=p.get("resolution") or provider_cfg.get("resolution", ""),
                          extra={**({"audio_refs": audios} if audios else {}),
                                 **({"video_refs": videos} if videos else {})}),
                out, log=log, cancel=cancel,
                poll_interval=interval, poll_timeout=timeout)

        resolution = p.get("resolution") or provider_cfg.get("resolution", "")
        ident = submitted.identity(
            prompt=prompt, spine=spine, aux=[str(r.get("url") or r.get("file_ref") or "") for r in aux],
            aux_reference=task.get("aux_reference") or "", duration=int(p.get("duration", 15)),
            ratio=want, resolution=resolution, provider=pid, model=model,
            audio_refs=audio_refs.refs(task), video_refs=videos)
        rec = submitted.load(pj.root, task["output"])
        if rec and pool is not None and rec.get("account") not in pool.labels():
            raise ApiError(f"原任务 {rec['task_id']} 的账号不可用，请恢复原账号或手动放弃任务。",
                           kind=TASK_FATAL, err_code="submitted_pending")
        track = {"provider": pid, "model": model, "identity": ident,
                 '_usage': provider_cfg.get('_usage', {}), '_usage_kind': 'video', '_usage_seconds': int(p.get('duration', 15))}

        acct_label = ""
        if pool is None:
            meta = _deliver(
                pj, task, out, prov, rec, meta=track, log=log, cancel=cancel,
                interval=interval, timeout=timeout,
                run=lambda: generate(
                    lambda pr: _go(prov, pr),
                    prompt, pj=pj, llm=_llm(), kind="video", key=task["key"],
                    rounds=_soften_rounds(provider_cfg), log=log))
        else:
            # 占一个空账号，占着期间这个账号不会被别的任务用。
            # **每个账号一个独立的 provider 实例** —— 改共享那个的凭据
            # 是竞态：两条并发任务会互相把对方的账号改掉，
            # 于是两条都打到同一个账号上，而这正是要防的事。
            # 续查必须回到提交时那个账号：结果只在那个账号名下。
            with pool.slot(log=log, cancel=cancel, prefer=(rec or {}).get("account")) as acct:
                acct_label = acct.label
                mine = build_provider(pid, acct.api_key,
                                      provider_cfg.get("base_url", ""),
                                      provider_cfg.get("proxy", ""))
                meta = _deliver(
                    pj, task, out, mine, rec, meta=dict(track, account=acct.label), log=log,
                    cancel=cancel, interval=interval, timeout=timeout,
                    run=lambda: generate(
                        lambda pr: _go(mine, pr),
                        prompt, pj=pj, llm=_llm(), kind="video", key=task["key"],
                        rounds=_soften_rounds(provider_cfg), log=log))
                # 做成了才记 —— 计数是「这个账号今天做出了多少条」，
                # 不是「试了多少次」。失败的那次没扣次数也不该占计数。
                accounts.bump(pid, acct.label)
        if acct_label:
            meta = dict(meta or {})
            meta["account"] = acct_label
        pj.upsert_registry("video", {"id": task["key"], "file_ref": task["output"],
                                     # 整条骨架都入台账 —— 事后要能查出这一段
                                     # 是拿哪几张、按什么顺序做出来的。
                                     **({"handoff_refs": main_refs} if handoff else
                                        {"storyboard_ref": spine[0],
                                         "storyboard_spine": list(spine)}),
                                     "status": "generated", **meta})
        pj.log_event({"stage": "video", "id": task["key"], "result": "ok", **meta})
        # 出片是最贵的一步，必须入账。带上时长——按秒计价的家要用
        ledger.record(pj.root, kind="video", stage="video", target=task["key"],
                      episode=task.get("episode", ""),
                      provider=meta.get("provider", provider_cfg.get("provider", "")),
                      model=meta.get("model", model), count=1,
                      # 按账号计费的家：这一条是哪个账号出的钱，账本里要有。
                      # 没有的话「这个月哪个账号花了多少」只能靠猜。
                      account=acct_label,
                      duration=int(p.get("duration", 15)), ratio=want)
        return {"output": task["output"],
                "warn": _ratio_warn(pj, out, want, "video", task["key"],
                                    provider_cfg, model, "video",
                                    str(p.get("ratio") or ""))}

    return worker
