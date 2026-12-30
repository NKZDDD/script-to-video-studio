import json
import socket
import ssl
import threading
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

from core import apiutil as A, client_reports as R, network_check as N, updates as U
from core.studio_login import LoginRequired
from test_cloud_diagnostics import recorder
from test_client_reports import response, write_queue
from test_studio_login import http_server, manager


@pytest.mark.parametrize('error', [requests.exceptions.SSLError('EOF'), requests.exceptions.ProxyError('reset')])
def test_ambiguous_submit_never_replays(monkeypatch, error):
    post = Mock(side_effect=error)
    monkeypatch.setattr(A.requests, 'request', post)
    with pytest.raises(A.ApiError) as err:
        A.HttpSession('test', 'https://provider.test').request('POST', '/v1/videos', submit=True)
    assert post.call_count == 1
    assert err.value.err_code == 'submit_uncertain' and err.value.kind == A.TASK_FATAL
    assert A.never_sent(requests.ConnectTimeout())


def test_poll_tolerates_short_outage_but_stops_on_authentication(monkeypatch):
    get = Mock(side_effect=[requests.exceptions.SSLError('EOF')]*6 + [
        response(data={'status': 'completed', 'result': 'ok'})])
    monkeypatch.setattr(A.requests, 'request', get)
    session = A.HttpSession('test', 'https://provider.test')
    def poll():
        return session.poll('/jobs/{id}', 'original', interval=0, picker=lambda data: data['result'])
    assert poll() == 'ok'
    assert get.call_count == 7
    assert all(c.args == ('GET', 'https://provider.test/jobs/original') for c in get.call_args_list)
    get.reset_mock()
    get.side_effect = [response(401)]*5
    with pytest.raises(A.ApiError, match='连续 5'):
        poll()
    assert get.call_count == 5
    get.reset_mock()
    get.side_effect = requests.exceptions.SSLError('EOF')
    with pytest.raises(A.ApiError, match='连续 12'):
        poll()
    assert get.call_count == 12


def test_report_retry_records_each_attempt_and_exports_offline(recorder, monkeypatch, tmp_path):
    manager, q = recorder
    send = Mock(side_effect=[ssl.SSLEOFError('secret-url'), TimeoutError('secret-url'), TimeoutError()])
    monkeypatch.setattr(manager.opener, 'open', send)
    monkeypatch.setattr(R.time, 'sleep', lambda _: None)
    owner = R.owner_of(manager)
    payload = {'report_id': 'same'}
    with pytest.raises(LoginRequired):
        R._deliver_report(manager, owner, 'same', payload)
    assert len(send.call_args_list) == 3
    assert all(json.loads(c.args[0].data) == payload and c.kwargs['timeout'] == 30 for c in send.call_args_list)
    write_queue(q, monkeypatch)
    with R.connect(owner[2]) as db:
        assert not db.execute('SELECT 1 FROM diagnostics').fetchall()
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    out = R.export_local(manager, {'reason': 'network', 'hours': 24})
    raw = (tmp_path / 'Downloads' / out['filename']).read_text(encoding='utf-8')
    assert all(s not in raw for s in ['secret-url', 'test-access', manager.device_id(), 'device_id', 'alice'])
    assert [e['category'] for e in json.loads(raw)['events']] == ['tls', 'timeout', 'timeout']
    assert send.call_count == 3


def test_bounded_report_recovery_and_account_change(recorder, monkeypatch):
    manager, _ = recorder
    owner = R.owner_of(manager)
    payload = {'report_id': 'same'}
    fail = LoginRequired('auth_unavailable', 'test', 503)
    send = Mock(side_effect=[fail, {'received': True}])
    monkeypatch.setattr(manager, '_post', send)
    monkeypatch.setattr(R.time, 'sleep', lambda _: None)
    assert R._deliver_report(manager, owner, 'same', payload)['received']
    assert send.call_count == 2
    send.reset_mock()
    send.side_effect = fail
    monkeypatch.setattr(R.time, 'sleep', lambda _: manager.user.update(id='other'))
    with pytest.raises(LoginRequired) as exc:
        R._deliver_report(manager, owner, 'same', payload)
    assert exc.value.code == 'report_account_changed' and send.call_count == 1


@pytest.mark.parametrize('url', ['http://local', 'https://user:pw@host.test/', 'https://relay.invalid',
                                 'https://example.net:8443', 'https://localhost'])
def test_reject_unsupported_probe_targets(url):
    with pytest.raises(ValueError):
        N.provider_target(url)


def test_no_private_probe_or_raw_exception(monkeypatch):
    lookup = Mock(side_effect=[socket.gaierror('secret'), [
        (socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 443))]])
    monkeypatch.setattr(N.socket, 'getaddrinfo', lookup)
    monkeypatch.setattr(N.socket, 'socket', lambda *args: pytest.fail('private connection'))
    failed = N.sample(*N.LOGIN)
    assert failed['stage'] == 'dns' and failed['error'] == 'dns'
    assert 'secret' not in str(failed)
    blocked = N.sample(*N.LOGIN)
    assert blocked['error'] == 'blocked' and '127.0.0.1' not in str(blocked)


def test_dns_timeout_does_not_block_caller(monkeypatch):
    released = threading.Event()
    def stuck(*args, **kwargs):
        released.wait(2)
        return []
    monkeypatch.setattr(N.socket, 'getaddrinfo', stuck)
    try:
        assert N.sample(*N.LOGIN, timeout=.05)['error'] == 'timeout'
    finally:
        released.set()


def test_probe_only_uses_assigned_targets_and_keeps_results_local(recorder, monkeypatch):
    from core import cloud_config as C
    manager, q = recorder
    monkeypatch.setattr(C, 'assigned_ids', lambda: ['ake'])
    monkeypatch.setattr(C, 'provider', lambda *a: {'base_url': 'https://snumom.com/path?secret'})
    run = Mock(return_value={'provider': [{'status':401, 'stage':'responded', 'ms':{'http':20}}]})
    monkeypatch.setattr(N, 'run', run)
    with pytest.raises(ValueError):
        R.network_check(manager, {'provider':'unknown'})
    R.network_check(manager, {'provider':'ake', 'url':'https://other.test'})
    run.assert_called_once_with({'login':N.LOGIN, 'provider':N.AKE})
    _, event = q.get_nowait()
    assert event['_local_only'] and event['details']['http_status'] == 401
    assert event['details']['endpoint'] == '网络检测 服务商 第1次 HTTP'
    assert event['outcome'] == 'success' and 'secret' not in str(event)


def test_version_outage_is_not_mandatory_upgrade(monkeypatch):
    check = U.UpdateManager()
    get = Mock(side_effect=requests.Timeout())
    monkeypatch.setattr(U.requests, 'get', get)
    monkeypatch.setattr(U.time, 'sleep', lambda _:None)
    with pytest.raises(LoginRequired) as e:
        check.require_allowed()
    assert e.value.status == 503 and e.value.code == 'update_check_failed'
    assert get.call_count == 2 and not check.allowed and not check.verified_headers


def test_diagnostics_routes_require_local_login_but_no_online_reverification(http_server, tmp_path, monkeypatch):
    from urllib.error import HTTPError
    request, mgr, _, _ = http_server
    for route in ('network-check', 'client-reports/export'):
        with pytest.raises(HTTPError) as err:
            request('/api/agent/' + route, {})
        assert err.value.code == 401
    request('/api/auth/login', {'username': 'alice', 'password': 'test-password'}).close()
    # The legacy login stub omits account IDs. Reports require an identified owner.
    mgr.user['id'] = 'alice-id'
    monkeypatch.setattr(mgr, '_verify', lambda: pytest.fail('must work offline'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    monkeypatch.setattr(N, 'run', lambda targets: {'login': [
        {'stage':'tls', 'error':'tls_eof', 'ms':{'dns':4, 'tcp':25, 'tls':70}}]})
    with request('/api/agent/network-check', {}) as r:
        assert json.load(r)['login'][0]['error'] == 'tls_eof'
    with request('/api/agent/client-reports/export', {}) as r:
        file = tmp_path / 'Downloads' / json.load(r)['filename']
    data = json.loads(file.read_text(encoding='utf-8'))
    assert any(e['operation'] == 'network.login.tls' and e['category'] == 'tls' for e in data['events'])


def test_cancel_check_while_offline(monkeypatch):
    get = Mock(side_effect=requests.exceptions.SSLError('EOF'))
    monkeypatch.setattr(A.requests, 'request', get)
    session = A.HttpSession('test', 'https://provider.test')
    with pytest.raises(A.ApiError, match='用户已取消'):
        session.poll('/jobs/{id}', 'original', picker=lambda _: None, cancel=lambda: bool(get.call_count))
    assert get.call_count == 1


def test_waiting_version_requests_share_one_result(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    check = U.UpdateManager()
    original_lock = check.check_lock
    waiting = threading.Barrier(2, timeout=5)

    class Rendezvous:
        def __enter__(self):
            if not getattr(threading.current_thread(), 'network_test_joined', False):
                threading.current_thread().network_test_joined = True
                waiting.wait()
            original_lock.acquire()

        def __exit__(self, *args):
            original_lock.release()

    monkeypatch.setattr(check, 'check_lock', Rendezvous())
    def verify():
        check.allowed = True
        check.verified_headers = {'build':'checked'}
    once = Mock(side_effect=verify)
    monkeypatch.setattr(check, '_check', once)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: check.require_allowed(), range(2)))
    assert results == [{'build':'checked'}]*2 and once.call_count == 1
