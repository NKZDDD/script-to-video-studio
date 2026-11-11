"""2026-11-11 public full-reference IDs use the maintained all-site contract."""
import json
from pathlib import Path

import pytest

from core.apiutil import ApiError
from core.model_catalog import apply_catalog
from core.providers.base import VideoTask
from core.providers import julun as J


CATALOG = json.loads((Path(__file__).parent / 'fixtures/julun_fullref_20261111.json').read_text(encoding='utf-8'))
MODELS = [r['model_name'] for r in CATALOG['models']]


@pytest.mark.parametrize('model', MODELS)
def test_exact_public_ids_have_offline_and_bound_catalog_capabilities(model):
    entry = next(row for row in CATALOG['models'] if row['model_name'] == model)
    assert '最多30图/10视频/10音频' in entry['description']
    assert 'openai-video' in entry['supported_endpoint_types']
    cap = J.JulunProvider().capabilities()
    refreshed = apply_catalog(cap, {'rows': [{'id': model}], 'strict': True}, 'fixture')
    for video in [cap['video'], refreshed['video']]:
        assert model in video['models']
        opts = video['model_options'][model]
        assert (opts['max_refs'], opts['max_video_refs'], opts['max_audio_refs']) == (30, 10, 10)
        assert opts['durations'] == list(range(4, 31))
        assert opts['resolutions'] == [model.rsplit('-', 1)[1]]
    assert J.spec_of(model)[0] == 'standard'


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('count', [10, 11, 12, 15, 30])
def test_screenshot_parameters_preserve_full_model_and_all_images(model, count):
    logs = []
    refs = [f'https://fixture.example/image-{n}.png' for n in range(count)]
    path, body = J.JulunProvider().build_video_body(
        VideoTask(model=model, prompt='保持各人物身份和镜头动作', refs=refs, duration=27, ratio='9:16'), log=logs.append)
    assert path == '/v1/videos'
    assert body == {'model': model, 'prompt': '保持各人物身份和镜头动作', 'images': refs,
                    'seconds': 27, 'aspect_ratio': '9:16', 'resolution': model.rsplit('-', 1)[1]}
    assert not logs  # No unknown-spec warning and no silent parameter adjustments.


@pytest.mark.parametrize('model', MODELS)
def test_full_media_submit_poll_download_and_resume_without_resubmit(model, monkeypatch):
    provider = J.JulunProvider(api_key='fixture')
    calls, saved = [], []
    def request(method, path, **kw):
        calls.append((method, path, kw))
        return {'task_id': 'fixture-task'} if method == 'POST' else {'status': 'completed', 'progress': 95}
    monkeypatch.setattr(provider.session, 'request', request)
    monkeypatch.setattr(provider.session, 'save_item', lambda url, dest, **kw: saved.append(url))
    images = [f'https://fixture.example/{i}.png' for i in range(30)]
    videos = [f'https://fixture.example/{i}.mp4' for i in range(10)]
    audios = [f'https://fixture.example/{i}.mp3' for i in range(10)]
    result = provider.generate_video(VideoTask(model=model, prompt='测试参考素材', refs=images,
        duration=27, ratio='9:16', extra={'video_refs': videos, 'audio_refs': audios}),
        'unused.mp4', poll_interval=0, log=lambda _: None)
    assert calls[0][:2] == ('POST', '/v1/videos')
    body = calls[0][2]['json_body']
    assert (body['images'], body['videos'], body['audios']) == (images, videos, audios)
    assert not {'image_urls', 'video_urls', 'audio_urls', 'ratio'} & body.keys()
    assert calls[0][2]['headers']['Idempotency-Key']
    assert calls[1][:2] == ('GET', '/v1/videos/fixture-task')
    assert saved == ['https://julun.cc/v1/videos/fixture-task/content']
    assert result['task_id'] == 'fixture-task'
    calls.clear()
    provider.resume({'task_id': 'fixture-task', 'model': model, 'resume': {'custom': 'julun'}},
                    'unused.mp4', poll_interval=0, log=lambda _: None)
    assert [c[:2] for c in calls] == [('GET', '/v1/videos/fixture-task')]


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('changes, message', [
    ({'refs': ['https://fixture.example/a.png'] * 31}, '参考图最多 30'),
    ({'extra': {'video_refs': ['https://fixture.example/a.mp4'] * 11}}, '参考视频最多 10'),
    ({'extra': {'audio_refs': ['https://fixture.example/a.mp3'] * 11}}, '参考音频最多 10'),
    ({'resolution': '1080p'}, '清晰度'),
    ({'extra': {'video_refs': ['local.mp4']}}, '公网'),
])
def test_invalid_media_stops_before_network_with_actionable_error(model, changes, message, monkeypatch):
    provider = J.JulunProvider()
    calls = []
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: calls.append(a))
    task = {'model': model, 'prompt': '测试', 'duration': 27, **changes}
    with pytest.raises(ApiError, match=message):
        provider.generate_video(VideoTask(**task), 'unused.mp4', log=lambda _: None)
    assert not calls


@pytest.mark.parametrize('model', MODELS)
def test_duration_is_not_clamped_to_public_hint(model):
    _, body = J.JulunProvider().build_video_body(VideoTask(model=model, prompt='测试', duration=60, ratio='21:9'))
    assert body['seconds'] == 60 and body['aspect_ratio'] == '21:9'


def test_standalone_patch_matches_builtin_byte_for_byte():
    root = Path(__file__).resolve().parents[1]
    assert (root / 'core/providers/julun.py').read_bytes() == (root / 'provider_patches/zz_julun_latest.py').read_bytes()
