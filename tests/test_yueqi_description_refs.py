"""Provider descriptions explicitly confirmed by the user take priority for refs."""
import copy
import json
from pathlib import Path

import pytest

from core import model_catalog, providers
from core.apiutil import ApiError
from core.providers.base import VideoTask
from core.providers.yueqi import YueqiProvider

CATALOG = json.loads((Path(__file__).parent / 'fixtures/yueqi-description-catalog-20261110.json').read_text(encoding='utf-8'))
SPECS = {r['id']: r['request_spec']['capabilities'] for r in CATALOG['data']}
LIMITS = [
    ('kling-4.0', 10, None, 3), ('sd2.5新', 30, 10, 10),
    ('seedance-2.0-fast-通用', 9, 3, 3), ('新seedance2.0-933', 9, 3, 3),
    ('新满-seedance-933', 9, 0, 3), ('shot-enhanced-2', 9, 3, 0),
    ('vidu-q4', 15, 0, 3), ('vidu-q4-nopeak', 10, 0, 3),
    ('wan3.0-video-prime-deal', 10, 0, 5), ('特惠版 Seedance 2.5', 9, 0, 3),
    ('不卡脸seedance-2.0', 9, 3, 3),
]


@pytest.mark.parametrize('model,images,videos,audios', LIMITS)
def test_described_limits_survive_offline_live_and_bound_refresh(monkeypatch, model, images, videos, audios):
    p = YueqiProvider()
    raw = copy.deepcopy(CATALOG)
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: raw)
    monkeypatch.setitem(providers.REGISTRY, 'yueqi', YueqiProvider)
    monkeypatch.setattr(providers, 'build', lambda *a, **kw: p)
    offline = p.capabilities()['video']['model_options'][model]
    result = model_catalog.fetch_bound('yueqi', {'api_key': 'fixture'}, [model])
    assert result['models'] == [model] and not result.get('partial')
    merged = model_catalog.apply_catalog(YueqiProvider().capabilities(), result, 'test')['video']['model_options'][model]
    live = p.capabilities()['video']['model_options'][model]
    for opts in (offline, merged, live):
        assert (opts['max_refs'], opts['max_video_refs'], opts['max_audio_refs']) == (images, videos, audios)
        assert opts['supports_audio_refs'] is (audios > 0)
        assert opts['reference_video_urls_supported'] is (videos is not None and videos > 0)
    assert raw == CATALOG


@pytest.mark.parametrize('model,images,videos,audios', LIMITS)
def test_described_image_and_audio_limits_keep_payload_order(monkeypatch, model, images, videos, audios):
    p = YueqiProvider()
    p._specs = copy.deepcopy(SPECS)
    calls = []
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: calls.append(kw['json_body']) or
                        dict(id='mock', status='completed', url='https://cdn.test/result.mp4'))
    monkeypatch.setattr(p.session, 'save_item', lambda *a, **kw: None)
    refs = [f'https://refs.test/{i}.png' for i in range(images)]
    audio = [f'https://refs.test/{i}.mp3' for i in range(audios)]
    t = VideoTask(model=model, prompt='test', duration=5, ratio='9:16', refs=refs, extra={'audio_refs': audio})
    p.generate_video(t, 'unused.mp4', log=lambda _: None)
    assert calls[0]['images'] == refs and calls[0].get('audio_urls', []) == audio
    t.refs = refs + ['https://refs.test/extra.png']
    p.generate_video(t, 'unused.mp4')
    assert calls[1]['images'] == t.refs


@pytest.mark.parametrize('model,extra', [
    ('shot-enhanced-2', {'audio_refs': ['https://refs.test/a.mp3']}),
    ('vidu-q4', {'video_refs': ['https://refs.test/v.mp4']}),
    ('vidu-q4-nopeak', {'video_refs': ['https://refs.test/v.mp4']}),
    ('wan3.0-video-prime-deal', {'video_refs': ['https://refs.test/v.mp4']}),
    ('特惠版 Seedance 2.5', {'video_refs': ['https://refs.test/v.mp4']}),
    ('新满-seedance-933', {'video_refs': ['https://refs.test/v.mp4']}),
    ('新seedance2.0-933', {'audio_refs': ['https://refs.test/a.mp3'] * 4}),
    ('seedance-2.0-fast-通用', {'video_refs': ['https://refs.test/v.mp4'], 'audio_refs': ['https://refs.test/a.mp3']}),
])
def test_single_reference_type_can_exceed_advertised_count(monkeypatch, model, extra):
    p = YueqiProvider()
    t = VideoTask("test", model=model, ratio="9:16", duration=5, refs=["https://refs.test/a.png"], extra=extra)
    if "video_refs" in extra and "audio_refs" in extra:
        with pytest.raises(ApiError, match="二选一"):
            p.build_video_body(t, SPECS[model])
    else:
        b = p.build_video_body(t, SPECS[model])
        assert b.get("video_urls", []) == extra.get("video_refs", [])
        assert b.get("audio_urls", []) == extra.get("audio_refs", [])


def test_vidu_requires_a_reference_image():
    p = YueqiProvider()
    assert p.capabilities()['video']['model_options']['vidu-q4']['min_refs'] == 1
    with pytest.raises(ApiError, match='至少.*1.*参考图'):
        p.build_video_body(VideoTask(model='vidu-q4', prompt='test', duration=5), SPECS['vidu-q4'])


@pytest.mark.parametrize('model,limit', [('sd2.5新', 10), ('seedance-2.0-fast-通用', 3), ('不卡脸seedance-2.0', 3)])
def test_newly_allowed_video_references_are_preserved_and_limited(model, limit):
    p = YueqiProvider()
    videos = [f'https://refs.test/{i}.mp4' for i in range(limit)]
    t = VideoTask(model=model, prompt='test', duration=5, ratio='9:16',
                  refs=['https://refs.test/i.png'], extra={'video_refs': videos})
    body = p.build_video_body(t, SPECS[model])
    assert body['video_urls'] == videos
    t.extra['video_refs'] = videos + ['https://refs.test/extra.mp4']
    assert p.build_video_body(t, SPECS[model])['video_urls'] == t.extra['video_refs']


def test_new_933_advertises_portrait_and_does_not_rewrite_landscape():
    p = YueqiProvider()
    assert p.capabilities()['video']['model_options']['新seedance2.0-933']['ratios'] == ['9:16']
    with pytest.raises(ApiError, match='9:16'):
        p.build_video_body(VideoTask(model='新seedance2.0-933', prompt='test', duration=5, ratio='16:9'), SPECS['新seedance2.0-933'])


def test_new_933_requires_explicit_supported_ratio_and_keeps_duration():
    p = YueqiProvider()
    t = VideoTask(model='新seedance2.0-933', prompt='test', duration=60, ratio='9:16')
    body = p.build_video_body(t, SPECS[t.model])
    assert body['seconds'] == 60 and body['aspect_ratio'] == '9:16'


def test_unspecified_limits_and_unlisted_models_are_not_invented(monkeypatch):
    p = YueqiProvider()
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: copy.deepcopy(CATALOG))
    p.list_models()
    options = p.capabilities()['video']['model_options']
    assert options['wan3.0-video-nsfw']['max_refs'] is None
    assert options['w3-c1']['max_refs'] is None
    p._specs = {}
    with pytest.raises(ApiError, match='未授权'):
        p.generate_video(VideoTask(model='新满-seedance-933', prompt='test', duration=5), 'unused.mp4')
