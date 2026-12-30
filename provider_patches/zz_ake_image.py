# -*- coding: utf-8 -*-
"""阿珂 snumom.com 图片与统一视频 API。

当前目录 https://snumom.com/api/pricing，统一接口见 /docs/wan-3.0.html。
新型号通过 /v1/images 或 /v1/videos 创建和查询；保留已接入旧型号的请求格式。
"""

from __future__ import annotations

import base64
from copy import copy
import io
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import requests

from core import submitted
from core.apiutil import DONE_STATES, extract_status, ApiError, extract_image_items, extract_task_id, extract_video_url
from core.providers.base import ImageTask, Provider, VideoTask

PATCH_VERSION = "20261223.1"
# https://snumom.com/docs/gpt-image-2.html
# https://snumom.com/docs/grok-imagine-image-2.0.html
LEGACY_IMAGE_OPTIONS = {
    "gpt-image-2": {"sizes": ["2048x2048", "3840x2160"],
                    "resolutions": ["2K", "4K"]},
    "grok-imagine-image-2.0": {"sizes": ["1024x1024"], "resolutions": ["1K"]},
}


# Public image IDs are case-sensitive. GPT-image-2 and gpt-image-2 use different APIs.
IMAGE_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4"]
WIDE_RATIOS = IMAGE_RATIOS + ["21:9"]
NATIVE_IMAGE_FORMATS = {
    "GPT-image-2": (IMAGE_RATIOS, ["1080p"]),
    "Image-nano-banana-pro": (IMAGE_RATIOS, ["1080p"]),
    "Image-nano-banana-2": (IMAGE_RATIOS, ["1080p"]),
    "seedream-5-0-pro": (WIDE_RATIOS, ["1080p"]),
    "seedream_5.5": (WIDE_RATIOS, ["1080p", "2K"]),
    "midjourney-mj-v8.2": (WIDE_RATIOS, ["1080p"]),
    "GPT Image 2.6 Sunburst": (WIDE_RATIOS, ["2K"]),
    "gpt-image-2.6-flare-xhigh": (WIDE_RATIOS, ["2K"]),
    "gpt-image-2.5-flare": (IMAGE_RATIOS, ["2K"]),
    "gpt-image-2.5-sunburst": (IMAGE_RATIOS[1:], ["2K"]),
}
IMAGE_OPTIONS = {**LEGACY_IMAGE_OPTIONS, **{
    model: {"sizes": ratios, "default_size": ratios[0], "resolutions": tiers, "ref_mode": "url"}
    for model, (ratios, tiers) in NATIVE_IMAGE_FORMATS.items()
}}
IMAGE_MODELS = list(IMAGE_OPTIONS)


def _image_size(task: ImageTask, model: str) -> str:
    options = IMAGE_OPTIONS[model]
    resolution = str(task.extra.get("resolution") or "").strip().upper()
    if resolution and resolution not in options["resolutions"]:
        raise ApiError(f"阿珂 {model} 不支持 {resolution}；可选：{options['resolutions']}",
                       kind="task_fatal")
    want = str(task.size or "").strip().lower().replace("×", "x")
    aliases = ({"1:1": "2048x2048", "16:9": "3840x2160", "2k": "2048x2048",
                "4k": "3840x2160"} if model == "gpt-image-2" else
               {"1:1": "1024x1024", "1k": "1024x1024"})
    size = aliases.get(want, want) or options["sizes"][0]
    if size not in options["sizes"]:
        raise ApiError(f"阿珂 {model} 当前文档公布的尺寸为 {'、'.join(options['sizes'])}；"
                       f"本任务是 {task.size}。请在生产页这一行的尺寸中选择，不能静默改变构图。",
                       kind="task_fatal")
    if resolution:
        selected = {"1K": "1024x1024", "2K": "2048x2048", "4K": "3840x2160"}[resolution]
        if want and size != selected:
            raise ApiError(f"阿珂的 {resolution} 对应 {selected}，与本次尺寸 {size} 不一致。"
                           "请同时选择对应尺寸，或把清晰度恢复为跟随任务。", kind="task_fatal")
        size = selected
    return size

LEGACY_VIDEO_MODELS = [
    "wan3.0-video", "wan3.0-video-prime", "wan3.0-image", "wan3.0-image-prime",
    "wan-3.0-video", "wan-3.0-video-prime",
    "grok-imagine-video-1.5", "grok-imagine-video-1.5-preview", "wan-3.0",
]
RATIOS = ["9:16", "16:9", "1:1", "4:3", "3:4", "21:9", "adaptive"]
RESOLUTIONS = ["", "480P", "720P", "1080P"]


# Each entry has its published duration range,
# resolution choices and audio count. None means the listing gives no number.
GEMINI_OMNI_FLASH = "gemini-omni-1.2-flash"
VIDEO_FORMATS = {
    GEMINI_OMNI_FLASH: ((3, 15), ["720P"], 0),
    "happywan-1": ((2, 45), ["480P", "720P", "1080P"], 10),
    "happywan-2": ((4, 45), ["480P", "720P", "1080P"], 10),
    "happywan-prime": ((4, 20), ["480P", "720P"], 5),
    "wan3.0-T": ((5, 30), ["720P", "1080P"], 5),
    "Seedance2.0-480P": (None, ["480P"], None),
    "Seedance2.0-720P": (None, ["720P"], None),
    "seedance2.0-mini-1": ((4, 15), ["720P"], 0),
    "seedance2.0-fast-1": ((4, 15), ["720P"], 3),
    "seedance2.0-fast-2": ((4, 15), ["480P", "720P"], 3),
    "seedance2.0-2": ((4, 15), ["720P"], 3),
    "seedance2.5-1": ((4, 30), ["480P", "720P"], 10),
    "seedance2.5-3": ((4, 30), ["480P", "720P", "1080P", "4K"], 10),
    "seedance2.5-4": ((5, 30), ["480P", "720P", "1080P"], 10),
    "seedance-2.5-deal": ((4, 30), ["720P"], None),
    "seedance2.5-flash": ((4, 30), ["720P", "1080P"], 5),
    "seedance2.5-flash-s": ((4, 30), ["480P", "720P"], 5),
    "vidu-q4": ((2, 16), ["480P", "720P", "1080P"], 3),
    "vidu-q4-1": ((4, 10), ["720P", "1080P"], 3),
    "minimax-h3": (None, ["768P", "1080P"], 3),
    "奥特曼h3-768p（特惠版）": ((5, 15), ["768P"], 3),
    "奥特曼h3-480p（特惠版）": ((5, 15), ["480P"], 3),
    "doubao-seedance-2-0-260128": (None, None, None),
    "doubao-seedance-2-0-fast-260128": (None, ["480P", "720P"], None),
    "doubao-seedance-2-0-mini-260615": (None, ["480P", "720P"], None),
    "doubao-seedance-2-5-260628": (None, None, None),
    "wan3.0-video-nsfw": (None, ["480P", "720P", "1080P"], 5),
    "dreamina_seed_audio_v1_5": ((4, 360), ["480P", "720P", "1080P", "2K", "4K"], 6),
    "muse-video": ((10, 10), ["720P"], None),
    "grok-imagine-video-1.5（按次）": ((3, 15), None, None),
    "taco-2.0": (None, None, None),
    "taco-2.0-per-second": (None, None, None),
    "kling-4.0-flash": ((4, 10), ["720P"], 0),
}
VIDEO_MODELS = list(dict.fromkeys(LEGACY_VIDEO_MODELS + list(VIDEO_FORMATS)))

# 批量版在没有数量上限时读取 supports_video_refs。按渠道的完整 ID 匹配，
# 同一家族也可能只收图或仅支持文生视频（如 happywan-T1）。
VIDEO_REFERENCE_MODELS = {
    "happywan-1", "happywan-2", "happywan-prime",
    "wan3.0-video", "wan3.0-video-prime", "wan3.0-video-nsfw",
    "wan-3.0-video", "wan-3.0-video-prime", "wan-3.0", "wan3.0-T",
    "taco-2.0", "taco-2.0-per-second", "dreamina_seed_audio_v1_5",
    "Seedance2.0-480P", "Seedance2.0-720P", "seedance2.0-fast-1", "seedance2.0-fast-T",
    "seedance2.5-1", "seedance2.5-3", "seedance2.5-4", "seedance2.5-flash", "seedance2.5-flash-s",
    "seedance-2.0-fast-gz", "seedance-2.5-gz", "seedance-2.5-flash-gz",
    "seedance-2.6", "seedance-2.6-flash", "seedance-2.6-T2",
    "doubao-seedance-2-0-260128", "doubao-seedance-2-0-fast-260128",
    "doubao-seedance-2-0-mini-260615", "doubao-seedance-2-5-260628",
    "seedance2.5-2",
}


def _remote(ref: str) -> bool:
    return str(ref or "").startswith(("http://", "https://"))


def _duration(model: str, want: int) -> int:
    """按分镜要求的秒数原样发出，本地不夹。

    各模型的档位由服务商定，且会随上新/下线变化；按模型名前缀猜出来的
    区间只会把本来能用的秒数改坏（选 30 秒被静默改成 15/20 且照样计费）。
    真超范围时让服务商拒绝，任务明细能看到真实原因。
    """
    return max(1, int(want or 5))


def _audio_limit(model: str) -> Optional[int]:
    if model in VIDEO_FORMATS:
        return VIDEO_FORMATS[model][2]
    if model.lower().startswith(("minimax_h3", "h3")):
        return 3 if model.lower().startswith("minimax_h3-") else 0
    if model.startswith(("wan3.0-video", "wan-3.0-video", "wan3.0-image")):
        return 5
    if model == "wan-3.0":
        return 3
    return 0 if model in LEGACY_VIDEO_MODELS else None


def _video_options(model):
    duration, tiers, _ = VIDEO_FORMATS.get(model, (None, None, None))
    opts = {}
    limit = _audio_limit(model)
    if limit is not None:
        opts["max_audio_refs"] = limit
    else:
        opts["supports_audio_refs"] = True
    if duration:
        opts["durations"] = list(range(duration[0], duration[1] + 1))
    if tiers:
        opts["resolutions"] = ["", *tiers]
    if model == GEMINI_OMNI_FLASH:
        # Only image references are advertised. Keep the count check upstream.
        opts.update(ratios=["16:9", "9:16"], default_resolution="720P",
                    reference_media_types=["image"], max_video_refs=0,
                    reference_video_urls_supported=False, supports_video_refs=False,
                    supports_audio_refs=False)
    return opts


class AkeProvider(Provider):
    id = "ake"
    name = "阿珂 snumom.com"
    aliases = ("snumom", "阿珂", "ako")
    default_base_url = "https://snumom.com"
    supports = ("image", "video")
    # 文档的三类 reference_* 都要求服务端可访问的 URL。
    ref_mode = "url"

    def needs_url(self, model: str = "", media: str = "image") -> bool:
        return media == "video" or bool(model and model not in LEGACY_IMAGE_OPTIONS)

    def needs_bytes(self, model: str = "") -> bool:
        return model in LEGACY_IMAGE_OPTIONS

    def accepts_url(self, model: str = "", media: str = "image") -> bool:
        return self.needs_url(model, media)

    def catalog_rows(self) -> list:
        """Translate AK's endpoint metadata before the clients discard unrecognized fields."""
        with requests.Session() as http:
            http.trust_env = False
            response = http.get(self.session.base_url + "/v1/models", headers=self.session._headers(),
                                proxies=self.session._proxies(), timeout=(8, 20), allow_redirects=False)
            if response.status_code != 200:
                raise ApiError("阿珂模型清单读取失败", status=response.status_code)
            payload = response.json()
        rows = payload.get("data") if isinstance(payload, dict) else payload
        if not isinstance(rows, list):
            raise ApiError("阿珂模型接口未返回模型数组")
        result = []
        for row in rows:
            if not isinstance(row, dict) or not str(row.get("id") or "").strip():
                continue
            endpoints = row.get("supported_endpoint_types")
            # Mixed endpoints do not identify the output. Keep explicit types and legacy IDs.
            if isinstance(endpoints, list) and not any(row.get(k) for k in
                    ("type", "model_type", "category", "output_modalities")):
                video, image = "openai-video" in endpoints, "image-generation" in endpoints
                if video != image:
                    row = dict(row, model_type="video" if video else "image")
            result.append(row)
        return result

    def capabilities(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "default_base_url": self.default_base_url,
            "supports": list(self.supports),
            "image": {
                "models": IMAGE_MODELS,
                "default_model": "gpt-image-2",
                "sizes": ["2048x2048", "3840x2160", "1024x1024"],
                "default_size": "2048x2048",
                "resolutions": ["1K", "2K", "4K"],
                "ref_mode": "bytes",
                # 文档没有公布张数上限。逐张发送，不臆造上限或截掉参考图。
                "refs_unlimited": True,
                "model_options": IMAGE_OPTIONS,
                "notes": "新目录的图生图走 /v1/images，按原顺序提交参考图公网链接。旧版 gpt-image-2：2K 方图 2048x2048 / 原生 4K 横图 3840x2160；"
                         "旧版 Grok Imagine 2.0：仅 1024x1024。这两个旧型号的图生图用 multipart 的 image 文件字段。"
                         "参考图张数上限文档未声明，本地不截断，最终以服务商响应为准。",
            },
            "video": {
                "reference_media_types": ["image", "video", "audio"],
                "models": VIDEO_MODELS,
                "default_model": "wan3.0-video",
                "ratios": RATIOS,
                "durations": list(range(1, 61)),
                "default_duration": 15,
                "resolutions": RESOLUTIONS,
                "refs_unlimited": True,
                "video_refs_unlimited": True,
                "supports_audio_refs": True,
                "reference_video_urls_supported": True,
                "ref_mode": "url",
                "model_options": {
                    model: {**_video_options(model), "supports_video_refs": model in VIDEO_REFERENCE_MODELS}
                    for model in sorted(set(VIDEO_MODELS) | VIDEO_REFERENCE_MODELS)
                },
                "notes": "参考图和参考视频按提交顺序传给阿珂，由服务商校验数量。",
            },
            "notes": "模型清单最终以控制台和 GET /v1/models 为准。万相创建时预扣，"
                     "必须显式传 seconds，不能用 -1 智能时长。",
        }

    def _image_file(self, ref: str, index: int) -> tuple:
        """保留完整原图，依据真实格式声明 MIME，阻止错误网页和截断文件被上传。"""
        try:
            ref = str(ref)
            if ref.startswith("data:"):
                head, payload = ref.split(",", 1)
                if ";base64" not in head:
                    raise ValueError("参考图不是 Base64 图片")
                raw = base64.b64decode("".join(payload.split()), validate=True)
            elif _remote(ref):
                # 不把 API Key 发到参考图域名。
                with requests.get(ref, timeout=(20, 60), proxies=self.session._proxies()) as response:
                    response.raise_for_status()
                    raw = response.content
            else:
                raw = Path(ref).read_bytes()
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as im:
                fmt = im.format
                im.verify()
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
            ext, mime = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"),
                         "WEBP": ("webp", "image/webp")}[fmt]
        except requests.RequestException as exc:
            raise ApiError(f"阿珂第 {index} 张参考图下载失败：{type(exc).__name__}") from exc
        except Exception as exc:
            raise ApiError(f"阿珂第 {index} 张参考图无法完整解码为 PNG/JPEG/WebP；"
                           "请检查或替换这张图，未提交生成。", kind="task_fatal") from exc
        return (f"reference-{index}.{ext}", raw, mime)

    def generate_image(self, task: ImageTask, dest: str, *, log: Callable = print,
                       cancel: Optional[Callable] = None,
                       poll_interval: int = 5, poll_timeout: int = 900) -> dict:
        model = task.model or "gpt-image-2"
        if not (task.prompt or "").strip():
            raise ApiError("阿珂图片提示词为空", kind="task_fatal")
        if task.n != 1:
            raise ApiError("Studio 一个图片任务对应一个输出文件，请每次生成 1 张", kind="task_fatal")
        if cancel and cancel():
            raise ApiError("已取消", kind="task_fatal")
        if model not in LEGACY_IMAGE_OPTIONS:
            if any(not _remote(ref) for ref in task.refs):
                raise ApiError("阿珂图生图需要公网参考图链接，请检查对象存储配置", kind="task_fatal")
            body = {"model": model, "prompt": task.prompt}
            if task.size:
                choices = IMAGE_OPTIONS.get(model, {}).get("sizes", [])
                ratio = task.size
                if ratio not in choices:
                    # 批量和转发宿主只带适配器运行库，不能在加载整包时依赖 Studio 尺寸工具。
                    try:
                        from core import sizes
                    except ImportError:
                        import re
                        from math import gcd
                        shape = re.fullmatch(r"([1-9]\d*)[:xX×]([1-9]\d*)", task.size)
                        if not shape:
                            raise ApiError(f"阿珂 {model} 请从模型尺寸列表选择比例", kind="task_fatal")
                        w, h = map(int, shape.groups())
                        divisor = gcd(w, h)
                        ratio = f"{w // divisor}:{h // divisor}"
                        if choices and ratio not in choices:
                            raise ApiError(f"阿珂 {model} 请选择可用比例：{'、'.join(choices)}", kind="task_fatal")
                    else:
                        ratio = sizes.as_ratio(task.size)
                        if choices and ratio not in choices:
                            ratio, _ = sizes.resolve(task.size, choices)
                if not ratio:
                    raise ApiError(f"阿珂 {model} 无法识别尺寸 {task.size}", kind="task_fatal")
                body["ratio"] = ratio
            if task.extra.get("resolution"):
                tier = str(task.extra["resolution"])
                body["resolution"] = tier.lower() if tier.lower().endswith("p") else tier.upper()
            if task.refs:
                body["image_urls"] = list(task.refs)
            data = self.session.request("POST", "/v1/images", json_body=body, retries=1, timeout=300)
            task_id = extract_task_id(data)
            if not task_id:
                raise ApiError("阿珂创建图片任务未返回任务 ID，请检查服务商任务记录。", kind="task_fatal")
            return self._collect_result("images", task_id, model, dest, poll_interval, poll_timeout, log, cancel)
        size = _image_size(task, model)
        body = {"model": model, "prompt": task.prompt, "size": size, "n": 1}
        files = [("image", self._image_file(ref, i)) for i, ref in enumerate(task.refs, 1)]
        if cancel and cancel():
            raise ApiError("已取消", kind="task_fatal")
        log(f"阿珂 图片 {model}: size={size}，参考图 {len(files)} 张")
        # 同步接口没有公开幂等键；网络异常不能在请求层盲目重复付费提交。
        if files:
            fields = [(key, (None, str(value))) for key, value in body.items()]
            data = self.session.request("POST", "/v1/images/edits", files=fields + files,
                                        retries=1, timeout=600)
        else:
            data = self.session.request("POST", "/v1/images/generations", json_body=body,
                                        retries=1, timeout=600)
        items = extract_image_items(data)
        if not items:
            raise ApiError("阿珂图片接口没有返回可用图片 URL 或 Base64，请检查服务商任务记录。")
        log("阿珂 图片结果已返回，正在下载保存")
        self.session.save_item(items[0], dest)
        log("阿珂 图片已保存")
        return {"task_id": extract_task_id(data), "source": str(items[0])[:200],
                "provider": self.id, "model": model}

    def _collect_result(self, media, task_id, model, dest, interval, timeout, log, cancel, ready_url=""):
        path = "/v1/" + media + "/{id}"
        content_url = self.session.base_url + path.format(id=quote(str(task_id), safe="")) + "/content"

        def native_result(data):
            if extract_status(data) not in DONE_STATES:
                return ""
            result = data.get("data") if isinstance(data.get("data"), dict) else data
            url = result.get("url") or (result.get("metadata") or {}).get("url")
            return url if _remote(url) else content_url

        if ready_url:
            submitted.remember(task_id, path=path, picker="native_result")
            url = ready_url
        else:
            url = self.session.poll(path, task_id, picker=native_result, interval=interval,
                                    timeout=timeout, log=log, cancel=cancel)
        # Only the gateway content endpoint needs the account credential.
        download = self.session if url == content_url else copy(self.session)
        if download is not self.session:
            download.api_key = ""
        download.save_item(url, dest)
        return {"task_id": task_id, "source": url, "provider": self.id, "model": model}

    def resume(self, record, dest, *, log=print, cancel=None, poll_interval=10, poll_timeout=2400):
        info = record.get("resume") or {}
        media = {"/v1/images/{id}": "images", "/v1/videos/{id}": "videos"}.get(info.get("path"))
        if media and info.get("picker") == "native_result":
            result = self._collect_result(media, record["task_id"], record.get("model", ""), dest,
                                          poll_interval, poll_timeout, log, cancel)
            return dict(result, resumed=True)
        return super().resume(record, dest, log=log, cancel=cancel,
                              poll_interval=poll_interval, poll_timeout=poll_timeout)

    def generate_video(self, task: VideoTask, dest: str, *, log: Callable = print,
                       cancel: Optional[Callable] = None,
                       poll_interval: int = 5, poll_timeout: int = 2400) -> dict:
        model = (task.model or "wan3.0-video").strip()
        sec = _duration(model, task.duration)
        if sec != int(task.duration or 5):
            log(f"阿珂 {model} 时长范围有限，已把 {task.duration} 秒收敛为 {sec} 秒")

        refs = list(task.refs or [])
        bad = [r for r in refs if not _remote(r)]
        if bad:
            raise ApiError(
                f"阿珂 reference_images 只收公网 URL；本任务有 {len(bad)} 张不是公网链接。"
                "请在设置里配置参考图对象存储，不能少图后继续生成。",
                status=0, kind="task_fatal")

        videos = list(task.extra.get("video_refs") or task.extra.get("videos") or [])
        audios = list(task.extra.get("audio_refs") or task.extra.get("audios") or [])
        if any(not _remote(r) for r in videos + audios):
            raise ApiError("阿珂参考视频/音频也必须是公网 URL", status=0, kind="task_fatal")

        body: dict = {"model": model, "prompt": task.prompt or "", "seconds": str(sec)}
        legacy = (model in LEGACY_VIDEO_MODELS or model.startswith(("wan3.0-video", "wan-3.0-video"))
                  or model.lower().startswith(("minimax_h3", "h3")))
        if task.resolution and not legacy:
            tier = str(task.resolution)
            body["resolution"] = tier.lower() if tier.lower().endswith("p") else tier.upper()
        elif task.resolution:
            body["size"] = task.resolution.upper()
        if task.ratio:
            body["aspect_ratio" if legacy or model == "taco-2.0" else "ratio"] = task.ratio
        if not legacy:
            for field, urls in (("image_urls", refs), ("video_urls", videos), ("audio_urls", audios)):
                if urls:
                    body[field] = urls
            if model == "taco-2.0":
                for field in ("image_references", "video_references"):
                    if task.extra.get(field):
                        body[field] = task.extra[field]
        elif refs:
            roles = list(task.extra.get("image_roles") or [])
            body["reference_images"] = [
                dict({"url": ref}, **({"role": roles[i]} if i < len(roles) and roles[i] else {}))
                for i, ref in enumerate(refs)
            ]
        if videos and legacy:
            durations = list(task.extra.get("video_durations") or [])
            body["reference_videos"] = [
                dict({"url": ref}, **({"duration": durations[i]}
                                      if i < len(durations) and durations[i] else {}))
                for i, ref in enumerate(videos)
            ]
        if audios and legacy:
            body["reference_audios"] = [{"url": ref} for ref in audios]
        if model in ("wan3.0-video", "wan-3.0-video"):
            body["prompt_extend"] = False
        elif model.startswith(("wan3.0-", "wan-3.0-video")) and "prompt_extend" in task.extra:
            body["prompt_extend"] = bool(task.extra["prompt_extend"])

        log(f"阿珂 {model}: seconds='{sec}' size={task.resolution or '默认'} "
            f"aspect_ratio={task.ratio or '默认'} "
            f"图{len(refs)}/视频{len(videos)}/音频{len(audios)}")
        data = self.session.request("POST", "/v1/videos", json_body=body,
                                    # 创建接口没有幂等键，网络层不能自动重发，否则可能重复扣费。
                                    retries=1, timeout=300)
        task_id = extract_task_id(data)
        if not legacy:
            status = extract_status(data)
            ready = data.get("url") or (data.get("metadata") or {}).get("url")
            if not _remote(ready) or (status and status not in DONE_STATES):
                ready = ""
            if not task_id and not ready:
                raise ApiError("阿珂创建视频任务未返回任务 ID，请检查服务商任务记录。", kind="task_fatal")
            return self._collect_result("videos", task_id, model, dest, poll_interval,
                                        poll_timeout, log, cancel, ready)
        url = extract_video_url(data)
        if not url:
            if not task_id:
                raise ApiError(f"提交没返回任务 ID: {str(data)[:300]}")
            url = self.session.poll("/v1/videos/{id}", task_id, picker=extract_video_url,
                                    content_path_tpl="/v1/videos/{id}/content",
                                    interval=poll_interval, timeout=poll_timeout,
                                    log=log, cancel=cancel)
        self.session.save_item(url, dest)
        return {"task_id": task_id, "source": url, "provider": self.id, "model": model}
