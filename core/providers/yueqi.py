"""YQ 约起：统一视频协议；完成生成后还必须等待对象存储就绪。

文档 https://yueqi.icu/docs，目录 /v1/models（2026-11-09 核对）。
模型 ID 原样传递；通常读取 request_spec.capabilities，BD 采用已确认的 30 参规则。
已有任务永远只查询原 ID，HTTP 201、临时查询错误、转存中均不能触发重提。
"""
from __future__ import annotations

import time
from urllib.parse import quote, urljoin, urlsplit

import requests

from .. import submitted
from ..apiutil import ApiError, TASK_FATAL, extract_task_id, submit_uncertain, task_failed
from .base import Provider

# 仅用于未联网时的表单。实际目录和提交前的能力来自当前 Key，不授权其它模型。
MODEL_CAPABILITIES = {'BD Seedance2.5': {'modes': ['text'], 'resolutions': ['720p']},
 'MINIMAXH3-2.0采样': {'modes': ['text', 'multi_reference'],
                     'resolutions': ['720p', '1080p'],
                     'requires_public_urls': True},
 'kling-4.0': {'modes': ['text'], 'resolutions': ['720p']},
 'sd2.5新': {'modes': ['text', 'single_image'],
            'resolutions': ['720p'],
            'max_images': 30,
            'requires_public_urls': True},
 'seedance-2.0-fast-通用': {'modes': ['text', 'multi_reference'],
                          'resolutions': ['720p'],
                          'max_images': 3,
                          'max_videos': 3,
                          'max_audios': 3,
                          'requires_public_urls': True},
 'seedance2.5无限并发版': {'modes': ['text', 'single_image', 'multi_reference'],
                      'min_duration': 1,
                      'max_duration': 60,
                      'resolutions': ['480p', '720p'],
                      'requires_public_urls': True},
 'shot-enhanced-2': {'modes': ['text', 'single_image', 'multi_reference'],
                     'durations': [4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
                     'min_duration': 4,
                     'max_duration': 15,
                     'aspect_ratios': ['1:1', '16:9', '9:16', '4:3', '3:4', '21:9'],
                     'resolutions': ['720p'],
                     'max_images': 9,
                     'max_videos': 3,
                     'requires_public_urls': True},
 'vidu-q4': {'modes': ['single_image', 'multi_reference'],
             'durations': [4, 5, 6, 7, 8, 9, 10],
             'min_duration': 4,
             'max_duration': 10,
             'aspect_ratios': ['1:1', '16:9', '9:16', '4:3', '3:4', '21:9'],
             'resolutions': ['1080p', '720p'],
             'max_images': 15,
             'max_audios': 3,
             'supports_audio': True,
             'requires_public_urls': True},
 'vidu-q4-nopeak': {'modes': ['text', 'single_image', 'multi_reference'],
                    'durations': [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16],
                    'min_duration': 2,
                    'max_duration': 16,
                    'aspect_ratios': ['1:1', '16:9', '9:16', '4:3', '3:4', '21:9'],
                    'resolutions': ['1080p', '720p', '480p'],
                    'max_images': 10,
                    'max_audios': 3,
                    'supports_audio': True,
                    'requires_public_urls': True},
 'w3-c1': {'modes': ['text'], 'resolutions': ['720p', '1080p']},
 'wan3.0-vedio-deal': {'modes': ['text', 'single_image', 'multi_reference'],
                       'durations': [5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20],
                       'min_duration': 5,
                       'max_duration': 20,
                       'aspect_ratios': ['16:9', '9:16', '4:3', '3:4', '1:1'],
                       'resolutions': ['480p'],
                       'max_images': 10,
                       'max_videos': 5,
                       'max_audios': 5,
                       'supports_audio': True,
                       'requires_public_urls': True},
 'wan3.0-video-nsfw': {'modes': ['text', 'multi_reference'],
                       'min_duration': 1,
                       'max_duration': 60,
                       'resolutions': ['480p'],
                       'requires_public_urls': True},
 'wan3.0-video-prime-deal': {'modes': ['text', 'single_image', 'multi_reference'],
                             'durations': [5,
                                           6,
                                           7,
                                           8,
                                           9,
                                           10,
                                           11,
                                           12,
                                           13,
                                           14,
                                           15,
                                           16,
                                           17,
                                           18,
                                           19,
                                           20,
                                           21,
                                           22,
                                           23,
                                           24,
                                           25,
                                           26,
                                           27,
                                           28,
                                           29,
                                           30],
                             'min_duration': 5,
                             'max_duration': 30,
                             'aspect_ratios': ['1:1', '16:9', '4:3', '9:16', '3:4'],
                             'resolutions': ['720p'],
                             'max_images': 10,
                             'max_audios': 5,
                             'supports_audio': True,
                             'requires_public_urls': True},
 '新seedance2.0-933': {'modes': ['text', 'single_image', 'multi_reference'],
                      'resolutions': ['720p'],
                      'max_images': 9,
                      'max_videos': 3,
                      'max_audios': 720,
                      'supports_audio': True,
                      'requires_public_urls': True},
 '特惠版 Seedance 2.5': {'modes': ['text', 'single_image', 'multi_reference'],
                      'resolutions': ['1080p'],
                      'max_images': 9,
                      'max_audios': 3,
                      'supports_audio': True,
                      'requires_public_urls': True},
 '特惠版 Wan 3': {'modes': ['text', 'single_image', 'multi_reference'],
               'resolutions': ['1080p'],
               'max_images': 10,
               'max_videos': 5,
               'max_audios': 5,
               'supports_audio': True,
               'requires_public_urls': True},
 '特惠版 Wan 3 快速版': {'modes': ['text'],
                   'min_duration': 1,
                   'max_duration': 30,
                   'resolutions': ['480p', '720p', '1080p']}}
RATIOS = ['16:9', '9:16']  # 文档明确展示的比例；模型返回枚举时以枚举为准。


def model_options(spec, model=''):
    modes = spec.get('modes') or []
    images = any(m in modes for m in ('single_image', 'multi_reference'))
    multi = 'multi_reference' in modes
    image_limit = spec.get('max_images', 0 if modes and not images else None)
    minimum, maximum = spec.get('min_duration'), spec.get('max_duration')
    durations = spec.get('durations') or []
    if not durations and isinstance(minimum, int) and isinstance(maximum, int) and 0 < minimum <= maximum <= 1000:
        durations = list(range(minimum, maximum + 1))
    options = dict(durations=durations, ratios=spec.get('aspect_ratios') or RATIOS,
                resolutions=spec.get('resolutions') or [],
                max_refs=image_limit, refs_unlimited=image_limit is None,
                max_video_refs=spec.get('max_videos', 0 if modes and not multi else None),
                max_audio_refs=spec.get('max_audios', 0 if modes and not multi else None),
                supports_audio_refs=multi and spec.get('max_audios') != 0,
                reference_video_urls_supported=multi, ref_mode='url')
    if model == 'BD Seedance2.5':
        # 2026-11-10 用户确认采用目录描述“30参支持图文音视频”。
        # 该模型结构化声明错误地仅含 text；离线、刷新和提交共用此修正。
        options.update(max_refs=30, max_video_refs=30, max_audio_refs=30,
                       max_total_refs=30, refs_unlimited=False,
                       supports_audio_refs=True, reference_video_urls_supported=True,
                       notes='图片、视频、音频参考素材合计最多 30 项；音视频合计不超过 30 秒，由服务商校验。')
    return options


def _cancel(cancel):
    if cancel and cancel():
        raise ApiError('YQ 已停止等待；已受理的任务保留原 ID，下次仅取回', kind=TASK_FATAL)


def _url(value):
    value = str(value or '').strip()
    parsed = urlsplit(value)
    if parsed.scheme not in ('https', 'http') or not parsed.hostname or parsed.username or parsed.password:
        raise ApiError('YQ 素材和结果需要可公开访问的 HTTP(S) 链接；本机参考素材请先配置上传服务', kind=TASK_FATAL)
    return value


def _result(data):
    """只读结果容器，绝不把回显的参考视频 URL 当成成片。"""
    if not isinstance(data, dict):
        return ''
    for key in ('download_url', 'video_url', 'url'):
        if isinstance(data.get(key), str) and data[key]:
            return _url(data[key])
    for key in ('data', 'result', 'output'):
        child = data.get(key)
        for row in child if isinstance(child, list) else [child]:
            url = _result(row)
            if url:
                return url
    return ''


def _state(data):
    if isinstance(data, dict) and isinstance(data.get('data'), dict):
        return dict(data, **data['data'])
    return data if isinstance(data, dict) else {}


class YueqiProvider(Provider):
    id = 'yueqi'
    name = 'YQ 约起 yueqi.icu'
    aliases = ('yq', 'YQ', '约起')
    default_base_url = 'https://yueqi.icu'
    supports = ('video',)
    ref_mode = 'url'
    refresh_bound_capabilities = True
    monitor = {'path': '/v1/models', 'kind': 'models', 'result_path': 'data',
               'auth': 'bearer', 'key_fields': ['api_key']}

    def __init__(self, api_key='', base_url='', proxy='', timeout=900):
        super().__init__(api_key, base_url, proxy, timeout)
        self._specs = None

    def capabilities(self):
        specs = self._specs if self._specs is not None else MODEL_CAPABILITIES
        return dict(id=self.id, name=self.name, default_base_url=self.default_base_url,
                    supports=['video'], video=dict(
                        models=list(specs), default_model=next(iter(specs), ''),
                        ratios=RATIOS, durations=[], default_duration=5,
                        resolutions=['480p', '720p', '1080p'], max_refs=None,
                        max_video_refs=None, max_audio_refs=None, ref_mode='url',
                        model_options={k: model_options(v, k) for k, v in specs.items()},
                        notes='参数以当前 Key 的模型能力为准。秒数原样提交，不夹取；参考素材需公网链接。'
                              '每 20 秒查询原任务，完成生成后可能还需等待转存。'))

    def _read_specs(self):
        if self._specs is None:
            data = self.session.request('GET', '/v1/models', retries=2, timeout=60)
            if not isinstance(data, dict) or not isinstance(data.get('data'), list):
                raise ApiError('YQ 模型目录格式无效，请刷新模型或检查 Key', kind=TASK_FATAL)
            specs = {}
            for row in data['data']:
                if not isinstance(row, dict) or not row.get('id'):
                    continue
                if 'openai-video' not in (row.get('supported_endpoint_types') or []):
                    continue
                spec = (row.get('request_spec') or {}).get('capabilities')
                if not isinstance(spec, dict):
                    raise ApiError('YQ 视频模型缺少 request_spec.capabilities，请更新服务商目录', kind=TASK_FATAL)
                specs[str(row['id'])] = spec
            self._specs = specs
        return self._specs

    def catalog_rows(self):
        rows = []
        for model, spec in self._read_specs().items():
            opts = model_options(spec, model)
            schema = dict(durations=opts['durations'], aspect_ratios=opts['ratios'], resolutions=opts['resolutions'])
            for source, target in (('max_refs', 'max_reference_images'), ('max_video_refs', 'max_reference_videos'), ('max_audio_refs', 'max_reference_audios')):
                schema[target] = opts[source]
            rows.append(dict(id=model, type='video', capability_schema=schema))
        return rows

    def filter_catalog(self, rows):
        # 兼容只保留 /v1/models id 的旧宿主，不按模型名字猜媒体类型。
        return self.catalog_rows()

    def list_models(self):
        return list(self._read_specs())

    def build_video_body(self, task, spec):
        if not str(task.prompt or '').strip():
            raise ApiError('YQ 视频提示词不能为空', kind=TASK_FATAL)
        try:
            seconds = int(task.duration)
            if seconds <= 0 or seconds != float(task.duration):
                raise ValueError()
        except (ValueError, TypeError, OverflowError):
            raise ApiError('YQ 视频秒数必须为正整数', kind=TASK_FATAL)
        # 不使用静态上限夹取时长；新模型扩容后由服务商验证实际范围。
        body = dict(model=task.model, prompt=task.prompt, seconds=seconds)
        if task.ratio:
            body['aspect_ratio'] = task.ratio
        if task.resolution:
            body['resolution'] = task.resolution
        opts, extra = model_options(spec, task.model), task.extra or {}
        groups = [('images', task.refs or [], 'max_refs'),
                  ('video_urls', extra.get('video_refs') or extra.get('videos') or [], 'max_video_refs'),
                  ('audio_urls', extra.get('audio_refs') or extra.get('audios') or [], 'max_audio_refs')]
        for field in ('start_frame', 'end_frame', 'generate_audio', 'quality', 'negative_prompt'):
            if field in extra and extra[field] is not None and extra[field] != '':
                raise ApiError(f'YQ 当前文档未声明 {field} 参数；请移除该设置后重试，未提交任务', kind=TASK_FATAL)
        for field, refs, limit in groups:
            if not isinstance(refs, (list, tuple)):
                raise ApiError('YQ 参考素材必须是链接列表', kind=TASK_FATAL)
            maximum = opts[limit]
            if isinstance(maximum, int) and len(refs) > maximum:
                raise ApiError(f'YQ {task.model} 的 {field} 上限为 {maximum}，本次 {len(refs)}；未提交、未截断素材', kind=TASK_FATAL)
            if refs:
                body[field] = [_url(ref) for ref in refs]
        total = sum(len(refs) for _, refs, _ in groups)
        maximum = opts.get('max_total_refs')
        if maximum is not None and total > maximum:
            raise ApiError(f'YQ {task.model} 的图片、视频、音频参考素材合计上限为 {maximum}，本次 {total}；'
                           '请减少参考素材后重试，未提交、未截断素材', kind=TASK_FATAL)
        return body

    def _content_url(self, path):
        """仅 stored 且无链接时探测 content；202 是转存中，不能保存成视频。"""
        url = self.session.base_url.rstrip('/') + path + '/content'
        with requests.get(url, headers=self.session._download_headers(),
                          proxies=self.session._proxies(), timeout=(10, 30),
                          stream=True, allow_redirects=False) as response:
            if response.status_code == 202:
                return ''
            response.raise_for_status()
            if response.is_redirect:
                return _url(urljoin(url, response.headers.get('Location', '')))
            if 'json' in response.headers.get('Content-Type', '').lower():
                return _result(response.json())
            if response.status_code == 200:
                # 下载与原子落盘、文件校验仍由宿主统一处理。
                return url
        return ''

    def _retrieve(self, task_id, dest, *, log, cancel, poll_interval, poll_timeout, initial=None):
        path = '/v1/videos/' + quote(str(task_id), safe='')
        submitted.remember(task_id, path=path, content=path + '/content', provider=self.id)
        deadline = time.monotonic() + poll_timeout
        data = initial
        while time.monotonic() < deadline:
            _cancel(cancel)
            if data is None:
                try:
                    data = self.session.request('GET', path, retries=1, timeout=max(1, min(60, deadline - time.monotonic())))
                except (ApiError, ValueError) as exc:
                    status_code = getattr(exc, 'status', 0)
                    if status_code in (401, 403):
                        raise ApiError(f'YQ 查询鉴权失败（HTTP {status_code}）；保留任务 {task_id}，请修正 Key 后取回', status=status_code, kind=TASK_FATAL) from exc
                    log(f'YQ 查询暂未成功（HTTP {status_code or "无响应"}），继续查询原任务 {task_id}')
                    data = {}
            state = _state(data)
            status = str(state.get('status') or state.get('state') or '').lower()
            reason = state.get('error') or state.get('error_message') or state.get('error_detail') or state.get('reason') or state.get('message')
            if status in ('failed', 'cancelled', 'canceled') and reason:
                raise task_failed(state)
            url = _result(data) if status not in ('failed', 'cancelled', 'canceled') else ''
            if not url and status not in ('failed', 'cancelled', 'canceled') and state.get('storage_status') == 'stored':
                try:
                    url = self._content_url(path)
                except (requests.RequestException, ValueError):
                    log(f'YQ 内容下载暂未就绪，继续查询原任务 {task_id}')
            if url:
                _cancel(cancel)
                self.session.save_item(url, dest, log=log)
                return dict(task_id=task_id, source=url, provider=self.id)
            log(f'YQ 任务 {task_id}：{status or "等待状态"} / {state.get("storage_status") or "等待结果地址"}；保留原任务')
            until = min(deadline, time.monotonic() + max(20, poll_interval))
            while time.monotonic() < until:
                _cancel(cancel)
                time.sleep(min(0.25, max(0, until - time.monotonic())))
            data = None
        raise ApiError(f'YQ 任务 {task_id} 等待超时；原 ID 已保留，请取回原任务，不要重新生成', kind=TASK_FATAL)

    def generate_video(self, task, dest, *, log=print, cancel=None, poll_interval=20, poll_timeout=3600):
        _cancel(cancel)
        spec = self._read_specs().get(task.model)
        if spec is None:
            raise ApiError(f'当前 YQ Key 未授权视频模型 {task.model}，请刷新模型或检查分配', kind=TASK_FATAL)
        body = self.build_video_body(task, spec)
        _cancel(cancel)
        log(f'YQ {task.model}：{body["seconds"]} 秒，图 {len(body.get("images", []))} / 视频 {len(body.get("video_urls", []))} / 音频 {len(body.get("audio_urls", []))}')
        # 未声明幂等协议，禁止自动重发可能已经受理的创建请求。
        try:
            data = self.session.request('POST', '/v1/videos', json_body=body, retries=1, submit=True, timeout=300)
        except ValueError as exc:
            raise submit_uncertain('YQ 创建返回无法解析的响应，请核实服务商任务记录') from exc
        task_id = extract_task_id(data)
        if not task_id:
            raise submit_uncertain('YQ 创建未返回任务 ID，请核实服务商记录后再操作')
        result = self._retrieve(task_id, dest, log=log, cancel=cancel, poll_interval=poll_interval,
                                poll_timeout=poll_timeout, initial=data)
        return dict(result, model=task.model)

    def resume(self, record, dest, *, log=print, cancel=None, poll_interval=20, poll_timeout=3600):
        if not record.get('task_id'):
            raise ApiError('YQ 待取回记录缺少 task_id', kind=TASK_FATAL)
        result = self._retrieve(record['task_id'], dest, log=log, cancel=cancel,
                                poll_interval=poll_interval, poll_timeout=poll_timeout)
        return dict(result, model=record.get('model', ''), resumed=True)
