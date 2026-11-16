import json
import time
from types import SimpleNamespace

import pytest

from core import local_timing as T, cloud_diagnostics as D
from core.studio_login import LoginRequired
from test_cloud_diagnostics import recorder, insert


def test_timing_is_numeric_allowlisted_and_nested_stages_are_exclusive(monkeypatch):
    clock = iter([0, .1, .3, .5])
    monkeypatch.setattr(T.time, 'perf_counter', lambda: next(clock))
    with T.collect() as values:
        with T.stage('materials'):
            with T.stage('references'):
                T.count('files_read', 2)
    assert T.clean(values) == {'stages_ms': {'references': 200, 'materials': 300}, 'counts': {'files_read': 2}}
    assert T.clean({'stages_ms': {'secret-path': 2, 'materials': 'sk-secret', 'history': float('inf')},
                    'counts': {'cache_hits': True}}) == {'stages_ms': {}, 'counts': {}}


def test_timings_are_recorded_without_project_paths(recorder):
    manager, queue = recorder
    class Handler:
        server = SimpleNamespace(studio_login=manager)
        path = '/api/agent/plan?root=secret-path'
        @D.local_request
        def run(self):
            with T.stage('materials'):
                T.count('files_read', 3)
    Handler().run()
    _, event = queue.get_nowait()
    assert event['timing']['counts']['files_read'] == 3
    assert 'secret-path' not in json.dumps(event)


@pytest.mark.parametrize('route', ['assemble-plan', 'assemble/specs', 'assemble', 'start'])
def test_assembly_reads_and_submission_upload_basic_timings(recorder, route):
    manager, queue = recorder
    class Handler:
        server = SimpleNamespace(studio_login=manager)
        path = '/api/agent/' + route + '?root=private-share-path'
        @D.local_request
        def run(self):
            with T.stage('outputs_validate'):
                T.count('outputs_checked', 90)
    Handler().run()
    _, event = queue.get_nowait()
    assert not event.get('_local_only')
    assert event['operation'] == '/api/agent/' + route
    assert event['timing']['counts']['outputs_checked'] == 90
    assert 'private-share-path' not in json.dumps(event)


def test_background_disk_failure_is_not_reported_as_an_http_failure(recorder):
    from core import project_snapshot as P
    manager, queue = recorder
    entry = P.Entry()
    entry.build = lambda *args: (_ for _ in ()).throw(OSError('private-path'))
    assert P._slots.acquire(blocking=False)
    P._work(entry, None, None, {}, D.identity(manager), 0, False)
    _, event = queue.get_nowait()
    assert event['outcome'] == 'error' and event['status'] == 0
    assert event['operation'].endswith('/refresh') and 'private-path' not in json.dumps(event)
    assert event['category'] == 'unknown'
    assert event['timing']['failure']['reason'] == 'io_error'


@pytest.mark.parametrize('error,reason,category', [
    (PermissionError(13, 'secret-path-and-key'), 'access_denied', 'unknown'),
    (FileNotFoundError(2, 'secret-path-and-key'), 'file_missing', 'unknown'),
    (TimeoutError('secret-path-and-key'), 'io_timeout', 'timeout'),
    (json.JSONDecodeError('secret-path-and-key', 'secret-path-and-key', 0), 'invalid_json', 'validation'),
])
def test_background_failures_report_innermost_stage_without_private_text(recorder, error, reason, category):
    from core import project_snapshot as P
    manager, queue = recorder
    entry = P.Entry()
    def build(*args):
        with T.stage('materials'):
            with T.stage('outputs_scan'):
                raise error
    entry.build = build
    assert P._slots.acquire(blocking=False)
    P._work(entry, None, None, {}, D.identity(manager), 0, False)
    _, event = queue.get_nowait()
    assert event['category'] == category and event['outcome'] == 'error'
    assert event['timing']['failure']['stage'] == 'outputs_scan'
    assert event['timing']['failure']['reason'] == reason
    assert 'secret-path-and-key' not in json.dumps(event)
    assert entry.error and not entry.retrying


@pytest.mark.parametrize('recovers', [True, False])
def test_retry_diagnostics_distinguish_races_from_connection_errors(recorder, recovers):
    from core import project_snapshot as P
    from core.incremental_files import ConcurrentChange
    manager, queue = recorder
    entry = P.Entry()
    calls = []
    def build(*args):
        calls.append(1)
        if len(calls) == 1 or not recovers:
            with T.stage('consistency'):
                raise ConcurrentChange()
        return {'tasks': []}
    entry.build = build
    assert P._slots.acquire(blocking=False)
    P._work(entry, None, None, {}, D.identity(manager), 0, False)
    _, event = queue.get_nowait()
    assert len(calls) == 2
    assert event['category'] == ('none' if recovers else 'validation')
    assert event['outcome'] == ('success' if recovers else 'error')
    assert event['timing']['failure'] == dict(stage='consistency', reason='input_changed', exception='ConcurrentChange')
    assert event['timing']['counts']['refresh_retries'] == 1
    assert not entry.error and entry.retrying == (not recovers)


def test_failure_cleaning_rejects_user_text_and_unbounded_codes():
    assert T.clean({'failure': {'stage': 'secret-path', 'reason': '<script>', 'exception': 'api-key',
                               'errno': True, 'winerror': 999999, 'path': 'secret-path'}}).get('failure') is None
    assert T.clean({'failure': {'stage': 'history', 'reason': 'io_error', 'exception': 'OSError',
                               'errno': 13, 'winerror': 5, 'message': 'secret'}})['failure'] == {
        'stage': 'history', 'reason': 'io_error', 'exception': 'OSError', 'errno': 13, 'winerror': 5}


def test_old_server_optional_field_fallback_keeps_local_evidence(recorder):
    manager, queue = recorder
    data = {'event_id': 'timed', 'timing': {'stages_ms': {'consistency': 1200}, 'counts': {'files_read': 2},
            'failure': {'stage': 'consistency', 'reason': 'input_changed', 'exception': 'ConcurrentChange'}}}
    with D.connect(manager._diagnostics_dir) as db:
        db.execute('INSERT INTO diagnostics(owner,at,payload) VALUES(?,?,?)',
                   (manager.user['id'], int(time.time()), json.dumps(data)))
        db.execute('INSERT INTO diagnostic_recent(owner,at,payload) VALUES(?,?,?)',
                   (manager.user['id'], int(time.time()), json.dumps(data)))
    calls = []
    def old(action, body, token):
        calls.append(json.loads(json.dumps(body)))
        if 'timing' in body['events'][0]:
            raise LoginRequired('validation', 'old server', 422)
        return {'accepted': ['timed']}
    manager._post = old
    D.send(manager)
    assert len(calls) == 2 and 'timing' not in calls[1]['events'][0]
    with D.connect(manager._diagnostics_dir) as db:
        assert db.execute('SELECT COUNT(*) FROM diagnostics').fetchone()[0] == 0
        assert 'timing' in db.execute('SELECT payload FROM diagnostic_recent').fetchone()[0]


def test_auth_errors_never_trigger_optional_field_retry(recorder):
    manager, queue = recorder
    insert(manager._diagnostics_dir, manager.user['id'])
    calls = []
    def denied(*args):
        calls.append(1)
        raise LoginRequired(status=401)
    manager._post = denied
    with pytest.raises(LoginRequired):
        D.send(manager)
    assert len(calls) == 1


def test_manual_report_falls_back_for_old_server_but_keeps_full_saved_payload(recorder, monkeypatch):
    from core import client_reports as reports
    from test_client_reports import wait_done
    manager, queue = recorder
    value = {'event_id': 'timed', 'timing': {'stages_ms': {'materials': 100}, 'counts': {}}}
    with D.connect(manager._diagnostics_dir) as db:
        db.execute('INSERT INTO diagnostic_recent(owner,at,payload) VALUES(?,?,?)',
                   (manager.user['id'], int(time.time()), json.dumps(value)))
    calls = []
    def send(body, owner):
        calls.append(body)
        if 'timing' in body['events'][0]:
            raise LoginRequired('validation', 'old server', 422)
        return {'received': True, 'report_id': body['report_id']}
    monkeypatch.setattr(manager, 'send_client_report', send)
    reports.start(manager, {'reason': 'interface', 'hours': 1})
    assert wait_done(manager)['state'] == 'sent'
    assert len(calls) == 2 and calls[0]['events'][0]['timing']
    with reports.connect(manager._diagnostics_dir) as db:
        assert 'timing' in db.execute('SELECT payload FROM manual_reports').fetchone()[0]
