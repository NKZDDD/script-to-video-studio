import copy
import json
from pathlib import Path

import pytest

from core import model_catalog
from core.apiutil import ApiError
from core.providers.base import VideoTask
from core.providers.yueqi import YueqiProvider


CATALOG = json.loads((Path(__file__).parent / 'fixtures/yueqi-reference-catalog-20261120.json').read_bytes())
LIMITS = [
    ('涨价BD Seedance2.5', (30, 30, 30), 30),
    ('满血seedance_2.5', (30, None, 10), None),
    ('满血seedance_2.0', (9, 0, 3), None),
    ('seedance-2.5-flash', (10, None, 5), None),
    ('涨价sd2.5新', (30, 10, 10), None),
    ('wan3.0-vedio-deal', (10, 5, 5), None),
    ('特惠sd2.5', (30, 10, 10), None),
    ('新2.5-全天', (30, 10, 10), None),
    ('超长排队版-2.5-480p', (30, 10, 10), None),
    ('超长排队版-2.5-720p', (30, 10, 10), None),
]


def catalog_provider(monkeypatch, catalog):
    p = YueqiProvider()
    monkeypatch.setattr(p.session, 'request', lambda *a, **kw: catalog)
    return p


@pytest.mark.parametrize('model,limits,total', LIMITS)
def test_declared_limits_in_catalog_and_generation(monkeypatch, model, limits, total):
    p = catalog_provider(monkeypatch, CATALOG)
    rows = p.catalog_rows()
    cap = model_catalog.apply_catalog(YueqiProvider().capabilities(), {'rows': rows}, 'bound')
    for options in (cap['video']['model_options'][model], p.capabilities()['video']['model_options'][model]):
        assert tuple(options[k] for k in ('max_refs', 'max_video_refs', 'max_audio_refs')) == limits
        assert options.get('max_total_refs') == total
    if total:
        assert next(row for row in rows if row['id'] == model)['capability_schema']['max_reference_assets'] == total

    def links(count):
        return [f'https://refs.test/{i}' for i in range(count)]

    spec = p._read_specs()[model]
    for field, maximum in zip(('images', 'video_urls', 'audio_urls'), limits):
        def task(count):
            return VideoTask('test', model=model, refs=links(count) if field == 'images' else [],
                             extra={'video_refs': links(count) if field == 'video_urls' else [],
                                    'audio_refs': links(count) if field == 'audio_urls' else []})
        if maximum is None:
            # 未声明上限：不锁 0，素材原样提交、不截断。
            assert p.build_video_body(task(2), spec).get(field, []) == links(2)
            continue
        assert p.build_video_body(task(maximum), spec).get(field, []) == links(maximum)
        with pytest.raises(ApiError, match=field):
            p.build_video_body(task(maximum + 1), spec)
    if total:
        t = VideoTask('test', model=model, refs=links(12), extra={'video_refs': links(10), 'audio_refs': links(8)})
        assert len(p.build_video_body(t, spec)['audio_urls']) == 8
        t.refs.append('https://refs.test/extra.png')
        with pytest.raises(ApiError, match='合计上限为 30'):
            p.build_video_body(t, spec)


def test_current_catalog_matches_offline_reference_limits_for_id_only_clients(monkeypatch):
    p = catalog_provider(monkeypatch, CATALOG)
    legacy = model_catalog.apply_catalog(p.capabilities(), {'rows': [{'id': x['id']} for x in CATALOG['data']]}, 'legacy')
    p.catalog_rows()
    for model, live in p.capabilities()['video']['model_options'].items():
        offline = legacy['video']['model_options'][model]
        for field in ('max_refs', 'max_video_refs', 'max_audio_refs', 'max_total_refs', 'refs_unlimited',
                      'supports_audio_refs', 'reference_video_urls_supported'):
            assert offline.get(field) == live.get(field), (model, field)


def test_future_id_and_updated_counts_are_read_from_the_key(monkeypatch):
    raw = copy.deepcopy(CATALOG['data'][0])
    raw.update(id='future-yq-id', description='12图3音频，视频参考被关闭')
    orig = copy.deepcopy(raw)
    p = catalog_provider(monkeypatch, {'data': [raw]})
    schema = p.catalog_rows()[0]['capability_schema']
    assert (schema['max_reference_images'], schema['max_reference_audios'], schema['max_reference_videos']) == (12, 3, 0)
    assert raw == orig
    assert p.list_models() == ['future-yq-id']
    raw.update(id='kling-4.0', description='10图5音频')
    updated = catalog_provider(monkeypatch, {'data': [raw]}).catalog_rows()
    assert updated[0]['capability_schema']['max_reference_audios'] == 5


@pytest.mark.parametrize('modes,description,expected', [
    (['text'], '933，编号 13010109，视频时长 301010 秒，720p，输出 4 张图', None),
    (['text', 'multi_reference'], '4-30秒，最多 30 秒，至少需要 1 张参考图', None),
])
def test_unlabelled_numbers_and_durations_do_not_create_reference_limits(monkeypatch, modes, description, expected):
    row = dict(id='spec-only', supported_endpoint_types=['openai-video'], description=description,
               request_spec={'capabilities': {'modes': modes}})
    p = catalog_provider(monkeypatch, {'data': [row]})
    assert p.catalog_rows()[0]['capability_schema']['max_reference_images'] == expected


def test_seconds_and_resolution_after_dot_are_not_summary_counts(monkeypatch):
    row = dict(id='future', supported_endpoint_types=['openai-video'],
               description='图片·720p，音频·30秒，至少要 1 张参考图；参考视频上限 2',
               request_spec={'capabilities': {'modes': ['text', 'multi_reference']}})
    schema = catalog_provider(monkeypatch, {'data': [row]}).catalog_rows()[0]['capability_schema']
    assert schema['max_reference_images'] is None
    assert schema['max_reference_audios'] is None
    assert schema['max_reference_videos'] == 2


def test_shorthand_from_display_applies_to_a_new_model_without_a_combined_limit(monkeypatch):
    row = dict(id='new-yq-offer', supported_endpoint_types=['openai-video'],
               display_capabilities=['301010排队'], request_spec={'capabilities': {'modes': ['text']}})
    p = catalog_provider(monkeypatch, {'data': [row]})
    schema = p.catalog_rows()[0]['capability_schema']
    assert 'max_reference_assets' not in schema
    refs = [f'https://refs.test/{i}.png' for i in range(30)]
    videos = [f'https://refs.test/{i}.mp4' for i in range(10)]
    audios = [f'https://refs.test/{i}.mp3' for i in range(10)]
    t = VideoTask('test', model=row['id'], refs=refs, extra={'video_refs': videos, 'audio_refs': audios})
    body = p.build_video_body(t, p._read_specs()[t.model])
    assert (body['images'], body['video_urls'], body['audio_urls']) == (refs, videos, audios)
