"""BD's confirmed 30 mixed references override the erroneous text-only metadata."""
import copy

import pytest

from core import model_catalog, providers
from core.apiutil import ApiError
from core.providers.base import VideoTask
from core.providers.yueqi import YueqiProvider


BD = 'BD Seedance2.5'
RAW_SPEC = {'modes': ['text'], 'resolutions': ['720p']}
CATALOG = {'data': [dict(id=BD, supported_endpoint_types=['openai-video'],
                        request_spec={'capabilities': RAW_SPEC})]}


@pytest.mark.parametrize('live', [False, True])
def test_bd_offline_and_fresh_catalog_support_mixed_references(monkeypatch, live):
    p = YueqiProvider()
    response = copy.deepcopy(CATALOG)
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: response)
    if live:
        p.list_models()
    opts = p.capabilities()['video']['model_options'][BD]
    assert opts['max_refs'] == opts['max_video_refs'] == opts['max_audio_refs'] == 30
    assert opts['max_total_refs'] == 30 and not opts['refs_unlimited']
    assert opts['supports_audio_refs'] and opts['reference_video_urls_supported']
    assert response == CATALOG  # Never rewrite upstream objects or fixture snapshots.


def test_bd_bound_refresh_does_not_restore_zero_or_expand_authorization(monkeypatch):
    p = YueqiProvider()
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: copy.deepcopy(CATALOG))
    monkeypatch.setitem(providers.REGISTRY, 'yueqi', YueqiProvider)
    monkeypatch.setattr(providers, 'build', lambda *a, **kw: p)
    result = model_catalog.fetch_bound('yueqi', {'api_key': 'fixture'}, [BD])
    assert result['models'] == [BD] and not result.get('partial')
    opts = model_catalog.apply_catalog(YueqiProvider().capabilities(), result, 'test')['video']['model_options'][BD]
    assert opts['max_refs'] == opts['max_video_refs'] == opts['max_audio_refs'] == 30
    assert opts['supports_audio_refs'] and opts['reference_video_urls_supported']


def refs(count, suffix):
    return [f'https://refs.test/{n}.{suffix}' for n in range(count)]


@pytest.mark.parametrize('counts', [(9, 0, 0), (30, 0, 0), (0, 30, 0), (0, 0, 30), (9, 10, 11)])
def test_bd_generation_keeps_all_references_and_order(monkeypatch, counts):
    p = YueqiProvider()
    calls = []
    def request(method, path, **kw):
        if method == 'GET':
            assert path == '/v1/models'
            return copy.deepcopy(CATALOG)
        calls.append((method, path, kw))
        return dict(id='bd-task', status='completed', url='https://cdn.test/final.mp4')
    monkeypatch.setattr(p.session, 'request', request)
    monkeypatch.setattr(p.session, 'save_item', lambda *a, **kw: None)
    images, videos, audios = [refs(n, ext) for n, ext in zip(counts, ('png', 'mp4', 'mp3'))]
    task = VideoTask(model=BD, prompt='风吹树叶', duration=5, ratio='16:9', resolution='720p',
                     refs=images, extra={'video_refs': videos, 'audio_refs': audios})
    p.generate_video(task, 'unused.mp4', log=lambda _: None)
    assert len(calls) == 1 and calls[0][:2] == ('POST', '/v1/videos')
    body = calls[0][2]['json_body']
    assert body.get('images', []) == images
    assert body.get('video_urls', []) == videos
    assert body.get('audio_urls', []) == audios
    assert body['model'] == BD and body['prompt'] == task.prompt


@pytest.mark.parametrize('counts', [(31, 0, 0), (10, 10, 11)])
def test_bd_over_30_never_submits_or_silently_truncates(monkeypatch, counts):
    p = YueqiProvider()
    p._specs = {BD: copy.deepcopy(RAW_SPEC)}
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: pytest.fail('must not submit'))
    images, videos, audios = [refs(n, ext) for n, ext in zip(counts, ('png', 'mp4', 'mp3'))]
    task = VideoTask(model=BD, prompt='风吹树叶', duration=5, refs=images,
                     extra={'video_refs': videos, 'audio_refs': audios})
    with pytest.raises(ApiError, match='30'):
        p.generate_video(task, 'unused.mp4')
    assert len(task.refs) == counts[0] and len(task.extra['audio_refs']) == counts[2]


def test_bd_exception_does_not_grant_a_model_missing_from_key(monkeypatch):
    p = YueqiProvider()
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: {'data': []})
    with pytest.raises(ApiError, match='未授权'):
        p.generate_video(VideoTask(model=BD, prompt='test', duration=5), 'unused.mp4')
    assert p.capabilities()['video']['models'] == []
