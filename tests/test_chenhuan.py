"""辰幻公开目录、创建与续查。所有生成请求均在本机模拟。"""
from unittest.mock import Mock

import pytest
import requests

from core import model_catalog, providers, submitted
from core.apiutil import ApiError
from core.providers.base import VideoTask, ImageTask
from core.providers.chenhuan import ChenhuanProvider, VIDEO, IMAGE, CLIP


def test_stats_keep_only_supplier_rates():
    from auth_service.studio_auth import model_statistics
    stats = model_statistics.normalize('chenhuan', {'data': [
        {'id': 'seedance-pro', 'success_rate': None, 'eta_note': '预计生成时间 10-15 分钟'},
        {'id': 'seedance-2.5-pro-720', 'success_rate': 96},
        {'id': 'seedance-2.5-pro-1080', 'success_rate': 0}]})
    assert [m['rate'] for m in stats['models']] == [None, 96, 0]
    assert all(m['seconds'] is None and m['samples'] is None for m in stats['models'])
    assert model_statistics.matches('chenhuan', ChenhuanProvider.default_base_url)
    assert not model_statistics.matches('chenhuan', 'https://other.test')


def test_key_inventory_is_authoritative(monkeypatch):
    provider = ChenhuanProvider('test')
    assert providers.resolve_id('辰幻') == providers.resolve_id('CH') == 'chenhuan'
    assert not providers._check(type(provider))
    assert provider.needs_url('seedance-pro', 'video')
    response = Mock()
    response.json.return_value = {'data': [
        {'id': 'future', 'kind': 'video', 'resolutions': ['1080p'], 'durations': [4, 60],
         'ratios': ['1:1'], 'ref_limits': {'images': 0}},
        {'id': 'private', 'kind': 'image', 'sizes': ['4k']},
    ]}
    public = Mock(return_value=response)
    monkeypatch.setattr(requests, 'get', public)
    rows = provider.filter_catalog([{'id': 'future'}])
    assert public.call_args.args == ('https://cfnodee963.top/api/models',)
    assert 'headers' not in public.call_args.kwargs
    cap = model_catalog.apply_catalog(provider.capabilities(), dict(rows=rows, strict=True), 'test')
    assert cap['image']['models'] == []
    assert cap['video']['models'] == ['future']
    opts = model_catalog.effective_video_options(cap['video'], 'future')
    assert opts['durations'] == list(range(4, 61)) and opts['resolutions'] == ['1080p']
    assert opts['ratios'] == ['1:1'] and opts['refs_unlimited']
    public.side_effect = requests.Timeout()
    assert provider.filter_catalog([{'id': IMAGE}]) == [{'id': IMAGE}]


@pytest.mark.parametrize('model', [*VIDEO, 'future-video'])
def test_fixed_resolution_and_no_local_quantity_clamp(model):
    provider = ChenhuanProvider()
    refs = [f'https://cdn.test/{i}.jpg?a=1%2B2&b=X' for i in range(55)]
    videos = ['https://cdn.test/v.mp4'] * 12
    audios = ['https://cdn.test/a.mp3'] * 11
    extra = {} if model in CLIP else {'audio_refs': audios, 'video_refs': videos}
    body = provider.build_video_body(VideoTask('@image_1', refs, 60, '16:9', model, extra=extra))
    assert body['model'] == model and body['duration'] == 60 and body['ratio'] == '16:9'
    assert body['reference_images'] == refs
    assert body['prompt'] == '@image_1'
    if model in VIDEO:
        assert body['resolution'] == VIDEO[model][0]
    else:
        assert 'resolution' not in body
    if model in CLIP:
        assert 'reference_videos' not in body and 'reference_audios' not in body
    else:
        assert body['reference_videos'] == videos and body['reference_audios'] == audios


@pytest.mark.parametrize('task', [
    VideoTask('p', ['https://cdn.test/ok.jpg', 'http://cdn.test/bad.jpg']),
    VideoTask('p', extra={'start_frame': 'https://cdn.test/f.jpg'}),
    VideoTask('p', model='wan-4.0-hp-clip-720', extra={'audio_refs': ['https://cdn.test/1.mp3']}),
    VideoTask('p', model='wan-4.0-hp-clip-480', extra={'video_refs': ['https://cdn.test/1.mp4']}),
    VideoTask('p', duration=4.5),
    ImageTask('p', refs=['https://cdn.test/a.jpg']),
    ImageTask('p', size='1K'),
    ImageTask('p', n=2),
])
def test_unsupported_structure_stops_before_charge(task):
    provider = ChenhuanProvider()
    provider.session.request = Mock()
    generate = provider.generate_video if isinstance(task, VideoTask) else provider.generate_image
    with pytest.raises(ApiError):
        generate(task, 'out')
    provider.session.request.assert_not_called()


@pytest.mark.parametrize('media,task,create,answer,body', [
    ('videos', VideoTask('p', model='wan-4.0-ga-1080'), '/v1/videos', {'id': 'task_01'},
     dict(model='wan-4.0-ga-1080', prompt='p', duration=15, resolution='1080p', ratio='9:16')),
    ('images', ImageTask('p', size='16:9', extra={'resolution': '2K'}),
     '/v1/images/generations', {'task_id': 'order_02'}, dict(model=IMAGE, prompt='p\n画幅比例：16:9', size='2k')),
    ('images', ImageTask('p', size='4K'), '/v1/images/generations', {'id': 'order_03'},
     dict(model=IMAGE, prompt='p', size='4k')),
])
def test_interrupt_then_resume_exact_task(tmp_path, media, task, create, answer, body):
    provider = ChenhuanProvider()
    task_id = next(iter(answer.values()))
    path = f'/v1/{media}/{task_id}'
    output = 'out.mp4' if media == 'videos' else 'out.png'
    generate = provider.generate_video if media == 'videos' else provider.generate_image
    calls = []

    def request(method, route, **kwargs):
        calls.append((method, route))
        if method == 'POST':
            assert kwargs['retries'] == 1 and kwargs['submit'] and kwargs['json_body'] == body
            return answer
        assert submitted.load(str(tmp_path), output)['task_id'] == task_id
        return {'status': 'completed', 'content_url': 'https://unrelated.test/leak'}

    provider.session.request = request
    provider.session.save_item = Mock(side_effect=[OSError('断线'), None])
    with submitted.tracking(str(tmp_path), output, model=body['model']):
        with pytest.raises(OSError, match='断线'):
            generate(task, output)
    record = submitted.load(str(tmp_path), output)
    result = provider.resume(record, output)
    assert result['resumed'] and result['task_id'] == task_id
    assert calls == [('POST', create), ('GET', path), ('GET', path)]
    assert provider.session.save_item.call_args.args == (provider.default_base_url + path + '/content', output)


def test_no_resubmission_on_missing_id_or_failure():
    provider = ChenhuanProvider()
    provider.session.request = Mock(return_value={'status': 'queued'})
    with pytest.raises(ApiError) as exc:
        provider.generate_video(VideoTask('p'), 'file')
    assert exc.value.err_code == 'submit_uncertain'
    assert provider.session.request.call_count == 1
    provider.session.request = Mock(side_effect=[{'id': 'task_1'}, {
        'status': 'failed', 'error': {'code': 'generation_failed', 'message': '渠道拒绝'}}])
    with pytest.raises(ApiError, match='渠道拒绝') as exc:
        provider.generate_video(VideoTask('p'), 'file')
    assert exc.value.task_finished and provider.session.request.call_count == 2
