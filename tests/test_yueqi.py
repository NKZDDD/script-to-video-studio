"""YQ wire contract; all generation responses are mocked, no paid requests."""
import copy
import json
from pathlib import Path

import pytest
import requests

from core import model_catalog, providers, submitted
from core.apiutil import ApiError, HttpSession
from core.providers import yueqi as Y
from core.providers.base import VideoTask

CATALOG = json.loads((Path(__file__).parent / 'fixtures/yueqi-models-20261109.json').read_text(encoding='utf-8'))


@pytest.fixture
def provider():
    p = Y.YueqiProvider(api_key='fixture', proxy='direct')
    p._specs = {row['id']: copy.deepcopy(row['request_spec']['capabilities']) for row in CATALOG['data']}
    return p


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(Y.time, 'monotonic', lambda: now[0])
    monkeypatch.setattr(Y.time, 'sleep', lambda seconds: now.__setitem__(0, now[0] + seconds))
    return now


def task(model='新seedance2.0-933', **kw):
    return VideoTask(**dict(dict(model=model, prompt='风吹树叶', duration=5, ratio='9:16', resolution='720p'), **kw))


def test_registry_and_offline_capabilities(monkeypatch):
    assert 'yueqi' in providers._BUILTIN_ORDER
    from core.cloud_adapters import load
    from auth_service.studio_auth.adapter_format import select
    from tools.build_provider_bundle import build
    classes = load(select(build('yq-test'), {'yueqi'}))
    assert classes['yueqi'].aliases == ('yq', 'YQ', '约起')
    assert not providers._check(classes['yueqi'])
    p = Y.YueqiProvider()
    monkeypatch.setattr(p.session, 'request', lambda *a, **k: pytest.fail('UI must not query'))
    caps = p.capabilities()
    assert caps['supports'] == ['video'] and p.needs_url()
    current = json.loads((Path(__file__).parent / 'fixtures/yueqi-reference-catalog-20261120.json').read_bytes())
    assert set(caps['video']['models']) == {r['id'] for r in CATALOG['data'] + current['data']} | {
        '新满-seedance-933', '不卡脸seedance-2.0', 'wan-3.0', 'wan-3.0-pro', 'h3-2k'}
    assert caps['video']['model_options']['sd2.5新']['max_refs'] == 30
    assert caps['video']['model_options']['MINIMAXH3-2.0采样']['resolutions'] == ['720p', '1080p']
    assert caps['video']['model_options']['w3-c1']['max_refs'] is None


def test_fresh_catalog_classifies_opaque_video_and_limits_per_key(monkeypatch):
    p = Y.YueqiProvider(api_key='fixture')
    calls = []
    data = {'data': [dict(id='opaque-next', supported_endpoint_types=['openai-video'],
                         request_spec={'capabilities': dict(modes=['text', 'multi_reference'],
                         min_duration=5, max_duration=90, aspect_ratios=['4:3'], resolutions=['2K'], max_images=12)}),
                     dict(id='chat-hidden', supported_endpoint_types=['openai'])]}
    def request(*a, **kw):
        calls.append(a)
        return data
    monkeypatch.setattr(p.session, 'request', request)
    monkeypatch.setattr(providers, 'build', lambda *a, **k: p)
    result = model_catalog.fetch('yueqi', {'api_key': 'fixture'})
    assert result['ok'] and result['strict'] and result['models'] == ['opaque-next']
    caps = model_catalog.apply_catalog(p.capabilities(), result, 'fixture')['video']
    opts = caps['model_options']['opaque-next']
    assert opts['durations'] == list(range(5, 91)) and opts['max_refs'] == 12
    assert opts['ratios'] == ['4:3'] and opts['resolutions'] == ['2K']
    assert calls == [('GET', '/v1/models')]
    assert 'fixture' not in json.dumps(result)


@pytest.mark.parametrize('data', [{'data': []}, {'data': [dict(id='chat-only', supported_endpoint_types=['openai'])]}])
def test_no_static_models_granted_by_empty_catalog(data, monkeypatch):
    p = Y.YueqiProvider(api_key='fixture')
    monkeypatch.setattr(p.session, 'request', lambda *a, **k: data)
    assert p.list_models() == [] and p.capabilities()['video']['models'] == []


def test_catalog_error_does_not_cache_partial_success(monkeypatch):
    p = Y.YueqiProvider(api_key='fixture')
    data = {'data': [CATALOG['data'][0], dict(id='broken', supported_endpoint_types=['openai-video'],
                                             request_spec={'capabilities': 'invalid'})]}
    monkeypatch.setattr(p.session, 'request', lambda *a, **k: data)
    for _ in range(2):
        with pytest.raises(ApiError, match='capabilities'):
            p.list_models()
        assert p._specs is None


@pytest.mark.parametrize('model', [r['id'] for r in CATALOG['data']])
def test_models_payload_create_query_download(model, provider, monkeypatch, clock):
    calls, saved = [], []
    t = task(model=model)
    if model == 'vidu-q4':
        t.refs = ['https://refs.test/required.png']
    t.resolution = provider._specs[model]['resolutions'][0]
    def request(method, path, **kw):
        calls.append((method, path, kw))
        if method == 'POST':
            return {'id': 'task-one', 'status': 'queued'}
        return {'id': 'task-one', 'status': 'completed', 'download_url': 'https://cdn.test/final.mp4'}
    monkeypatch.setattr(provider.session, 'request', request)
    monkeypatch.setattr(provider.session, 'save_item', lambda url, dest, **k: saved.append(url))
    result = provider.generate_video(t, 'unused.mp4', poll_interval=1, log=lambda _: None)
    assert [c[:2] for c in calls] == [('POST', '/v1/videos'), ('GET', '/v1/videos/task-one')]
    expected = dict(model=model, prompt=t.prompt, seconds=5, aspect_ratio='9:16', resolution=t.resolution)
    if t.refs:
        expected['images'] = t.refs
    assert calls[0][2]['json_body'] == expected
    assert calls[0][2]['retries'] == 1 and calls[0][2]['submit'] is True
    assert result['task_id'] == 'task-one' and result['model'] == model
    assert saved == ['https://cdn.test/final.mp4'] and clock[0] == 20


def test_refs_order_and_duration_not_clamped(provider):
    t = task(refs=[f'https://refs.test/{n}.png' for n in range(9)], duration=90,
             extra={'video_refs': ['https://refs.test/v.mp4'], 'audio_refs': ['https://refs.test/a.wav']})
    body = provider.build_video_body(t, provider._specs[t.model])
    assert body['images'] == t.refs and body['seconds'] == 90
    assert body['video_urls'] == t.extra['video_refs'] and body['audio_urls'] == t.extra['audio_refs']
    assert 'pricing' not in body and 'size' not in body


def test_fast_nine_images_are_sent_in_order_and_ten_also_forwarded(provider, monkeypatch, clock):
    calls = []
    def request(method, path, **kw):
        calls.append((method, path, kw))
        return dict(id='fast-task', status='completed', url='https://cdn.test/final.mp4')
    monkeypatch.setattr(provider.session, 'request', request)
    monkeypatch.setattr(provider.session, 'save_item', lambda *a, **kw: None)
    refs = [f'https://refs.test/{i}.png' for i in range(9)]
    provider.generate_video(task(model='seedance-2.0-fast-通用', refs=refs), 'unused.mp4', log=lambda _: None)
    assert len(calls) == 1 and calls[0][2]['json_body']['images'] == refs
    provider.generate_video(task(model='seedance-2.0-fast-通用', refs=refs + refs[:1]), 'unused.mp4')
    assert calls[1][2]['json_body']['images'] == refs + refs[:1]


def test_unspecified_modes_are_unknown_not_zero():
    assert Y.model_options({})['max_refs'] is None
    assert Y.model_options({'max_images': 3})['max_refs'] == 3
    assert Y.model_options({'modes': ['text']})['max_refs'] is None


@pytest.mark.parametrize('kw', [
    dict(refs=['data:image/png;base64,abc']), dict(refs=['C:/a.png']),
    dict(extra={'video_refs': 'https://refs.test/v.mp4'}), dict(extra={'start_frame': 'https://refs.test/a.png'}),
    dict(extra={'generate_audio': False}), dict(prompt=''), dict(duration=0), dict(duration=5.5)])
def test_bad_params_never_submit(provider, monkeypatch, kw):
    calls = []
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: calls.append(a))
    with pytest.raises(ApiError):
        provider.generate_video(task(**kw), 'unused.mp4', log=lambda _: None)
    assert calls == []


def test_text_only_refs_are_not_locked_and_no_model_name_guessing(provider):
    body = provider.build_video_body(task(model='w3-c1', refs=['https://refs.test/a.png']), provider._specs['w3-c1'])
    assert body['images'] == ['https://refs.test/a.png']
    with pytest.raises(ApiError, match='未授权'):
        provider.generate_video(task(model='wan-model-not-in-this-key'), 'unused.mp4')


def test_query_errors_and_completed_without_url_keep_same_task(provider, monkeypatch, clock):
    results = iter([ApiError('temporary', status=400), ApiError('temporary', status=404),
                    ValueError('not json'), dict(status='completed', progress=100, storage_status='processing'),
                    dict(status='completed', storage_status='stored', url='https://cdn.test/final.mp4')])
    calls, saved, remembered = [], [], []
    def request(method, path, **kw):
        calls.append((method, path))
        result = next(results)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(provider.session, 'request', request)
    monkeypatch.setattr(provider.session, 'save_item', lambda *a, **k: saved.append(a))
    monkeypatch.setattr(Y.submitted, 'remember', lambda *a, **k: remembered.append((a, k)))
    result = provider.resume({'task_id': 'existing', 'model': 'w3-c1'}, 'unused.mp4', log=lambda _: None)
    assert result['resumed'] and len(saved) == 1 and clock[0] == 80
    assert calls == [('GET', '/v1/videos/existing')] * 5
    assert remembered[0][0] == ('existing',)


@pytest.mark.parametrize('status', ['failed', 'cancelled', 'canceled'])
def test_explicit_terminal_failure(provider, monkeypatch, status, clock):
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: {'status': status, 'error': {'message': 'rejected'}})
    with pytest.raises(ApiError, match='rejected') as got:
        provider.resume({'task_id': 'old'}, 'unused.mp4')
    assert submitted.finished(got.value)


@pytest.mark.parametrize('response', [dict(status='failed'), dict(status='completed', progress=100),
    dict(status='running', inputs={'video_url': 'https://refs.test/ref.mp4'})])
def test_unconfirmed_result_timeout_retains_ledger(provider, monkeypatch, clock, response):
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: response)
    monkeypatch.setattr(provider.session, 'save_item', lambda *a, **k: pytest.fail('no final video'))
    with pytest.raises(ApiError, match='原 ID 已保留') as got:
        provider.resume({'task_id': 'old'}, 'unused.mp4', poll_timeout=21, log=lambda _: None)
    assert not submitted.finished(got.value)


def test_auth_error_stops_query_without_marking_finished(provider, monkeypatch, clock):
    def request(*a, **kw):
        raise ApiError('unauthorized', status=401)
    monkeypatch.setattr(provider.session, 'request', request)
    with pytest.raises(ApiError, match='修正 Key') as got:
        provider.resume({'task_id': 'old'}, 'unused.mp4')
    assert not submitted.finished(got.value) and clock[0] == 0


def test_cancel_retains_task(provider, monkeypatch, clock):
    calls = []
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: calls.append(a) or {'status': 'running'})
    with pytest.raises(ApiError, match='已停止等待') as got:
        provider.resume({'task_id': 'old'}, 'unused.mp4', cancel=lambda: clock[0] > 1, log=lambda _: None)
    assert not submitted.finished(got.value) and len(calls) == 1


def test_content_202_waits_then_downloads_stored_content(provider, monkeypatch, clock):
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: dict(status='completed', storage_status='stored'))
    pending = [True, False]
    urls, saves = [], []
    class Response:
        is_redirect = False
        headers = {'Content-Type': 'video/mp4'}
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def raise_for_status(self): pass
        def __init__(self): self.status_code = 202 if pending.pop(0) else 200
    def get(url, **kw):
        urls.append(url)
        assert kw['allow_redirects'] is False
        return Response()
    monkeypatch.setattr(Y.requests, 'get', get)
    monkeypatch.setattr(provider.session, 'save_item', lambda url, dest, **kw: saves.append(url))
    provider.resume({'task_id': 'old'}, 'unused.mp4', log=lambda _: None)
    assert urls == ['https://yueqi.icu/v1/videos/old/content'] * 2
    assert saves == [urls[-1]] and clock[0] == 20


def test_http_201_accepted_and_400_creation_rejected(monkeypatch):
    response = requests.Response()
    response.status_code = 201
    response._content = b'{"id":"created", "status":"queued"}'
    monkeypatch.setattr(requests, 'request', lambda *a, **k: response)
    session = HttpSession('fixture', 'https://yueqi.icu', timeout=60, proxy='direct')
    assert session.request('POST', '/v1/videos', json_body={}, retries=1, submit=True)['id'] == 'created'
    response.status_code = 400
    response._content = b'{"error":{"message":"invalid request"}}'
    with pytest.raises(ApiError) as got:
        session.request('POST', '/v1/videos', json_body={}, retries=1, submit=True)
    assert got.value.status == 400 and got.value.err_code != 'submit_uncertain'


def test_missing_id_does_not_retry_generation(provider, monkeypatch):
    calls = []
    monkeypatch.setattr(provider.session, 'request', lambda *a, **k: calls.append(a) or {})
    with pytest.raises(ApiError) as got:
        provider.generate_video(task(), 'unused.mp4', log=lambda _: None)
    assert got.value.err_code == 'submit_uncertain' and len(calls) == 1


def test_failed_create_and_reused_id_confirm_once_then_allow_new_attempt(provider, monkeypatch, clock, tmp_path):
    from types import SimpleNamespace
    from core import cloud_config, produce
    rows = iter([
        {'id': 'old-yq', 'status': 'failed'},
        {'status': 'failed', 'error': {'message': 'model not found'}},
        {'id': 'old-yq', 'status': 'failed'},
        {'status': 'failed'},
        {'code': 0, 'message': 'success', 'data': {'task_id':'old-yq', 'status':'failed',
                                                  'fail_reason':'model not found'}},
        {'id': 'new-yq', 'status': 'completed', 'url': 'https://cdn.test/new.mp4'},
    ])
    calls, logs = [], []
    def request(method, path, **kwargs):
        calls.append((method, path))
        return next(rows)
    monkeypatch.setattr(provider.session, 'request', request)
    monkeypatch.setattr(provider.session, 'save_item', lambda *args, **kwargs: None)
    monkeypatch.setattr(produce.probe, 'have_output', lambda path: True)
    monkeypatch.setattr(cloud_config, 'owner', lambda: '')
    pj = SimpleNamespace(root=str(tmp_path))
    item = {'output':'EP06-SEG02.mp4', 'key':'EP06-SEG02'}
    def attempt():
        rec = submitted.load(pj.root, item['output'])
        return produce._deliver(pj, item, 'unused.mp4', provider, rec, meta={'provider':'yueqi'},
            run=lambda: provider.generate_video(task(), 'unused.mp4', log=logs.append),
            log=logs.append, cancel=None, interval=20, timeout=120)
    for count in (1, 2):
        with pytest.raises(ApiError, match='model not found') as failure:
            attempt()
        assert failure.value.err_code == 'provider_task_failed'
        assert submitted.load(pj.root, item['output']) is None
        assert calls.count(('POST', '/v1/videos')) == count
        assert clock[0] == 0
    assert ('GET', '/v1/video/generations/old-yq') in calls
    assert any('与此前失败的任务号相同' in line for line in logs)
    assert all('等待结果地址' not in line for line in logs)
    assert attempt()['task_id'] == 'new-yq'
    assert calls.count(('POST', '/v1/videos')) == 3


def test_wrapped_reason_on_resume_without_extra_posts(provider, monkeypatch, clock):
    calls, logs = [], []
    def request(method, path, **kwargs):
        calls.append((method, path))
        return {'message': 'success', 'data': {'status':'failed', 'fail_reason':'模型不可用'}}
    monkeypatch.setattr(provider.session, 'request', request)
    with pytest.raises(ApiError, match='模型不可用') as failure:
        provider.resume({'task_id':'existing-yq'}, 'unused.mp4', log=logs.append)
    assert failure.value.provider_task_failed
    assert calls == [('GET', '/v1/videos/existing-yq')]
    assert '续查任务' in logs[0] and clock[0] == 0


@pytest.mark.parametrize('fallback', [
    ApiError('network error'), {'data':{'status':'failed','task_id':'other','fail_reason':'wrong'}},
    {'data':{'status':'processing','fail_reason':'pending'}},
])
def test_unconfirmed_failure_keeps_original_id(provider, monkeypatch, clock, fallback):
    calls, logs = [], []
    def request(method, path, **kwargs):
        calls.append((method, path))
        if path.startswith('/v1/videos/'):
            return {'status':'failed', 'message':'success'}
        if isinstance(fallback, Exception):
            raise fallback
        return fallback
    monkeypatch.setattr(provider.session, 'request', request)
    with pytest.raises(ApiError, match='原 ID 已保留') as failure:
        provider.resume({'task_id':'test-wait'}, 'unused.mp4', poll_timeout=21, log=logs.append)
    assert not submitted.finished(failure.value)
    assert all(m == 'GET' for m, _ in calls)
    assert calls.count(('GET','/v1/video/generations/test-wait')) == 1
    assert all('等待结果地址' not in line for line in logs)
