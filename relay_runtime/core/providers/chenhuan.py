"""辰幻工坊。可用 ID 取自 /v1/models，公开参数取自 /api/models。"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

import requests

from ..apiutil import ApiError, TASK_FATAL, extract_status, extract_task_id, submit_uncertain
from .base import Provider


RATIOS = ['21:9', '16:9', '4:3', '1:1', '3:4', '9:16']
IMAGE = 'gpt-image-2.5-sunburst'
# 2026-12-16 目录快照，供离线和只绑定模型名的客户端使用。秒数仅作提示。
VIDEO = {
    'seedance-pro': ('720p', 5, 30),
    'seedance-2.5-full-720': ('720p', 4, 30),
    'seedance-2.5-act2-720': ('720p', 5, 30),
    'seedance-2.5-full-deal-720': ('720p', 5, 30),
    'seedance-2.5-stable-720': ('720p', 5, 30),
    'seedance-2.5-ny-full-1080': ('1080p', 4, 30),
    'seedance-2.0-ny-480': ('480p', 4, 15),
    'seedance-2.0-ny-720': ('720p', 4, 15),
    'wan-4.0-hp-clip-480': ('480p', 2, 40),
    'wan-4.0-hp-clip-720': ('720p', 2, 20),
    'wan-4.0-hp-480': ('480p', 4, 45),
    'wan-4.0-hp-720': ('720p', 4, 45),
    'wan-4.0-hp-1080': ('1080p', 4, 45),
    'wan-4.0-hp-b-480': ('480p', 4, 45),
    'wan-4.0-hp-b-720': ('720p', 4, 45),
    'wan-4.0-hp-b-1080': ('1080p', 4, 45),
    'wan-4.0-ga-720': ('720p', 2, 45),
    'wan-4.0-ga-1080': ('1080p', 2, 45),
    'seedance-2.5-pro-1080': ('1080p', 4, 30),
    'seedance-2.5-pro-720': ('720p', 4, 30),
    'seedance-2.5-bb-720': ('720p', 5, 30),
    'seedance-2.5-tt-720': ('720p', 5, 30),
    'seedance-2.5-jm-480': ('480p', 4, 30),
}
CLIP = {'wan-4.0-hp-clip-480', 'wan-4.0-hp-clip-720'}
PATHS = {'image': '/v1/images/{id}', 'video': '/v1/videos/{id}'}


def _completed(data):
    # content 是带鉴权的二进制接口，不能交给 JSON 解析器，也不信任外部下载地址。
    return extract_status(data) == 'completed'


def _links(items, label):
    if not isinstance(items, (list, tuple)):
        raise ApiError(f'辰幻{label}必须是链接列表', kind=TASK_FATAL)
    for index, url in enumerate(items, 1):
        try:
            parts = urlsplit(url)
            if (parts.scheme == 'https' and parts.hostname and not parts.username
                    and not any(c.isspace() for c in url)):
                continue
        except (ValueError, TypeError, AttributeError):
            pass
        raise ApiError(f'辰幻第 {index} 个{label}需要公网 HTTPS 直链，未提交任务', kind=TASK_FATAL)
    return list(items)


class ChenhuanProvider(Provider):
    id = 'chenhuan'
    name = '辰幻工坊 cfnodee963.top'
    aliases = ('辰幻', '辰幻工坊', 'CH', 'ch')
    default_base_url = 'https://cfnodee963.top'
    supports = ('image', 'video')
    ref_mode = 'url'
    refresh_bound_capabilities = True
    monitor = dict(path='/v1/models', kind='models', result_path='data',
                   auth='bearer', key_fields=['api_key'])

    def capabilities(self):
        options = {m: dict(resolutions=[res], durations=list(range(lo, hi + 1)))
                   for m, (res, lo, hi) in VIDEO.items()}
        for model in CLIP:
            options[model].update(reference_media_types=['image'], max_video_refs=0, max_audio_refs=0,
                                  supports_video_refs=False, reference_video_urls_supported=False,
                                  supports_audio_refs=False)
        return dict(
            id=self.id, name=self.name, default_base_url=self.default_base_url, supports=list(self.supports),
            image=dict(models=[IMAGE], default_model=IMAGE, sizes=RATIOS, default_size='9:16',
                       resolutions=['2K', '4K'], default_resolution='4K', max_refs=0, n_max=1,
                       notes='仅文生图，一次一张。画幅写入提示词，实际比例由模型决定。'),
            video=dict(models=list(VIDEO), default_model='seedance-pro', model_options=options,
                       ratios=RATIOS, default_ratio='9:16', durations=[], default_duration=10, resolutions=[],
                       reference_media_types=['image', 'video', 'audio'], ref_mode='url',
                       refs_unlimited=True, max_refs=None, max_video_refs=None, max_audio_refs=None,
                       reference_video_urls_supported=True, supports_video_refs=True, supports_audio_refs=True,
                       notes='清晰度随型号固定。素材需公网 HTTPS 直链，数量由辰幻校验。'
                             'Wan Clip 只收参考图。部分模型带参考视频会加价。'))

    def filter_catalog(self, rows):
        # 只补充当前 Key 已返回的模型。公开目录故障不影响授权清单，也不传 Key。
        try:
            resp = requests.get(self.session.base_url + '/api/models', timeout=(5, 10),
                                proxies=self.session._proxies(), allow_redirects=False)
            resp.raise_for_status()
            specs = {s['id']: s for s in resp.json()['data'] if isinstance(s, dict) and s.get('id')}
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return rows
        for row in rows:
            spec = specs.get(row['id'], {})
            if spec.get('kind') == 'video':
                row.update(type='video', ratios=spec.get('ratios'),
                           capability_schema={'resolutions': spec.get('resolutions')})
                span = spec.get('durations')
                if (isinstance(span, list) and len(span) == 2 and all(type(v) is int for v in span)
                        and 0 < span[0] <= span[1] <= 86400):
                    row['durations_seconds'] = list(range(span[0], span[1] + 1))
            elif spec.get('kind') == 'image':
                row['type'] = 'image'
                if isinstance(spec.get('sizes'), list):
                    row['supported_image_sizes'] = [str(s).upper() for s in spec['sizes']]
        return rows

    def build_video_body(self, task):
        model = task.model or 'seedance-pro'
        if model == IMAGE:
            raise ApiError('辰幻图片模型不能用于出片', kind=TASK_FATAL)
        if not re.fullmatch('[1-9][0-9]*', str(task.duration)):
            raise ApiError('辰幻视频秒数必须为正整数', kind=TASK_FATAL)
        body = dict(model=model, prompt=task.prompt, duration=int(task.duration), ratio=task.ratio or '9:16')
        if task.resolution:
            body['resolution'] = task.resolution.lower()
        elif model in VIDEO:
            body['resolution'] = VIDEO[model][0]
        extra = task.extra or {}
        if extra.get('start_frame') or extra.get('end_frame'):
            raise ApiError('辰幻暂不支持首尾帧，请改用参考图', kind=TASK_FATAL)
        for field, label, items in (
            ('reference_images', '参考图', task.refs),
            ('reference_videos', '参考视频', extra.get('video_refs') or extra.get('videos')),
            ('reference_audios', '参考音频', extra.get('audio_refs') or extra.get('audios')),
        ):
            if items:
                if model in CLIP and field != 'reference_images':
                    raise ApiError(f'辰幻 {model} 只支持文字和参考图，请移除{label}', kind=TASK_FATAL)
                body[field] = _links(items, label)
        return body

    def generate_video(self, task, dest, *, log=print, cancel=None, poll_interval=5, poll_timeout=2400):
        body = self.build_video_body(task)
        if body.get('reference_videos'):
            log('辰幻已带参考视频，部分型号按加价或累计时长计费，请以服务商账单为准。')
        return self._submit('video', body, dest, log, cancel, poll_interval, poll_timeout)

    def generate_image(self, task, dest, *, log=print, cancel=None, poll_interval=5, poll_timeout=1200):
        if task.refs or task.n != 1 or task.model in VIDEO:
            raise ApiError('辰幻出图仅支持图片模型文生图，请移除参考图并选择单张', kind=TASK_FATAL)
        size = str(task.size or '')
        tier = str(task.extra.get('resolution') or (size if size.lower().endswith('k') else '4k')).lower()
        if tier not in ('2k', '4k'):
            raise ApiError('辰幻图片清晰度请选择 2K 或 4K', kind=TASK_FATAL)
        prompt = task.prompt
        if size and not size.lower().endswith('k') and str(prompt or '').strip():
            # 生图通道没有比例字段。旧任务传像素尺寸时仅保留宽高比。
            shape = re.fullmatch(r'([1-9][0-9]*)[xX×:]([1-9][0-9]*)', size)
            if not shape:
                raise ApiError('请选择图片画幅或填写宽高尺寸', kind=TASK_FATAL)
            prompt += f'\n画幅比例：{shape[1]}:{shape[2]}'
        body = dict(model=task.model or IMAGE, prompt=prompt, size=tier)
        return self._submit('image', body, dest, log, cancel, poll_interval, poll_timeout)

    def _submit(self, media, body, dest, log, cancel, interval, timeout):
        if not str(body['prompt'] or '').strip():
            raise ApiError('辰幻提示词不能为空', kind=TASK_FATAL)
        if cancel and cancel():
            raise ApiError('用户已取消', kind=TASK_FATAL)
        path = '/v1/videos' if media == 'video' else '/v1/images/generations'
        try:
            data = self.session.request('POST', path, json_body=body, submit=True, retries=1, timeout=300)
        except ValueError as exc:
            raise submit_uncertain('辰幻创建响应无法解析，请核实服务商任务记录') from exc
        task_id = extract_task_id(data)
        if not task_id:
            raise submit_uncertain('辰幻创建未返回任务 ID，请核实服务商任务记录')
        return self._retrieve(media, task_id, body['model'], dest, log, cancel, interval, timeout)

    def _retrieve(self, media, task_id, model, dest, log, cancel, interval, timeout):
        if not re.fullmatch(r'[A-Za-z0-9_-]+', task_id):
            raise submit_uncertain('辰幻任务 ID 格式异常，请核实服务商任务记录')
        path = PATHS[media]
        # poll 在第一次 GET 前持久化任务号及路径，下载断线也可以原号取回。
        self.session.poll(path, task_id, picker=_completed, interval=max(5, interval),
                          timeout=timeout, log=log, cancel=cancel)
        if cancel and cancel():
            raise ApiError('用户已取消', kind=TASK_FATAL)
        url = self.session.base_url + path.format(id=task_id) + '/content'
        self.session.save_item(url, dest, log=log)
        return dict(task_id=task_id, provider=self.id, model=model, source=url)

    def resume(self, record, dest, *, log=print, cancel=None, poll_interval=5, poll_timeout=2400):
        path = (record.get('resume') or {}).get('path')
        media = next((k for k, v in PATHS.items() if v == path), None)
        if not media or not record.get('task_id'):
            raise ApiError('辰幻取回记录缺少有效的任务类型或 ID，请核对原任务', kind=TASK_FATAL)
        result = self._retrieve(media, record['task_id'], record.get('model', ''), dest,
                                log, cancel, poll_interval, poll_timeout)
        return dict(result, resumed=True)
