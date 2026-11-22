"""Legacy ID-only bindings must retain current YQ WAN reference capabilities."""
import copy
import json
from pathlib import Path

import pytest

from core import model_catalog
from core.apiutil import ApiError
from core.providers.base import VideoTask
from core.providers.yueqi import YueqiProvider

CATALOG = json.loads((Path(__file__).parent / 'fixtures/yueqi-wan-catalog-20261110.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('model', ['wan-3.0', 'wan-3.0-pro'])
@pytest.mark.parametrize('live', [False, True])
def test_wan_limits_available_to_legacy_bindings_and_fresh_catalog(monkeypatch, model, live):
    p = YueqiProvider()
    if live:
        monkeypatch.setattr(p.session, 'request', lambda *a, **kw: copy.deepcopy(CATALOG))
        result = {'strict': True, 'rows': p.catalog_rows()}
    else:
        result = {'strict': True, 'rows': [{'id': model}]}
    cap = model_catalog.apply_catalog(p.capabilities(), result, 'test')['video']
    opts = {**cap, **cap.get('model_options', {}).get(model, {})}
    assert opts['max_refs'] == 9 and not opts['refs_unlimited']
    assert opts['max_video_refs'] == opts['max_audio_refs'] == 3
    assert opts['supports_audio_refs'] and opts['reference_video_urls_supported']
    assert opts['resolutions'] == ['720p', '1080p']
    assert opts['durations'] == list(range(4, 31))
    assert opts['ratios'] == ['16:9', '9:16', '4:3', '3:4', '1:1']


def test_current_catalog_has_no_missing_offline_options_for_id_only_clients():
    p = YueqiProvider()
    raw = {'strict': True, 'rows': [{'id': row['id']} for row in CATALOG['data']]}
    cap = model_catalog.apply_catalog(p.capabilities(), raw, 'legacy')['video']
    for model in cap['models']:
        opts = cap['model_options'][model]
        assert opts['max_refs'] is not None or opts['refs_unlimited'], model
    assert cap['model_options']['h3-2k']['max_refs'] is None


@pytest.mark.parametrize('model', ['wan-3.0', 'wan-3.0-pro'])
@pytest.mark.parametrize('images', [4, 9])
def test_wan_references_are_complete_and_ordered(monkeypatch, model, images):
    p = YueqiProvider()
    calls = []
    def request(method, path, **kw):
        if method == 'GET':
            assert path == '/v1/models'
            return copy.deepcopy(CATALOG)
        calls.append(kw['json_body'])
        return {'id': 'mock-wan', 'status': 'completed', 'url': 'https://cdn.test/final.mp4'}
    monkeypatch.setattr(p.session, 'request', request)
    monkeypatch.setattr(p.session, 'save_item', lambda *a, **kw: None)
    refs = [f'https://refs.test/{n}.png' for n in range(images)]
    videos = [f'https://refs.test/{n}.mp4' for n in range(3)]
    audios = [f'https://refs.test/{n}.mp3' for n in range(3)]
    t = VideoTask(model=model, prompt='test', duration=60, ratio='4:3', resolution='1080p',
                  refs=refs, extra={'video_refs': videos, 'audio_refs': audios})
    p.generate_video(t, 'unused.mp4', log=lambda _: None)
    assert len(calls) == 1 and calls[0]['images'] == refs
    assert calls[0]['video_urls'] == videos and calls[0]['audio_urls'] == audios
    assert calls[0]['seconds'] == 60  # Hints do not clamp the requested duration.
    t.refs = refs + [f'https://refs.test/extra{n}.png' for n in range(10-images)]
    with pytest.raises(ApiError, match='上限为 9'):
        p.generate_video(t, 'unused.mp4')
    assert len(calls) == 1
