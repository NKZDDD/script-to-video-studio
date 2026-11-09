"""Current YQ capabilities must enrich bindings without broadening authorization."""
import copy

import pytest

from core import cloud_config, model_catalog as M, providers
from core.providers.yueqi import YueqiProvider

FAST = 'seedance-2.0-fast-通用'
WAN = 'wan3.0-vedio-deal'


@pytest.fixture(autouse=True)
def adapter(monkeypatch):
    monkeypatch.setitem(providers.REGISTRY, 'yueqi', YueqiProvider)


def row(name=FAST, maximum=3):
    return dict(id=name, type='video', capability_schema={'max_reference_images': maximum})


def test_bound_refresh_preserves_ids_order_and_does_not_authorize_catalog(monkeypatch):
    monkeypatch.setattr(M, 'fetch', lambda *a: {'ok': True, 'rows': [row(), row(WAN, 10), row('unassigned', 99)]})
    result = M.fetch_bound('yueqi', {}, [WAN, FAST, WAN])
    assert result['strict'] and result['models'] == [WAN, FAST]
    assert result['rows'] == [row(WAN, 10), row()]
    assert not result.get('partial')


@pytest.mark.parametrize('live', [{'ok': False, 'msg': 'SECRET'},
    {'ok': True, 'rows': []}, {'ok': True, 'rows': [row()], 'partial': True}, RuntimeError('SECRET')])
def test_unavailable_metadata_retains_bindings_and_warns_without_secret(monkeypatch, live):
    def fetch(*a):
        if isinstance(live, Exception):
            raise live
        return live
    monkeypatch.setattr(M, 'fetch', fetch)
    result = M.fetch_bound('yueqi', {}, [FAST, WAN])
    assert result['ok'] and result['partial'] and result['models'] == [FAST, WAN]
    assert 'SECRET' not in repr(result) and '暂用适配包参数' in result['msg']


def test_non_opted_adapter_preserves_existing_no_discovery_behavior(monkeypatch):
    monkeypatch.setattr(M, 'fetch', lambda *a: pytest.fail('unrelated provider must not fetch'))
    assert M.fetch_bound('julun', {}, ['private-model'])['rows'] == [{'id': 'private-model'}]


@pytest.mark.parametrize('limit', [0, 3, 10, None])
def test_refreshed_reference_limit_replaces_stale_zero_or_unlimited(limit):
    cap = YueqiProvider().capabilities()
    for old in (0, 1, None):
        stale = copy.deepcopy(cap)
        stale['video']['model_options'][FAST].update(max_refs=old, refs_unlimited=old is None)
        current = M.apply_catalog(stale, {'strict': True, 'rows': [row(maximum=limit)]}, 'live')
        opts = current['video']['model_options'][FAST]
        assert opts['max_refs'] == limit
        assert opts['refs_unlimited'] is (limit is None)


def test_missing_limit_does_not_mean_zero():
    assert M._from_schema({}) == {}
    assert M._from_schema({'max_reference_images': None}) == {'max_refs': None, 'refs_unlimited': True}


def test_studio_key_refresh_updates_bound_metadata_without_changing_key(monkeypatch):
    manager = object()
    cloud_config.install(manager, 'user-fixture', {'yueqi': {'keys': [
        dict(api_key='test-a', key_id='a', base_url='https://yueqi.icu', models=[FAST]),
        dict(api_key='test-b', key_id='b', base_url='https://yueqi.icu', models=[WAN])]}})
    calls = []
    def fetch(pid, pc):
        calls.append(pc['api_key'])
        return {'ok': True, 'rows': [row(maximum=7 if pc['api_key'] == 'test-a' else 99), row(WAN, 10)]}
    monkeypatch.setattr(M, 'fetch', fetch)
    try:
        result = cloud_config.refresh_models('yueqi')
        assert set(calls) == {'test-a', 'test-b'}
        assert result['models'] == [FAST, WAN]
        assert [r['capability_schema']['max_reference_images'] for r in result['rows']] == [7, 10]
        assert cloud_config.resolve('yueqi', {}, FAST)['api_key'] == 'test-a'
        assert cloud_config.resolve('yueqi', {}, WAN)['api_key'] == 'test-b'
        with pytest.raises(ValueError):
            cloud_config.resolve('yueqi', {}, 'unassigned')
    finally:
        cloud_config.clear(manager)
